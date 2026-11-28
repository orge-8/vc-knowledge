"""works 编排：按创作者 / 歌手列作品。

数据源用 `Template:{名字}` 而不是 list=backlinks（链入页面）。实测对比：

| 方案                | 噪声                                        | 判定依据      |
|--------------------|---------------------------------------------|--------------|
| list=backlinks     | 50 条里约 10 条是角色页/分类页/说明页          | 只能靠标题猜   |
| Template + links   | 87 条里 3 条红链 + 2 条非作品（作者页/专辑）   | 有明确分类依据 |

再进一步：用 `generator=links` 一次请求就能同时拿到链接列表、每页的分类
和「页面是否存在」，把原本需要「先取 links 再批量查分类」的两轮合并成一轮。
红链（missing）直接剔除，不需要额外判断。

请求预算：1 次（定位模板名）+ 1 次（取链接与分类）= 2 次。

名字匹配不猜：实测 `ilem` 会同时命中 `Template:Ilem` 和 `Template:教主`，
两者可能是同一人的不同称呼，也可能是不同条目。猜错的后果是返回一份
别人的作品清单，而且用户看不出错。所以多候选一律交回给调用方。
"""

import time
from typing import Any

from .. import client
from ..models import Candidate, WorksResult, WorkItem
from .http import AuthBlocked, HttpError

# 作品清单硬截断上限。实测殿堂曲类分类上千条，全塞进上下文会挤爆，
# 而创作者模板一般 100~200 条，40 条足够回答「他都写过什么」。
_DEFAULT_LIMIT = 40

# 判定「这一页是作品」的分类关键词。只保留命中这些词的页面，
# 其余（创作者页、专辑页、分类页）剔除。宁可漏掉，不要混入错误作品。
_WORK_CATEGORY_MARKERS = (
    "的歌曲",
    "的音乐作品",
    "曲艺",
    "歌曲",
    "音乐作品",
)

# 分类分页的最多续页次数。
# 实测 `Template:洛天依/2013`（187 页 / 1000+ 条分类）用 3 页取全，
# `Template:ilem` 用 2 页。留到 5 次：再多说明数据异常，
# 此时宁可返回「可能不完整」也不无底洞地打请求。
_MAX_EXTRA_PAGES = 5


def is_work_page(title: str, categories: list[str]) -> tuple[bool, str]:
    """判断模板里链到的一个页面是不是「作品」。

    返回 (是否保留, 剔除原因)。规则全部来自 2026-11-27 对 Template:ilem
    87 条链接的实测：
      - 红链（页面不存在）：在调用方按 missing 剔除，不进这里
      - `Ilem`        → 分类只有「创作者/小写标题」，是作者本人页
      - `2：3`        → 分类是「音乐专辑」，是专辑页
    """
    if not categories:
        # 存在但没有任何分类：无法确认是作品，剔除
        return False, "无分类，无法确认是作品"

    lowered = [item.lower() for item in categories]

    # 专辑页/合辑页：分类里有「专辑」但没有「歌曲/音乐作品」
    has_album = any("专辑" in item for item in categories)
    has_song = any(
        marker in item for item in categories for marker in _WORK_CATEGORY_MARKERS
    )

    if any("创作者" in item for item in categories):
        return False, "创作者页"
    if has_album and not has_song:
        return False, "专辑/合辑页"
    if not has_song:
        return False, "分类不含歌曲/音乐作品标记"

    del lowered  # 仅用于将来需要大小写不敏感匹配时启用
    return True, ""


class WorksService:
    """按创作者或歌手列作品。"""

    _CACHE_MAX = 64

    def __init__(
        self,
        transport: Any,
        cache_ttl_seconds: int = 600,
        default_limit: int = _DEFAULT_LIMIT,
        logger: Any = None,
    ) -> None:
        self.transport = transport
        self.cache_ttl_seconds = cache_ttl_seconds
        self.default_limit = max(1, int(default_limit))
        self._cache: dict[tuple[str, str], tuple[float, WorksResult]] = {}
        self._cache_max = self._CACHE_MAX
        self._logger = logger

    def _read_cache(self, name: str, year: str) -> WorksResult | None:
        if self.cache_ttl_seconds <= 0:
            return None
        hit = self._cache.get((name, year))
        if hit is None:
            return None
        stored_at, result = hit
        if time.time() - stored_at > self.cache_ttl_seconds:
            self._cache.pop((name, year), None)
            return None
        return result

    def _write_cache(self, name: str, year: str, result: WorksResult) -> None:
        if self.cache_ttl_seconds <= 0:
            return
        if len(self._cache) >= self._cache_max:
            oldest = sorted(self._cache.items(), key=lambda kv: kv[1][0])[
                : self._cache_max // 2
            ]
            for key, _ in oldest:
                self._cache.pop(key, None)
        self._cache[(name, year)] = (time.time(), result)

    # ------------------------------------------------------------ 主流程

    async def works(self, name: str, year: str = "", limit: int | None = None) -> WorksResult:
        raw = str(name or "").strip()
        if not raw:
            return WorksResult(status="not_found", message="名字为空。")

        year_text = str(year or "").strip()
        capped = self.default_limit if limit is None else int(limit)
        capped = max(1, min(capped, self.default_limit))

        cached = self._read_cache(raw, year_text)
        if cached is not None:
            return cached

        # 指定年份 → 先直接试 Template:{名字}/{年份}，这是歌手分年模板的命名规律
        if year_text:
            result = await self._try_year_template(raw, year_text, capped)
            if result is not None:
                self._write_cache(raw, year_text, result)
                return result

        # 普通路径：定位模板名
        template, candidates = await self._resolve_template(raw)
        if not template:
            if candidates:
                result = WorksResult(
                    status="ambiguous",
                    candidates=candidates,
                    message="匹配到多个模板，请指明是哪一个：",
                )
            else:
                result = WorksResult(
                    status="not_found",
                    message="没有找到「%s」的创作者或歌手模板。" % raw,
                )
            self._write_cache(raw, year_text, result)
            return result

        result = await self._collect_works(template, capped)
        self._write_cache(raw, year_text, result)
        return result

    # ------------------------------------------------------------ 模板定位

    async def _resolve_template(self, name: str) -> tuple[str, list[Candidate]]:
        """在模板命名空间里找模板名。

        返回 (模板名, 候选列表)。模板名非空表示可以唯一确定；
        为空且候选非空表示需要调用方选；都为空表示没找到。
        """
        payload = await _to_thread(
            self.transport.get_json, client.build_template_search_params(name)
        )
        names = client.parse_template_search_payload(_as_dict(payload))
        if not names:
            return "", []

        # 完全同名优先（`ilem` vs `Ilem` 大小写差异也算命中，MediaWiki 首字母不敏感）
        exact = [item for item in names if client.titles_match(item, name)]
        if len(exact) == 1:
            return exact[0], []

        # 前缀/包含关系且只有唯一一个 → 可以确定（如 `周存` → `JUSF周存`）
        lowered = name.lower()
        fuzzy = [
            item for item in names
            if lowered in item.lower() or item.lower() in lowered
        ]
        if len(fuzzy) == 1:
            return fuzzy[0], []

        # 有多个可能 → 全部交回，不替用户猜。
        # `ilem` 这条路径当前不会走到（exact 已唯一命中 Ilem），
        # 但 `洛天依` 会：它同时命中 `Template:洛天依` 和 `Template:洛天依/2012`…/2023，
        # 而其中只有 `Template:洛天依`（不带年份后缀）是全集。
        # 例外：不带斜杠的裸名字若存在，它就是全集，可以直接用。
        bare = [item for item in fuzzy if "/" not in item]
        if len(bare) == 1:
            return bare[0], []

        pool = fuzzy or names
        return "", [
            Candidate(
                title=item,
                url=client.template_url(item, getattr(self.transport, "spec", None)),
                description="模板名",
            )
            for item in pool[:8]
        ]

    async def _try_year_template(self, name: str, year: str, limit: int) -> WorksResult | None:
        """尝试 `Template:{名字}/{年份}`。不存在返回 None 以便回退普通路径。"""
        if not year.isdigit():
            return None
        result = await self._collect_works(name + "/" + year, limit)
        if result.status == "ok":
            return result
        return None

    # ------------------------------------------------------------ 取作品

    async def _collect_works(self, template: str, limit: int) -> WorksResult:
        """取模板里的链接 + 分类，自动处理分类分页。"""
        first = await _to_thread(
            self.transport.get_json, client.build_generator_links_params(template)
        )
        spec = getattr(self.transport, "spec", None)
        pages, continuation = client.parse_generator_links_payload(_as_dict(first), spec)

        if not pages:
            return WorksResult(
                status="not_found",
                template=template,
                message="模板「Template:%s」不存在。" % template,
            )

        seen_any = 0
        while continuation and seen_any < _MAX_EXTRA_PAGES:
            seen_any += 1
            more = await _to_thread(
                self.transport.get_json,
                client.build_generator_links_params(template) | continuation,
            )
            extra, continuation = client.parse_generator_links_payload(_as_dict(more), spec)
            for title, page in extra.items():
                existing = pages.get(title)
                if existing is None:
                    pages[title] = page
                elif not page["missing"]:
                    # 同名页在后续分页里带来更多分类：合并去重
                    existing["categories"] = list(
                        dict.fromkeys(existing["categories"] + page["categories"])
                    )
                    existing["missing"] = existing["missing"] and page["missing"]

        truncated = bool(continuation)
        items: list[WorkItem] = []
        dropped = 0
        for page in pages.values():
            title = page["title"]
            # 红链：模板里写了但这个页面不存在（实测 ilem 模板里有 3 条）
            if page["missing"]:
                dropped += 1
                continue
            categories = page["categories"]
            kept, reason = is_work_page(title, categories)
            if not kept:
                dropped += 1
            items.append(
                WorkItem(
                    title=title,
                    url=page["url"] or client.page_url(title, spec),
                    kept=kept,
                    reason=reason,
                )
            )

        kept_items = [item for item in items if item.kept]
        if not kept_items:
            return WorksResult(
                status="not_found",
                template=template,
                total=0,
                dropped=dropped,
                message="模板「Template:%s」里没有可识别的作品。" % template,
            )

        return WorksResult(
            status="ok",
            template=template,
            items=kept_items[:limit],
            total=len(kept_items),
            dropped=dropped,
            message="分类数据未取全，结果可能不完整。" if truncated else "",
        )


def _as_dict(payload: Any) -> dict:
    if not isinstance(payload, dict):
        raise HttpError("api.php 响应不是对象")
    error = payload.get("error")
    if isinstance(error, dict):
        raise HttpError("%s: %s" % (error.get("code", "unknown"), error.get("info", "未知错误")))
    return payload


async def _to_thread(function, *args):
    import asyncio

    return await asyncio.to_thread(function, *args)