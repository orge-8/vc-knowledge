"""lookup 编排：查一个词。

请求预算：单次工具调用最多 3 次。
  1 次 generator=search（同时拿摘要/分类/缩略图）
  + 至多 2 次并行补相关词条摘要

判定「可信主词条」的规则刻意保守：只认标题完全相等，或唯一候选且标题以
查询词开头。宁可返回候选列表让 LLM 再问一句，也不要把「洛天依」这类
多义词的首条结果当成唯一答案 —— 实测 VCPedia 里同名/近名词条很多
（乐正绫 / 乐正绫大傻逼 / 乐正绫十周年…）。
"""

import re
import time
from typing import Any

from .. import client
from ..models import Candidate, LookupResult, PageSummary
from .http import AuthBlocked, HttpError

# 同一次工具调用里，除主词条外最多补几个相关词条摘要（= 请求预算 3 - 1）
_MAX_RELATED = 2

_LEADING_PATTERNS = (
    "请问",
    "请帮我查",
    "帮我查查",
    "帮我查",
    "帮我看看",
    "给我介绍一下",
    "介绍一下",
    "介绍下",
    "我想知道",
    "想知道",
    "你知道",
    "查一下",
    "查查",
    "关于",
)

_TRAILING_PATTERNS = (
    "是哪个作品的",
    "是哪部作品的",
    "是什么角色",
    "是什么梗",
    "到底是谁",
    "到底是什么",
    "是谁啊",
    "是什么啊",
    "是谁",
    "是什么",
    "是啥",
)


def normalize_query(query: str) -> str:
    """把聊天式提问削成词条名。

    群友会说「帮我查查乐正绫是谁」，直接拿去搜会命中一堆无关页面。
    削掉常见前缀后缀，比教 LLM 写规范查询更省事。
    削到空则回退原文，不返回空串。
    """
    text = str(query or "").strip().strip(" \t\r\n\"'“”‘’")
    text = re.sub(r"[？?！!。,.，、；;：:~～]+$", "", text)

    changed = True
    while changed and text:
        changed = False
        for prefix in _LEADING_PATTERNS:
            if text.startswith(prefix) and len(text) > len(prefix):
                text = text[len(prefix):].strip()
                changed = True
        for suffix in _TRAILING_PATTERNS:
            if text.endswith(suffix) and len(text) > len(suffix):
                text = text[: -len(suffix)].strip()
                changed = True

    text = text.strip(" \t\r\n\"'“”‘’")
    text = re.sub(r"[？?！!。,.，、；;：:~～]+$", "", text)
    return text or str(query or "").strip()


def _find_main(candidates: list[PageSummary], normalized: str) -> PageSummary | None:
    """挑出可信主词条。规则见模块文档。

    标题比较走 `client.titles_match`（首字母大小写不敏感），不是 `==`：
    实测查 `ilem` 站点返回 `Ilem`，严格比较会让精确命中退化成候选列表。
    """
    for candidate in candidates:
        if client.titles_match(candidate.title, normalized):
            return candidate
    if len(candidates) == 1:
        only = candidates[0]
        if only.title.startswith(normalized) or only.title[:1].lower() == normalized[:1].lower():
            return only
    return None


class QueryService:
    """查询服务。client 注入以便离线测试。"""

    _CACHE_MAX = 128

    def __init__(
        self,
        transport: Any,
        prefer_exact_title: bool = True,
        cache_ttl_seconds: int = 300,
        max_entries: int = 128,
        default_max_candidates: int = 5,
        logger: Any = None,
    ) -> None:
        self.transport = transport
        self.prefer_exact_title = prefer_exact_title
        self.cache_ttl_seconds = cache_ttl_seconds
        self.default_max_candidates = max(1, int(default_max_candidates))
        self._cache_max = max(1, int(max_entries))
        self._cache: dict[tuple[str, str, int], tuple[float, LookupResult]] = {}
        self._logger = logger

    # ------------------------------------------------------------ 缓存

    def _read_cache(self, query: str, mode: str, max_candidates: int) -> LookupResult | None:
        if self.cache_ttl_seconds <= 0:
            return None
        key = (query, mode, max_candidates)
        hit = self._cache.get(key)
        if hit is None:
            return None
        stored_at, result = hit
        if time.time() - stored_at > self.cache_ttl_seconds:
            self._cache.pop(key, None)
            return None
        return result

    def _write_cache(self, query: str, mode: str, max_candidates: int, result: LookupResult) -> None:
        if self.cache_ttl_seconds <= 0:
            return
        if len(self._cache) >= self._cache_max:
            # 简单防膨胀：满了清掉最早写入的一半
            oldest = sorted(self._cache.items(), key=lambda kv: kv[1][0])[
                : self._cache_max // 2
            ]
            for key, _ in oldest:
                self._cache.pop(key, None)
        self._cache[(query, mode, max_candidates)] = (time.time(), result)

    def clear_cache(self) -> None:
        self._cache.clear()

    # ------------------------------------------------------------ 查询

    async def lookup(
        self,
        query: str,
        mode: str = "summary",
        max_candidates: int | None = None,
        canonical: str = "",
    ) -> LookupResult:
        """查一个词。

        `canonical` 是本地索引给出的准确标题（用户写「教主」→「ilem」）。
        有值时用它去搜索，而不是替用户改标题本身：搜索仍走同一条
        `generator=search` 路径，「是否唯一命中」的判定逻辑不变，
        这样索引坏了也不会把查询带偏。
        """
        raw = str(query or "").strip()
        if not raw:
            return LookupResult(status="not_found", message="查询词为空。")

        limit = self.default_max_candidates if max_candidates is None else int(max_candidates)
        limit = max(1, min(limit, 20))

        cached = self._read_cache(raw, mode, limit)
        if cached is not None:
            return cached

        normalized = str(canonical or "").strip() or normalize_query(raw)

        try:
            payload = await _to_thread(self.transport.get_json, client.build_search_params(normalized, limit))
        except AuthBlocked:
            raise
        except HttpError:
            raise

        spec = getattr(self.transport, "spec", None)
        pages = client.parse_search_payload(_as_dict(payload), spec)
        if not pages:
            result = LookupResult(status="not_found", message="未找到明显匹配的词条。")
            self._write_cache(raw, mode, limit, result)
            return result

        if mode == "candidates":
            result = LookupResult(
                status="ambiguous",
                candidates=client.to_candidates(pages[:limit]),
                message="以下词条可能相关：",
            )
            self._write_cache(raw, mode, limit, result)
            return result

        main = _find_main(pages, normalized) if self.prefer_exact_title else None
        if main is None:
            result = LookupResult(
                status="ambiguous",
                candidates=client.to_candidates(pages[:limit]),
                message="没有足够明确的唯一词条，以下可能相关：",
            )
            self._write_cache(raw, mode, limit, result)
            return result

        related = [page for page in pages if page.title != main.title][:_MAX_RELATED]
        candidates = await self._fill_related(related)

        result = LookupResult(status="ok", page=main, candidates=candidates)
        self._write_cache(raw, mode, limit, result)
        return result

    async def _fill_related(self, pages: list[PageSummary]) -> list[Candidate]:
        """给相关词条补摘要。

        generator=search 已经带回 extract，多数情况无需再请求。
        只有摘要为空时才补，且总量受 _MAX_RELATED 限制 —— 这是请求预算
        的一部分，不是「多查点更好」。
        """
        if not pages:
            return []

        missing = [page for page in pages if not page.summary]
        filled: dict[str, str] = {}

        if missing:
            requests = [
                client.build_page_params(page.title)
                for page in missing[:_MAX_RELATED]
            ]
            try:
                payloads = await _to_thread(
                    self.transport.get_json_parallel, requests
                )
            except HttpError:
                # 相关词条是锦上添花，失败不影响主词条结论，但也不假装有内容
                payloads = []

            for page, payload in zip(missing, payloads):
                if isinstance(payload, dict):
                    detail = client.parse_page_payload(payload, getattr(self.transport, "spec", None))
                    if detail is not None and detail.summary:
                        filled[page.title] = detail.summary

        return [
            Candidate(
                title=page.title,
                url=page.url,
                description=(page.summary or filled.get(page.title, "")),
            )
            for page in pages
        ]


def _as_dict(payload: Any) -> dict:
    if not isinstance(payload, dict):
        raise HttpError("api.php 响应不是对象")
    error = payload.get("error")
    if isinstance(error, dict):
        code = str(error.get("code", "unknown"))
        info = str(error.get("info", "未知错误"))
        raise HttpError("%s: %s" % (code, info))
    return payload


async def _to_thread(function, *args):
    """把同步传输层放进线程池，避免阻塞事件循环。

    与 cv_lyric_context 的做法一致（它用 asyncio.to_thread 包同步 urllib）。
    """
    import asyncio

    return await asyncio.to_thread(function, *args)