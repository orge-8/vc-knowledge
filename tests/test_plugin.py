"""插件层测试：FakeHost 走完整生命周期，验证三个 Tool 的返回值与错误文案。

重点不是「能跑」，而是这几条对 LLM 行为有直接影响的性质：

  1. 网络故障必须 `success=False`，业务「没查到」必须 `success=True`
     —— 混在一起 LLM 会说「VCPedia 没有这个词条」
  2. 格式化输出里必须带链接，LLM 才能引用来源
  3. 列表超限时要说明「共 N 个，只列了前 M 个」，否则会被当成全集转述
"""

import asyncio

import pytest

from vc_knowledge.plugin import VcKnowledge, create_plugin
from vc_knowledge.services.http import AuthBlocked, RequestTimeout

from conftest import RecordingTransport, load_fixture

HOST_DIR = __file__


def run(coro):
    return asyncio.run(coro)


@pytest.fixture
def plugin():
    """构造插件实例，配好 ctx 与默认配置（不调 on_load，避免建真连接）。"""
    from tests.fakehost import FakeHost, bind_context, build_context, get_default_config

    instance = create_plugin()
    host = FakeHost(plugin_id="org.orge-8.vc-knowledge")
    ctx = build_context("org.orge-8.vc-knowledge", rpc_call=host.rpc_call)
    bind_context(instance, ctx, get_default_config(type(instance).config_model))
    return instance, host


def inject_transport(instance, transport):
    """把假 transport 塞进插件的 service，跳过真实网络。

    直接复用 _ensure_services 组好的 service 会连真网，
    所以这里手动替换 transport 并重建三个 service。
    """
    from vc_knowledge.services import ListService, QueryService, WorksService

    instance._transport = transport
    cfg = instance.config
    instance._query = QueryService(
        transport=transport,
        prefer_exact_title=cfg.tool.prefer_exact_title,
        cache_ttl_seconds=0,
        default_max_candidates=cfg.result.max_candidates,
    )
    instance._lister = ListService(
        transport=transport, cache_ttl_seconds=0, default_limit=cfg.result.list_limit
    )
    instance._works = WorksService(
        transport=transport, cache_ttl_seconds=0, default_limit=cfg.result.works_limit
    )


# --------------------------------------------------------------- 生命周期


class TestLifecycle:
    def test_create_plugin_returns_instance(self):
        assert isinstance(create_plugin(), VcKnowledge)

    def test_tools_are_registered(self):
        """三个工具都得挂上，否则 LLM 看不到。"""
        names = [name for name in dir(VcKnowledge) if name.startswith("tool_")]
        assert sorted(names) == ["tool_vc_list", "tool_vc_lookup", "tool_vc_works"]

    def test_on_load_does_not_make_network_request(self, plugin):
        """on_load 不做握手预热：预热解决不了出口抖动，只会白打站点一次。"""
        instance, host = plugin
        run(instance.on_load())
        assert host.calls == [], "on_load 不应发起任何能力调用"
        run(instance.on_unload())

    def test_config_update_closes_transport(self, plugin):
        instance, _ = plugin

        class Dummy:
            def close(self):
                self.closed = True

            closed = False

        dummy = Dummy()
        instance._transport = dummy
        instance._query = object()  # 非 None，模拟已初始化

        run(instance.on_config_update("self", {}, "0.1.0"))

        assert dummy.closed is True, "配置更新应关闭旧连接"
        assert instance._query is None, "服务应重建"


# --------------------------------------------------------------- lookup Tool


class TestLookupTool:
    def test_success_returns_summary_with_url(self, plugin):
        instance, _ = plugin
        inject_transport(instance, RecordingTransport([load_fixture("search_le_zhengling")]))

        result = run(instance.tool_vc_lookup(query="乐正绫"))

        assert result["success"] is True
        assert "乐正绫" in result["content"]
        assert "https://vcpedia.cn/" in result["content"], "必须带链接供 LLM 引用"

    def test_empty_query_rejected_without_network(self, plugin):
        instance, _ = plugin
        transport = RecordingTransport([])
        inject_transport(instance, transport)

        result = run(instance.tool_vc_lookup(query="   "))

        assert result["success"] is False
        assert result["error"] == "empty_query"
        assert transport.calls == [], "空查询不应发请求"

    def test_ambiguous_returns_candidate_list(self, plugin):
        instance, _ = plugin
        payload = load_fixture("search_le_zhengling")
        pages = payload["query"]["pages"]
        for key in list(pages):
            if pages[key]["title"] == "乐正绫":
                del pages[key]
        inject_transport(instance, RecordingTransport([payload]))

        result = run(instance.tool_vc_lookup(query="乐正绫"))

        assert result["success"] is True, "歧义是正常业务结果，调用本身成功"
        assert "1." in result["content"], "候选要编号"

    def test_not_found_is_success_not_failure(self, plugin):
        """词条不存在 → success=True。这与「网络挂了」是两件不同的事。"""
        instance, _ = plugin
        payload = {"batchcomplete": "", "query": {"searchinfo": {"totalhits": 0}, "search": []}}
        inject_transport(instance, RecordingTransport([payload]))

        result = run(instance.tool_vc_lookup(query="完全不存在ZZZ9999"))

        assert result["success"] is True
        assert "未找到" in result["content"] or "没有" in result["content"]

    def test_timeout_is_failure_with_reason(self, plugin):
        """超时必须 success=False：否则 LLM 会说「VCPedia 没有这个词条」。"""
        instance, _ = plugin
        inject_transport(instance, RecordingTransport([RequestTimeout("timed out")]))

        result = run(instance.tool_vc_lookup(query="乐正绫"))

        assert result["success"] is False
        assert "超时" in result["content"]
        assert result["error"] == "RequestTimeout"

    def test_auth_blocked_explains_anubis(self, plugin):
        instance, _ = plugin
        inject_transport(instance, RecordingTransport([AuthBlocked("403")]))

        result = run(instance.tool_vc_lookup(query="乐正绫"))

        assert result["success"] is False
        assert "403" in result["content"]
        assert "Anubis" in result["content"], "必须提示反爬原因，否则排障会误判成网络问题"

    def test_invalid_mode_falls_back_to_summary(self, plugin):
        instance, _ = plugin
        inject_transport(instance, RecordingTransport([load_fixture("search_le_zhengling")]))

        result = run(instance.tool_vc_lookup(query="乐正绫", mode="乱写的模式"))

        assert result["success"] is True


# ---------------------------------------------------------------- list Tool


class TestListTool:
    def test_reports_total_and_truncation(self, plugin):
        instance, _ = plugin
        inject_transport(instance, RecordingTransport([load_fixture("category_search_diantang")]))

        result = run(instance.tool_vc_list(category="VOCALOID中文殿堂曲", limit=5))

        assert result["success"] is True
        assert "1970" in result["content"], "必须报总数"
        assert "前 5 个" in result["content"], "必须说明只列了前 N 个"
        assert "分类页" in result["content"] or "https://" in result["content"]

    def test_parent_category_lists_subcategories(self, plugin):
        instance, _ = plugin
        inject_transport(instance, RecordingTransport([
            load_fixture("category_search_parent"),
            load_fixture("subcategory_parent"),
        ]))

        result = run(instance.tool_vc_list(category="殿堂曲"))

        assert result["success"] is True
        assert "子分类" in result["content"]

    def test_empty_category_rejected(self, plugin):
        instance, _ = plugin
        transport = RecordingTransport([])
        inject_transport(instance, transport)

        result = run(instance.tool_vc_list(category=""))

        assert result["success"] is False
        assert result["error"] == "empty_category"
        assert transport.calls == []


# --------------------------------------------------------------- works Tool


class TestWorksTool:
    def test_reports_works_with_count(self, plugin):
        instance, _ = plugin
        inject_transport(instance, RecordingTransport([load_fixture("generator_links_lty2013_full")]))

        result = run(instance.tool_vc_works(name="洛天依", year="2013", limit=10))

        assert result["success"] is True
        assert "177" in result["content"], "应报补齐后的作品总数"
        assert "Template:洛天依/2013" in result["content"]
        assert "https://vcpedia.cn/Template" in result["content"], "必须给模板页链接"

    def test_dropped_noise_is_disclosed(self, plugin):
        """剔除噪声要说明，否则用户会以为模板里只有这些。

        响应顺序：1 次模板名搜索（定位 Ilem）+ 1 次取作品。
        """
        instance, _ = plugin
        inject_transport(instance, RecordingTransport([
            load_fixture("template_search_ilem"),
            load_fixture("generator_links_ilem_full"),
        ]))

        result = run(instance.tool_vc_works(name="ilem", limit=5))

        assert result["success"] is True
        assert "剔除" in result["content"]

    def test_incomplete_result_is_disclosed(self, plugin):
        """分类未取全时，输出里必须带提示，不能被当成完整清单转述。"""
        instance, _ = plugin
        loop = {
            "batchcomplete": "",
            "query": {"pages": {"1": {"title": "某歌曲", "pageid": 1,
                                      "categories": [{"title": "Category:2020年投稿的歌曲"}]}}},
            "continue": {"clcontinue": "1|c", "continue": "||info"},
        }
        search = {"batchcomplete": "", "query": {"search": [{"title": "Template:某人", "ns": 10}]}}
        inject_transport(instance, RecordingTransport([search] + [dict(loop) for _ in range(10)]))

        result = run(instance.tool_vc_works(name="某人"))

        assert result["success"] is True
        assert "注：" in result["content"], "未取全必须显式提示"

    def test_empty_name_rejected(self, plugin):
        instance, _ = plugin
        transport = RecordingTransport([])
        inject_transport(instance, transport)

        result = run(instance.tool_vc_works(name=""))

        assert result["success"] is False
        assert result["error"] == "empty_name"
        assert transport.calls == []

    def test_ambiguous_asks_user_to_specify(self, plugin):
        instance, _ = plugin
        payload = {
            "batchcomplete": "",
            "query": {"search": [
                {"title": "Template:某创作者/2015", "ns": 10},
                {"title": "Template:某创作者/2016", "ns": 10},
            ]},
        }
        inject_transport(instance, RecordingTransport([payload]))

        result = run(instance.tool_vc_works(name="某创作者"))

        assert result["success"] is True
        assert "指明" in result["content"], "歧义时应要求指定具体模板"


# --------------------------------------------------------------- 格式化辅助


class TestFormatting:
    def test_truncate_compacts_whitespace(self):
        from vc_knowledge.plugin import _truncate

        assert _truncate("a\n\n  b\t c", 100) == "a b c"

    def test_truncate_adds_ellipsis(self):
        from vc_knowledge.plugin import _truncate

        out = _truncate("x" * 50, 10)
        assert len(out) == 10
        assert out.endswith("…")


class TestSongBoundaryHint:
    """歌曲词条要提示「不含歌词与署名」，非歌曲词条不该出现这行。

    这行的作用是防幻觉（别把摘要当歌词、别编作词作曲），
    但它只在 `ok` 分支、且分类命中强信号时出现——候选列表分支没有分类数据，
    加了会指错条目。
    """

    def test_song_page_gets_boundary_hint(self, plugin):
        instance, _ = plugin
        inject_transport(instance, RecordingTransport([load_fixture("search_putong_disco")]))

        result = run(instance.tool_vc_lookup(query="普通DISCO"))

        assert result["success"] is True
        assert "歌词原文" in result["content"], "歌曲词条必须说明摘要里没有歌词"

    def test_character_page_has_no_hint(self, plugin):
        instance, _ = plugin
        inject_transport(instance, RecordingTransport([load_fixture("search_le_zhengling")]))

        result = run(instance.tool_vc_lookup(query="乐正绫"))

        assert result["success"] is True
        assert "歌词原文" not in result["content"], "角色词条不该出现有关歌词的提示"
