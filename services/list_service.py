"""list 编排：列一个分类下的词条。

为什么用 `list=search&srsearch=incategory:"X"` 而不是 `list=categorymembers`：

  实测 `Category:VOCALOID中文殿堂曲` 用 categorymembers 单页返回 500 条**且还有下一页**，
  一个分类上千条。分页会引入「翻几页」的判断负担，而且实测单页 500 条的
  结果集一旦进上下文就会挤爆。

  incategory 检索则额外给出 `searchinfo.totalhits`（实测殿堂曲 1970 条），
  于是可以直接告诉调用方「共 N 个，前 M 个是这些」——**硬截断 + 报总数**，
  永不翻页。这是「信息够用」和「上下文安全」的交点。

父分类只含子分类的情况（实测 `Category:殿堂曲` 的 15 个成员全是子分类），
incategory 会返回 0 命中，此时补一次 categorymembers&cmtype=subcat
把子分类名字列出来，让调用方能接着查下一层。
"""

import time
from typing import Any

from .. import client
from ..models import ListResult
from .http import AuthBlocked, HttpError

# 硬截断上限。调用方传更大值也夹到这里。
_MAX_LIMIT = 50
_DEFAULT_LIMIT = 20


def normalize_category(raw: str) -> str:
    """接受「殿堂曲」「Category:殿堂曲」「分类:殿堂曲」三种写法。"""
    text = str(raw or "").strip().strip("\"'“”")
    for prefix in ("Category:", "category:", "分类:", "CATEGORY:"):
        if text.startswith(prefix):
            text = text[len(prefix):].strip()
            break
    return text


class ListService:
    """按分类列词条。"""

    _CACHE_MAX = 64

    def __init__(
        self,
        transport: Any,
        cache_ttl_seconds: int = 300,
        default_limit: int = _DEFAULT_LIMIT,
        logger: Any = None,
    ) -> None:
        self.transport = transport
        self.cache_ttl_seconds = cache_ttl_seconds
        self.default_limit = max(1, min(int(default_limit), _MAX_LIMIT))
        self._cache: dict[tuple[str, int], tuple[float, ListResult]] = {}
        self._cache_max = self._CACHE_MAX
        self._logger = logger

    def _read_cache(self, category: str, limit: int) -> ListResult | None:
        if self.cache_ttl_seconds <= 0:
            return None
        hit = self._cache.get((category, limit))
        if hit is None:
            return None
        stored_at, result = hit
        if time.time() - stored_at > self.cache_ttl_seconds:
            self._cache.pop((category, limit), None)
            return None
        return result

    def _write_cache(self, category: str, limit: int, result: ListResult) -> None:
        if self.cache_ttl_seconds <= 0:
            return
        if len(self._cache) >= self._cache_max:
            oldest = sorted(self._cache.items(), key=lambda kv: kv[1][0])[
                : self._cache_max // 2
            ]
            for key, _ in oldest:
                self._cache.pop(key, None)
        self._cache[(category, limit)] = (time.time(), result)

    async def list_category(self, category: str, limit: int | None = None) -> ListResult:
        name = normalize_category(category)
        if not name:
            return ListResult(status="not_found", message="分类名为空。")

        capped = self.default_limit if limit is None else int(limit)
        capped = max(1, min(capped, _MAX_LIMIT))

        cached = self._read_cache(name, capped)
        if cached is not None:
            return cached

        payload = await _to_thread(
            self.transport.get_json, client.build_category_search_params(name, capped)
        )
        titles, total = client.parse_category_search_payload(_as_dict(payload))

        if titles:
            # 兜底截断：srlimit 已按 capped 发请求，但站点/缓存可能返回更多，
            # 而「硬截断 + 报总数」是本插件的明确契约，不能指望上游守约。
            result = ListResult(
                status="ok",
                category=name,
                titles=titles[:capped],
                total=total,
                category_url=client.category_url(name, _site(self.transport)),
            )
            self._write_cache(name, capped, result)
            return result

        # 0 命中：可能是父分类（只含子分类），也可能分类不存在
        subs = await self._fetch_subcategories(name)
        if subs:
            result = ListResult(
                status="ok",
                category=name,
                total=len(subs),
                subcategories=subs,
                category_url=client.category_url(name, _site(self.transport)),
                message=(
                    "「%s」本身只含子分类，没有直属词条。"
                    "可以改用下列子分类名再查一次：" % name
                ),
            )
            self._write_cache(name, capped, result)
            return result

        result = ListResult(
            status="not_found",
            category=name,
            category_url=client.category_url(name, _site(self.transport)),
            message="分类「%s」没有找到词条，也可能这个分类名不存在。" % name,
        )
        self._write_cache(name, capped, result)
        return result

    async def _fetch_subcategories(self, category: str) -> list[str]:
        """取子分类。失败不影响主结论（就当分类是空的）。"""
        try:
            payload = await _to_thread(
                self.transport.get_json, client.build_subcategory_params(category)
            )
        except HttpError:
            return []
        return client.parse_subcategory_payload(_as_dict(payload))


def _site(transport: Any):
    """transport 上挂的站点描述；测试用的假 transport 没有，返回 None 走默认站点。"""
    return getattr(transport, "spec", None)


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