"""HTTP 传输层：持久连接 + 并行 + 限速 + 错误分型。

站点地址与 UA 由 `SiteSpec` 注入（见 `sites/base.py`），本层不认识任何具体站点。
错误文案里的站点名取自 `spec.label`——403 的说明必须带上「是哪个站」，
多站回落时否则用户看不出是主站还是备站挂了。

为什么值得自己写这层（2026-11-27 实测数据）：

| 做法               | 一次 3 请求的工具调用耗时  |
|-------------------|--------------------------|
| 新建连接 + 串行    | 12000+ ms（含 4s 级握手）  |
| 复用连接 + 串行    | 2868 ms                  |
| 复用连接 + 并行    | 1167 ms                  |

连接建立（TCP+TLS）实测占 136ms~6.7s，是本机出口的抖动，不是站点慢
（对照萌百 13~16s 后确认瓶颈在本地代理链路）。所以：
  - 复用连接：省掉每次握手
  - 并行发请求：把多个 RTT 重叠起来
两者都不是可选优化，缺一个工具调用就会慢到群聊里没法用。

关于超时：连接一旦超时，其状态不可信，必须丢弃重建。
所以超时错误单独分型，重试时必然走新建连接。
"""

import json
import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPException, HTTPSConnection
from typing import Any
from urllib.parse import urlencode

from ..sites.base import SiteSpec
from ..sites.vcpedia import VCPEDIA

# 同一连接上两次请求的最小间隔。实测站点 300ms 级响应正常，
# 这个值只防止瞬时连打，不求精确限速。
_MIN_INTERVAL = 0.3


class HttpError(Exception):
    """传输层失败基类。"""


class AuthBlocked(HttpError):
    """站点拒绝了请求（反爬拦截）。

    实测（2026-11-28）VCPedia 对 `python-requests/*` 这一族 UA 返回 **567** 并附
    HTML 拦截页，其余 UA（浏览器、curl、空 UA、本插件）均 200 —— 是黑名单式拦截，
    不是「必须伪装浏览器」。所以状态码会变，`status` 跟着响应走，文案里要带出来。

    消息必须写明站点与原因：站点规则一变，用户看到的只是一个状态码。
    不写清楚，排障时会误判成「网络问题」或「词条不存在」。
    """

    def __init__(self, message: str, status: int = 403) -> None:
        super().__init__(message)
        self.status = int(status)


class RequestTimeout(HttpError):
    """请求超时。连接状态已不可信，需要重建。"""


class ApiStatusError(HttpError):
    """既不是反爬拦截、也不是 200 的响应，或响应不是 JSON。"""


def _looks_like_html(body: bytes) -> bool:
    """响应体是不是 HTML 页面。

    用于分辨 567 的两种含义：站点拦截页（HTML，不该重试）与 WAF 瞬时拒绝
    （通常仍是 JSON 或空体，值得重试一次）。只看开头 512 字节，够用且不解析。
    """
    head = (body or b"")[:512].lstrip().lower()
    return head.startswith(b"<!doctype") or head.startswith(b"<html")


class Transport:
    """一条可复用的 HTTPS 连接，线程安全。

    不维护连接池：查询是低频场景（一次工具调用 ≤3 个请求），
    单连接 + 锁足够；多连接反而会因为 TLS 握手叠加变慢。
    索引同步用**独立实例**，避免长任务占着锁把在线查询拖慢。
    """

    def __init__(
        self,
        spec: SiteSpec | None = None,
        timeout: float = 8.0,
        user_agent: str | None = None,
        max_parallel: int = 3,
        logger: logging.Logger | None = None,
    ) -> None:
        self.spec = spec or VCPEDIA
        self._host = self.spec.host
        self._path = self.spec.api_path or "/api.php"
        self._timeout = max(1.0, float(timeout))
        self._user_agent = user_agent if user_agent is not None else self.spec.user_agent
        self._max_parallel = max(1, int(max_parallel))
        self._logger = logger or logging.getLogger("vc_knowledge.http")
        self._lock = threading.Lock()
        self._conn: HTTPSConnection | None = None
        self._last_request_at = 0.0

    # ------------------------------------------------------------ 连接管理

    def _drop_connection(self) -> None:
        """丢弃当前连接。调用方必须持有 self._lock。"""
        conn, self._conn = self._conn, None
        if conn is not None:
            try:
                conn.close()
            except Exception:  # noqa: BLE001 - 关闭失败不影响主流程
                pass

    def close(self) -> None:
        with self._lock:
            self._drop_connection()

    def _throttle(self) -> None:
        """按最小间隔节流。调用方必须持有 self._lock。"""
        elapsed = time.monotonic() - self._last_request_at
        if elapsed < _MIN_INTERVAL:
            time.sleep(_MIN_INTERVAL - elapsed)
        self._last_request_at = time.monotonic()

    # ------------------------------------------------------------ 单次请求

    def _request_once(self, path: str) -> str:
        """发一次 GET 并返回响应正文。复用或新建连接。"""
        with self._lock:
            if self._conn is None:
                self._conn = HTTPSConnection(self._host, timeout=self._timeout)
            self._throttle()
            try:
                self._conn.request(
                    "GET",
                    path,
                    headers={
                        "User-Agent": self._user_agent,
                        "Accept": "application/json",
                        # keep-alive 是复用的前提
                        "Connection": "keep-alive",
                    },
                )
                response = self._conn.getresponse()
                body = response.read()
                status = response.status
            except TimeoutError as exc:
                self._drop_connection()
                raise RequestTimeout(str(exc) or "请求超时") from exc
            except (HTTPException, OSError) as exc:
                # 断线、被对端关闭、TLS 中断：丢弃连接供下次重建
                self._drop_connection()
                raise HttpError(str(exc) or exc.__class__.__name__) from exc

            if status != 200:
                self._drop_connection()
                # 403 一律算反爬；567 要看体裁——实测站点用它发 HTML 拦截页，
                # 但它也可能是 WAF 的瞬时拒绝，那种情况仍需保留重试机会。
                if status == 403 or (status == 567 and _looks_like_html(body)):
                    raise AuthBlocked(
                        "%s 返回 %d。站点反爬（VCPedia 为 Anubis）拦截了本次请求："
                        "实测对 python-requests 一族的 User-Agent 返回 HTML 拦截页。"
                        "可换用非库默认 UA，或改用备用站点。" % (self.spec.label, status),
                        status=status,
                    )
                raise ApiStatusError("%s HTTP %d" % (self.spec.label, status))

            return body.decode("utf-8", "replace")

    def get_json(self, params: dict[str, Any], retry: int = 1) -> Any:
        """取 JSON。传输错误重试 `retry` 次（默认 1 次，必然新建连接）。

        API 业务错误（响应里带 error 结构）由调用方判定，这里只管报文是否完整。
        """
        clean = {key: value for key, value in params.items() if value is not None}
        path = self._path + "?" + urlencode(clean)
        attempts = max(0, int(retry)) + 1
        last_error: Exception | None = None

        for attempt in range(1, attempts + 1):
            try:
                body = self._request_once(path)
            except AuthBlocked:
                # 403 不重试：重试也是 403，只会多打站点一次
                raise
            except (RequestTimeout, ApiStatusError, HttpError) as exc:
                last_error = exc
                self._logger.info(
                    "%s 请求失败（第 %d/%d 次）: %s", self.spec.label, attempt, attempts, exc
                )
                continue

            try:
                return json.loads(body)
            except json.JSONDecodeError as exc:
                raise ApiStatusError(
                    "%s 返回非 JSON（可能被反爬页面替换）" % self.spec.label
                ) from exc

        assert last_error is not None
        raise last_error

    # ------------------------------------------------------------ 并行请求

    def get_json_parallel(self, param_sets: list[dict[str, Any]], retry: int = 1) -> list[Any]:
        """并行发出多组参数，按输入顺序返回。

        实测并行 3 请求 1167ms vs 串行 2868ms。
        单个失败不拖累其他：失败槽位为 None，由调用方决定降级。
        全部失败时抛出错误 —— 不能静默返回空列表，
        否则「网络挂了」会被上层当成「没查到」。
        """
        if not param_sets:
            return []
        if len(param_sets) == 1:
            return [self.get_json(param_sets[0], retry=retry)]

        results: list[Any] = [None] * len(param_sets)
        errors: list[Exception] = []
        workers = min(self._max_parallel, len(param_sets))

        def run(index: int, params: dict[str, Any]) -> None:
            try:
                results[index] = self.get_json(params, retry=retry)
            except Exception as exc:  # noqa: BLE001 - 汇总后再判断是否全败
                errors.append(exc)

        with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="vc") as pool:
            for index, params in enumerate(param_sets):
                pool.submit(run, index, params)

        if len(errors) >= len(param_sets):
            raise errors[0]
        if errors:
            self._logger.info(
                "%s 并行请求部分失败：%d/%d", self.spec.label, len(errors), len(param_sets)
            )
        return results