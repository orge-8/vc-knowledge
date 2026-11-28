"""索引同步编排的测试：断点续跑、熔断、单页失败不中断。

不打网络：用一个按脚本吐响应的假 transport，验证 sync.py 的编排纪律。
三条行为是这层的全部价值，缺一条就会在现场变成「同步卡死」或「每次都从头重抓」：
  1. 中断后游标要留住，下次从断点续；
  2. 连续失败到阈值要停下来，不要无底洞打站点；
  3. 单页失败要计数后继续，不能一轮就整体作废。
"""

import pytest

from vc_knowledge.index.store import IndexStore
from vc_knowledge.index.sync import sync_site
from vc_knowledge.sites.vcpedia import VCPEDIA

SITE = VCPEDIA.name


def pages_payload(titles, cont=None):
    payload = {"query": {"allpages": [{"title": title} for title in titles]}}
    if cont:
        payload["continue"] = cont
    return payload


def redirects_payload(mapping, cont=None):
    pages = {
        str(index): {"title": source, "redirects": [{"title": target}]}
        for index, (source, target) in enumerate(mapping.items(), start=1)
    }
    payload = {"query": {"pages": pages}}
    if cont:
        payload["continue"] = cont
    return payload


def categories_payload(names, cont=None):
    payload = {"query": {"allcategories": [{"category": name} for name in names]}}
    if cont:
        payload["continue"] = cont
    return payload


class ScriptedTransport:
    """按顺序吐预置响应；元素是异常就直接抛。"""

    def __init__(self, script):
        self.script = list(script)
        self.calls = []

    def get_json(self, params, retry=1):
        del retry
        self.calls.append(params)
        if not self.script:
            raise AssertionError("请求次数超出预置响应数")
        item = self.script.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


def new_store(tmp_path):
    return IndexStore(tmp_path / "idx.db")


class TestFullSync:
    def test_three_phases_complete(self, tmp_path):
        store = new_store(tmp_path)
        transport = ScriptedTransport([
            pages_payload(["乐正绫", "普通DISCO"], {"apcontinue": "普通", "continue": "-||"}),
            pages_payload(["洛天依"]),
            redirects_payload({"教主": "ilem"}),
            categories_payload(["殿堂曲"]),
        ])

        stats = sync_site(store, transport, VCPEDIA, interval=0)

        assert stats.completed is True
        assert stats.aborted == ""
        assert (stats.pages, stats.redirects, stats.categories) == (3, 1, 1)
        assert stats.requests == 4
        assert store.is_ready(SITE) is True
        assert store.redirect_target(SITE, "教主") == "ilem"
        assert store.find_by_norm(SITE, "乐正绫") == ["乐正绫"]

    def test_cursor_is_cleared_after_completion(self, tmp_path):
        store = new_store(tmp_path)
        transport = ScriptedTransport([
            pages_payload(["乐正绫"]),
            redirects_payload({}),
            categories_payload([]),
        ])

        sync_site(store, transport, VCPEDIA, interval=0)

        assert store.get_cursor(SITE, "pages") == {}, "跑完必须清游标，否则下次从中途开始"
        assert store.get_meta(SITE, "done:pages") != ""

    def test_duplicate_titles_are_not_double_counted(self, tmp_path):
        store = new_store(tmp_path)
        transport = ScriptedTransport([
            pages_payload(["乐正绫", "乐正绫"]),
            redirects_payload({}),
            categories_payload([]),
        ])

        stats = sync_site(store, transport, VCPEDIA, interval=0)

        assert stats.pages == 1, "重复标题按新增数统计，不该翻倍"


class TestResume:
    def test_budget_exhausted_keeps_cursor(self, tmp_path):
        """试跑模式：请求上限到顶就停，必须留着游标并把原因写清。"""
        store = new_store(tmp_path)
        transport = ScriptedTransport([
            pages_payload(["乐正绫"], {"apcontinue": "洛", "continue": "-||"}),
        ])

        stats = sync_site(store, transport, VCPEDIA, interval=0, max_requests=1)

        assert stats.completed is False
        assert "请求上限" in stats.aborted
        assert store.get_cursor(SITE, "pages")["apcontinue"] == "洛"

    def test_next_run_continues_from_cursor(self, tmp_path):
        store = new_store(tmp_path)
        first = ScriptedTransport([
            pages_payload(["乐正绫"], {"apcontinue": "洛", "continue": "-||"}),
        ])
        sync_site(store, first, VCPEDIA, interval=0, max_requests=1)

        second = ScriptedTransport([
            pages_payload(["洛天依"]),
            redirects_payload({}),
            categories_payload([]),
        ])
        stats = sync_site(store, second, VCPEDIA, interval=0)

        assert second.calls[0].get("apcontinue") == "洛", "第二轮必须带上次的游标"
        assert stats.completed is True
        assert store.is_ready(SITE) is True


class TestFailureHandling:
    def test_single_page_failure_does_not_abort(self, tmp_path):
        store = new_store(tmp_path)
        transport = ScriptedTransport([
            RuntimeError("boom"),
            pages_payload(["乐正绫"]),
            redirects_payload({}),
            categories_payload([]),
        ])

        stats = sync_site(store, transport, VCPEDIA, interval=0)

        assert stats.completed is True
        assert stats.failed == 1
        assert stats.pages == 1

    def test_consecutive_failures_abort_after_threshold(self, tmp_path):
        store = new_store(tmp_path)
        transport = ScriptedTransport([RuntimeError("boom"), RuntimeError("boom")])

        stats = sync_site(store, transport, VCPEDIA, interval=0, max_fail=2)

        assert stats.completed is False
        assert stats.failed == 2
        assert "连续失败" in stats.aborted

    def test_abort_keeps_cursor_for_retry(self, tmp_path):
        store = new_store(tmp_path)
        transport = ScriptedTransport([
            pages_payload(["乐正绫"], {"apcontinue": "洛", "continue": "-||"}),
            RuntimeError("boom"),
            RuntimeError("boom"),
        ])

        stats = sync_site(store, transport, VCPEDIA, interval=0, max_fail=2)

        assert stats.aborted
        assert store.get_cursor(SITE, "pages")["apcontinue"] == "洛"
        assert store.is_ready(SITE) is False, "没跑完的枚举不算就绪"


class TestEmptySite:
    def test_no_categories_still_completes(self, tmp_path):
        store = new_store(tmp_path)
        transport = ScriptedTransport([
            pages_payload([]),
            redirects_payload({}),
            categories_payload([]),
        ])

        stats = sync_site(store, transport, VCPEDIA, interval=0)

        assert stats.completed is True
        assert store.is_ready(SITE) is False, "零页面时索引视为不可用"


@pytest.mark.parametrize("payload", [{}, {"query": {}}, {"query": {"allpages": []}}])
def test_empty_payload_shapes_are_tolerated(tmp_path, payload):
    """站点返回残缺结构时不能抛到上层，不能让后台任务整个挂掉。"""
    store = new_store(tmp_path)
    transport = ScriptedTransport([payload, redirects_payload({}), categories_payload([])])
    stats = sync_site(store, transport, VCPEDIA, interval=0)
    assert stats.completed is True
