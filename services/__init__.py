"""服务层：把 MediaWiki API 的原始 JSON 编排成插件要的结果。

刻意与 client.py 分开：
  - client.py 只管「发请求 + 解析」，纯函数可离线测
  - services/*.py 管「编排几次请求、怎么降级」，可注入假 client 测
"""

from .http import ApiStatusError, AuthBlocked, HttpError, RequestTimeout, Transport
from .query_service import QueryService
from .list_service import ListService
from .works_service import WorksService

__all__ = [
    "ApiStatusError",
    "AuthBlocked",
    "HttpError",
    "ListService",
    "QueryService",
    "RequestTimeout",
    "Transport",
    "WorksService",
]