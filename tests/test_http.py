"""services/http.py 传输层测试。

不打网络：用假的 HTTPSConnection 替换真实连接，验证
「错误分型 / 重试策略 / 连接复用 / 并行合并」这四件容易写错的事。

为什么要测这些：
  - 403 必须分型成 AuthBlocked 且**不重试**（重试也是 403，白打站点）
  - 超时后必须丢弃连接（连接状态已不可信）
  - 并行全败必须抛错，不能返回空列表（否则「网络挂了」被当成「没查到」）
"""

import json
import threading

import pytest

from vc_knowledge.services.http import (
    ApiStatusError,
    AuthBlocked,
    HttpError,
    RequestTimeout,
    Transport,
)


class FakeResponse:
    def __init__(self, status: int, body: bytes) -> None:
        self.status = status
        self._body = body

    def read(self) -> bytes:
        return self._body


class FakeConnection:
    """按脚本吐出响应/异常，并记录请求次数。"""

    def __init__(self, script: list) -> None:
        self.script = list(script)
        self.requests: list[str] = []
        self.closed = False
        self._lock = threading.Lock()

    def request(self, method: str, path: str, headers: dict | None = None) -> None:
        del method, headers
        with self._lock:
            self.requests.append(path)

    def getresponse(self) -> FakeResponse:
        item = self.script.pop(0)
        if isinstance(item, Exception):
            raise item
        return FakeResponse(*item)

    def close(self) -> None:
        self.closed = True


@pytest.fixture
def make_transport(monkeypatch):
    """构造 Transport，并把它内部的连接换成脚本化的假连接。"""

    def build(script: list, timeout: float = 8.0, max_parallel: int = 3):
        transport = Transport(timeout=timeout, max_parallel=max_parallel)
        fake = FakeConnection(script)

        def fake_conn_factory(*args, **kwargs):
            del args, kwargs
            return fake

        # _request_once 里用的是 `HTTPSConnection(...)`，直接 patch 掉
        monkeypatch.setattr(
            "vc_knowledge.services.http.HTTPSConnection", fake_conn_factory
        )
        transport._conn = fake  # 避免第一次请求时再构造
        return transport, fake

    return build


OK_BODY = json.dumps({"batchcomplete": ""}).encode("utf-8")


# --------------------------------------------------------------- 正常路径


class TestHappyPath:
    def test_get_json_returns_parsed_payload(self, make_transport):
        transport, fake = make_transport([(200, OK_BODY)])
        assert transport.get_json({"action": "query"}) == {"batchcomplete": ""}
        assert len(fake.requests) == 1

    def test_params_are_urlencoded(self, make_transport):
        transport, fake = make_transport([(200, OK_BODY)])
        transport.get_json({"srsearch": 'incategory:"殿堂曲"', "format": "json"})
        assert "%22" in fake.requests[0] or "%3A" in fake.requests[0], "特殊字符必须编码"
        assert fake.requests[0].startswith("/api.php?")

    def test_none_params_are_dropped(self, make_transport):
        transport, fake = make_transport([(200, OK_BODY)])
        transport.get_json({"a": 1, "b": None})
        assert "b=" not in fake.requests[0]


# --------------------------------------------------------------- 错误分型


class TestErrorTaxonomy:
    def test_403_becomes_auth_blocked_and_is_not_retried(self, make_transport):
        """403 不重试：重试也是 403，只会多打一次社区站。

        这是 Anubis 反爬的专门分型，消息里必须说明原因。
        """
        transport, fake = make_transport([(403, b"blocked"), (200, OK_BODY)])

        with pytest.raises(AuthBlocked) as excinfo:
            transport.get_json({"action": "query"})

        assert len(fake.requests) == 1, "403 不得重试"
        assert "Anubis" in str(excinfo.value)
        assert "User-Agent" in str(excinfo.value)

    def test_567_with_html_body_becomes_auth_blocked(self, make_transport):
        """实测站点用 567 发 HTML 拦截页（python-requests 一族 UA）。

        这种情况重试也还是拦截页，只会多打站点一次，所以必须不重试。
        """
        transport, fake = make_transport(
            [(567, b"<!doctype html><html>blocked</html>"), (200, OK_BODY)]
        )

        with pytest.raises(AuthBlocked) as excinfo:
            transport.get_json({"action": "query"})

        assert len(fake.requests) == 1, "567 拦截页不得重试"
        assert excinfo.value.status == 567
        assert "567" in str(excinfo.value)

    def test_567_without_html_is_retried_as_status_error(self, make_transport):
        """567 也可能是瞬时 WAF 拒绝：响应不是 HTML 时要保留重试机会。"""
        transport, fake = make_transport([(567, b'{"error":"busy"}'), (200, OK_BODY)])

        assert transport.get_json({"action": "query"}) == {"batchcomplete": ""}
        assert len(fake.requests) == 2

    def test_403_carries_status_attribute(self, make_transport):
        transport, _ = make_transport([(403, b"blocked")])
        with pytest.raises(AuthBlocked) as excinfo:
            transport.get_json({"action": "query"})
        assert excinfo.value.status == 403

    def test_500_becomes_api_status_error_and_is_retried(self, make_transport):
        transport, fake = make_transport([(500, b"oops"), (200, OK_BODY)])

        assert transport.get_json({"action": "query"}) == {"batchcomplete": ""}
        assert len(fake.requests) == 2, "非 403 的传输错误应重试 1 次"

    def test_timeout_becomes_request_timeout(self, make_transport):
        transport, fake = make_transport([TimeoutError("timed out"), (200, OK_BODY)])

        assert transport.get_json({"action": "query"}) == {"batchcomplete": ""}
        assert len(fake.requests) == 2

    def test_persistent_timeout_raises_request_timeout(self, make_transport):
        transport, _ = make_transport([TimeoutError("timed out"), TimeoutError("timed out")])

        with pytest.raises(RequestTimeout):
            transport.get_json({"action": "query"}, retry=1)

    def test_connection_error_becomes_http_error(self, make_transport):
        transport, _ = make_transport([OSError("connection reset"), OSError("reset")])

        with pytest.raises(HttpError):
            transport.get_json({"action": "query"}, retry=1)

    def test_non_json_body_becomes_api_status_error(self, make_transport):
        """被反爬页面替换成 HTML 时，必须报错而不是当成空结果。"""
        transport, _ = make_transport([(200, b"<html>challenge</html>")])

        with pytest.raises(ApiStatusError) as excinfo:
            transport.get_json({"action": "query"})
        assert "非 JSON" in str(excinfo.value)

    def test_retry_zero_means_single_attempt(self, make_transport):
        transport, fake = make_transport([(500, b"oops")])

        with pytest.raises(ApiStatusError):
            transport.get_json({"action": "query"}, retry=0)
        assert len(fake.requests) == 1


# --------------------------------------------------------------- 连接管理


class TestConnectionLifecycle:
    def test_timeout_drops_connection(self, make_transport):
        """超时后连接状态不可信，必须丢弃，下次重建。"""
        transport, fake = make_transport([TimeoutError("t"), TimeoutError("t")])

        with pytest.raises(RequestTimeout):
            transport.get_json({"action": "query"}, retry=1)

        assert transport._conn is None, "超时后必须丢弃连接"
        assert fake.closed is True

    def test_403_drops_connection(self, make_transport):
        transport, fake = make_transport([(403, b"blocked")])

        with pytest.raises(AuthBlocked):
            transport.get_json({"action": "query"})

        assert transport._conn is None
        assert fake.closed is True

    def test_connection_reused_across_requests(self, make_transport):
        """复用连接是性能前提：省掉每次 TCP+TLS 握手。"""
        transport, fake = make_transport([(200, OK_BODY), (200, OK_BODY)])

        transport.get_json({"n": 1})
        transport.get_json({"n": 2})

        assert transport._conn is fake, "连接必须复用，不得重建"
        assert len(fake.requests) == 2

    def test_close_releases_connection(self, make_transport):
        transport, fake = make_transport([(200, OK_BODY)])
        transport.get_json({"n": 1})
        transport.close()

        assert transport._conn is None
        assert fake.closed is True


# --------------------------------------------------------------- 并行


class TestParallel:
    def test_single_request_does_not_spawn_thread(self, make_transport):
        transport, _ = make_transport([(200, OK_BODY)])
        results = transport.get_json_parallel([{"n": 1}])
        assert results == [{"batchcomplete": ""}]

    def test_empty_input_returns_empty(self, make_transport):
        transport, _ = make_transport([])
        assert transport.get_json_parallel([]) == []

    def test_parallel_preserves_input_order(self):
        """并行结果必须与输入顺序对齐。

        用不共享状态的 transport（每次新建连接）验证顺序，
        否则锁会把并行退化成串行，测不出真问题。
        """

        class OrderedTransport(Transport):
            def get_json(self, params, retry=1):
                del retry
                return {"n": params["n"]}

        transport = OrderedTransport()
        results = transport.get_json_parallel([{"n": 1}, {"n": 2}, {"n": 3}])
        assert [item["n"] for item in results] == [1, 2, 3]

    def test_partial_failure_returns_none_in_that_slot(self):
        class FlakyTransport(Transport):
            def get_json(self, params, retry=1):
                del retry
                if params["n"] == 2:
                    raise HttpError("boom")
                return {"n": params["n"]}

        transport = FlakyTransport()
        results = transport.get_json_parallel([{"n": 1}, {"n": 2}, {"n": 3}])

        assert results[0] == {"n": 1}
        assert results[1] is None, "单个失败应占位 None，不拖累其他"
        assert results[2] == {"n": 3}

    def test_all_fail_raises(self):
        """全败必须抛错：静默返回空列表会让「网络挂了」被当成「没查到」。"""

        class DeadTransport(Transport):
            def get_json(self, params, retry=1):
                del params, retry
                raise RequestTimeout("dead")

        transport = DeadTransport()

        with pytest.raises(RequestTimeout):
            transport.get_json_parallel([{"n": 1}, {"n": 2}])

    def test_results_are_not_all_none_when_only_some_fail(self):
        """边界：2 个请求 1 个失败时，不能误判为「全败」。"""

        class HalfDeadTransport(Transport):
            def get_json(self, params, retry=1):
                del retry
                if params["n"] == 1:
                    raise HttpError("boom")
                return {"n": params["n"]}

        transport = HalfDeadTransport()
        results = transport.get_json_parallel([{"n": 1}, {"n": 2}])

        assert results[0] is None
        assert results[1] == {"n": 2}