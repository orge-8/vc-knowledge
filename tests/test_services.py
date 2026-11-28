"""services 编排层测试：注入假 transport，断言请求参数、分页、缓存、异常分支。

这些测试的价值在于「能反向验证」：把实现改回旧写法，测试必须变红。
两处已用真实数据验证过的回归点：

  - `cllimit` 截断分类 → 作品漏 54%（见 test_works_merges_continuation_pages）
  - `generator=search` 无 pageids → 首条结果错位（见 test_client 同类断言）
"""

import asyncio

import pytest

from vc_knowledge import client
from vc_knowledge.services import (
    AuthBlocked,
    HttpError,
    ListService,
    QueryService,
    WorksService,
)
from vc_knowledge.services.http import ApiStatusError, RequestTimeout
from vc_knowledge.services.works_service import is_work_page

from conftest import RecordingTransport, load_fixture


def run(coro):
    return asyncio.run(coro)


# =========================================================== works: 作品过滤


class TestIsWorkPage:
    """作品判定规则的单元测试。每条规则都对应一个实测反例。"""

    def test_song_page_is_work(self):
        kept, reason = is_work_page("普通DISCO", ["VOCALOID中文殿堂曲", "2015年投稿的歌曲"])
        assert kept is True
        assert reason == ""

    def test_no_categories_is_dropped(self):
        """拿不到分类就无法确认是作品，宁可漏掉。"""
        kept, reason = is_work_page("某页面", [])
        assert kept is False
        assert "无分类" in reason

    def test_creator_page_is_dropped(self):
        """`Ilem` 是作者本人页，分类含「创作者」。"""
        kept, reason = is_work_page("Ilem", ["创作者", "小写标题"])
        assert kept is False
        assert reason == "创作者页"

    def test_album_page_is_dropped(self):
        """`2：3` 是专辑页，分类只有「专辑」没有「歌曲」。"""
        kept, reason = is_work_page("2：3", ["音乐专辑"])
        assert kept is False
        assert "专辑" in reason

    def test_album_with_song_category_is_kept(self):
        """同人专辑可能同时带歌曲分类，此时算作品（保守放行）。"""
        kept, _ = is_work_page("某专辑", ["音乐专辑", "2015年投稿的歌曲"])
        assert kept is True

    def test_unrelated_page_is_dropped(self):
        kept, reason = is_work_page("Bilibili", ["视频网站"])
        assert kept is False
        assert "标记" in reason


# =================================================== works: 分类分页（回归重点）


class TestWorksContinuation:
    def test_works_merges_continuation_pages(self):
        """回归测试：不处理 clcontinue 会漏掉一半作品。

        实测 Template:洛天依/2013：
          - 只用首屏（cllimit 截断）：保留 80 首
          - 补齐 3 页：保留 177 首
        这里模拟「首屏 + 一页补全」，断言结果达到 177，而不是 80。
        """
        first = load_fixture("generator_links_lty2013")
        full = load_fixture("generator_links_lty2013_full")

        transport = RecordingTransport([first, {"batchcomplete": "", "query": full["query"]}])
        service = WorksService(transport=transport, cache_ttl_seconds=0, default_limit=200)

        result = run(service.works("洛天依", year="2013"))

        assert result.status == "ok"
        assert result.total == 177, (
            "应为 177 首（补齐后），实际 %d —— 若为 80 说明续页逻辑失效" % result.total
        )
        assert result.message == "", "取全后不应有「结果可能不完整」提示"
        assert len(transport.calls) == 2, "应发 2 次请求（首屏 + 1 次续页）"

    def test_first_page_alone_would_lose_works(self):
        """反向验证：只用首屏响应，结果必须明显少于补齐后。

        这条断言保证「续页逻辑」不是摆设 —— 如果哪天站点不再截断，
        这里会失败并提示需要重新评估。
        """
        first = load_fixture("generator_links_lty2013")
        transport = RecordingTransport([first])
        service = WorksService(transport=transport, cache_ttl_seconds=0, default_limit=200)

        # 人为抹掉 continuation，模拟旧实现的行为
        payload = dict(first)
        payload.pop("continue", None)
        transport.responses = [payload]
        result = run(service.works("洛天依", year="2013"))

        assert result.total < 100, "首屏截断时保留数应明显偏小（实测 80）"
        assert result.total < 177

    def test_continuation_is_capped(self):
        """续页次数有上限，不会无底洞地打请求。

        构造一个永远返回 continuation 的响应（恶意/异常情形）：
        必须在上限处停下，并如实说明结果可能不完整。

        响应序列：1 次模板名搜索（定位裸模板）+ 首屏 + N 次续页。
        """
        from vc_knowledge.services.works_service import _MAX_EXTRA_PAGES

        search_payload = {
            "batchcomplete": "",
            "query": {"search": [{"title": "Template:某人", "ns": 10}]},
        }
        loop_payload = {
            "batchcomplete": "",
            "query": {"pages": {"1": {"title": "某歌曲", "pageid": 1,
                                      "categories": [{"title": "Category:2020年投稿的歌曲"}]}}},
            "continue": {"clcontinue": "1|某分类", "continue": "||info"},
        }
        transport = RecordingTransport(
            [search_payload] + [dict(loop_payload) for _ in range(_MAX_EXTRA_PAGES + 5)]
        )
        service = WorksService(transport=transport, cache_ttl_seconds=0)

        result = run(service.works("某人"))

        assert len(transport.calls) == 1 + _MAX_EXTRA_PAGES + 1, (
            "应为「1 次模板搜索 + 首屏 + %d 次续页」，实际 %d 次"
            % (_MAX_EXTRA_PAGES, len(transport.calls))
        )
        assert result.message, "未取全时必须如实提示，不能假装完整"

    def test_missing_template_returns_not_found(self):
        transport = RecordingTransport([load_fixture("generator_links_missing")])
        service = WorksService(transport=transport, cache_ttl_seconds=0)

        result = run(service.works("这个模板一定不存在ZZZ9999"))

        assert result.status == "not_found"
        # 走的是「先搜模板名 → 搜不到」路径，不是直接判模板不存在
        assert len(transport.calls) == 1


# ================================================= works: 模板定位与歧义


class TestWorksResolve:
    def test_exact_template_match_is_used_directly(self):
        """`ilem` 唯一精确命中 `Template:Ilem`，应直接用它取作品。

        注意：实测 `ns=10` 搜 `ilem` 会混入 `Template:教主`、`Template:Couple`
        等无关模板，但它们都不满足「精确同名」，所以不会被选中 ——
        歧义判定基于精确匹配，不是基于搜索结果条数。
        """
        transport = RecordingTransport([
            load_fixture("template_search_ilem"),
            load_fixture("generator_links_ilem_full"),
        ])
        service = WorksService(transport=transport, cache_ttl_seconds=0, default_limit=200)

        result = run(service.works("ilem"))

        assert result.status == "ok"
        assert result.template == "Ilem", "应选中精确命中的 Ilem（首字母大小写不敏感）"
        assert len(transport.calls) == 2, "1 次定位模板 + 1 次取作品"

    def test_ambiguous_when_no_bare_name_can_be_resolved(self):
        """多个候选且**没有**不带斜杠的裸名字时，必须列候选让人挑。

        构造：查询词只命中带年份后缀的模板，无法判断该用哪个年份。
        此时不能擅自选第一个 —— 选错就是返回别人/别的年份的作品清单。
        """
        payload = {
            "batchcomplete": "",
            "query": {"search": [
                {"title": "Template:某创作者/2015", "ns": 10},
                {"title": "Template:某创作者/2016", "ns": 10},
            ]},
        }
        transport = RecordingTransport([payload])
        service = WorksService(transport=transport, cache_ttl_seconds=0)

        result = run(service.works("某创作者"))

        assert result.status == "ambiguous"
        assert result.candidates, "多候选必须列出来"
        assert result.template == "", "歧义时不得擅自选定模板"
        assert len(transport.calls) == 1, "歧义时应立即返回，不再取作品"

    def test_bare_name_preferred_over_year_variants(self):
        """`洛天依` 会命中 `Template:洛天依` + `/2012`…`/2023` 共 10 个。

        不带年份后缀的那个是全集，应直接采用，而不是要求用户挑选。
        """
        transport = RecordingTransport([
            load_fixture("template_search_luotianyi"),
            load_fixture("generator_links_lty2013_full"),
        ])
        service = WorksService(transport=transport, cache_ttl_seconds=0, default_limit=200)

        result = run(service.works("洛天依"))

        assert result.template == "洛天依", "应选中不带年份后缀的裸模板名"
        assert result.status == "ok"

    def test_year_template_shortcut(self):
        """指定年份时先直试 Template:{名字}/{年份}，命中就不搜模板名。"""
        transport = RecordingTransport([load_fixture("generator_links_lty2013_full")])
        service = WorksService(transport=transport, cache_ttl_seconds=0, default_limit=200)

        result = run(service.works("洛天依", year="2013"))

        assert result.status == "ok"
        assert result.template == "洛天依/2013"
        assert len(transport.calls) == 1, "分年模板应一次命中，不回退搜模板名"
        assert transport.calls[0]["titles"] == "Template:洛天依/2013"

    def test_non_numeric_year_falls_back(self):
        """非数字年份 → 回退到模板名搜索，再走裸名字路径。"""
        transport = RecordingTransport([
            load_fixture("template_search_luotianyi"),
            load_fixture("generator_links_lty2013_full"),
        ])
        service = WorksService(transport=transport, cache_ttl_seconds=0, default_limit=200)

        result = run(service.works("洛天依", year="去年"))

        assert result.template == "洛天依", "应回退到裸模板名，而不是带「去年」"
        assert len(transport.calls) == 2, "1 次模板搜索 + 1 次取作品"


# ================================================================ works: 缓存


class TestWorksCache:
    def test_cache_hit_avoids_second_request(self):
        transport = RecordingTransport([load_fixture("generator_links_lty2013_full")])
        service = WorksService(transport=transport, cache_ttl_seconds=300, default_limit=200)

        first = run(service.works("洛天依", year="2013"))
        calls_after_first = len(transport.calls)
        second = run(service.works("洛天依", year="2013"))

        assert first is second, "应返回同一个缓存对象"
        assert len(transport.calls) == calls_after_first, "命中缓存不应再发请求"

    def test_ttl_zero_disables_cache(self):
        transport = RecordingTransport([
            load_fixture("generator_links_lty2013_full"),
            load_fixture("generator_links_lty2013_full"),
        ])
        service = WorksService(transport=transport, cache_ttl_seconds=0, default_limit=200)

        run(service.works("洛天依", year="2013"))
        run(service.works("洛天依", year="2013"))

        assert len(transport.calls) == 2, "禁用缓存时每次都发请求"


# =============================================================== lookup: 查询


class TestQueryService:
    def test_exact_title_hit_returns_summary(self):
        transport = RecordingTransport([load_fixture("search_le_zhengling")])
        service = QueryService(transport=transport, cache_ttl_seconds=0)

        result = run(service.lookup("乐正绫"))

        assert result.status == "ok"
        assert result.page is not None
        assert result.page.title == "乐正绫"
        assert result.page.summary

    def test_case_insensitive_exact_match(self):
        """传 `ilem` 站点回 `Ilem`：首字母自动大写不应导致判定失败。

        实测这是真实行为（MediaWiki $wgCapitalLinks）。
        构造**两条**候选：否则会命中「唯一候选」兜底分支，
        测不出精确匹配本身的比较逻辑（反向验证时这类测试会漏网）。
        """
        payload = {
            "batchcomplete": "",
            "query": {"pages": {
                "1": {"pageid": 1, "index": 1, "title": "Ilem",
                      "extract": "某创作者", "fullurl": "https://vcpedia.cn/Ilem"},
                "2": {"pageid": 2, "index": 2, "title": "Ilem的某个作品",
                      "extract": "某歌曲", "fullurl": "https://vcpedia.cn/x"},
            }},
        }
        transport = RecordingTransport([payload])
        service = QueryService(transport=transport, cache_ttl_seconds=0)

        result = run(service.lookup("ilem"))

        assert result.status == "ok"
        assert result.page is not None
        assert result.page.title == "Ilem", "首字母大小写不敏感，应命中 Ilem"
        assert result.page.title != "Ilem的某个作品"

    def test_non_leading_case_difference_is_still_different(self):
        """`titles_match` 只对首字母不敏感，其余字符仍敏感。

        这是 MediaWiki 的真实语义。全文 lower() 比较会把两个
        确实不同的标题判成同一个，那比严格相等更危险。
        """
        from vc_knowledge.client import titles_match

        assert titles_match("Ilem", "ilem") is True
        assert titles_match("ILEM", "ilem") is False, "非首字母的大写差异不是同一页面"
        assert titles_match("普通DISCO", "普通disco") is False

    def test_ambiguous_query_returns_candidates(self):
        """搜 `乐正绫` 会同时命中演唱会、生日会、甚至恶搞条目。

        只有标题完全相等才算主词条；这里把它替换掉以验证歧义分支。
        """
        payload = load_fixture("search_le_zhengling")
        # 抹掉精确命中的那一条，模拟「没有唯一主词条」
        pages = payload["query"]["pages"]
        for key in list(pages):
            if pages[key]["title"] == "乐正绫":
                del pages[key]
        transport = RecordingTransport([payload])
        service = QueryService(transport=transport, cache_ttl_seconds=0)

        result = run(service.lookup("乐正绫"))

        assert result.status == "ambiguous"
        assert result.candidates
        assert result.page is None, "歧义时不得给主词条"

    def test_not_found(self):
        payload = {"batchcomplete": "", "query": {"searchinfo": {"totalhits": 0}, "search": []}}
        transport = RecordingTransport([payload])
        service = QueryService(transport=transport, cache_ttl_seconds=0)

        result = run(service.lookup("完全不存在ZZZ9999"))

        assert result.status == "not_found"
        assert result.message

    def test_candidates_mode_always_returns_list(self):
        transport = RecordingTransport([load_fixture("search_le_zhengling")])
        service = QueryService(transport=transport, cache_ttl_seconds=0)

        result = run(service.lookup("乐正绫", mode="candidates"))

        assert result.status == "ambiguous"
        assert len(result.candidates) == 5
        assert result.page is None

    def test_http_error_propagates_not_swallowed(self):
        """传输层故障必须抛出去，不能变成「没查到」。

        否则 LLM 会把「网络挂了」说成「VCPedia 没有这个词条」。
        """
        transport = RecordingTransport([RequestTimeout("请求超时")])
        service = QueryService(transport=transport, cache_ttl_seconds=0)

        with pytest.raises(RequestTimeout):
            run(service.lookup("乐正绫"))

    def test_auth_blocked_propagates(self):
        transport = RecordingTransport([AuthBlocked("VCPedia 返回 403")])
        service = QueryService(transport=transport, cache_ttl_seconds=0)

        with pytest.raises(AuthBlocked):
            run(service.lookup("乐正绫"))


# ========================================================== query: 查询词归一


class TestNormalizeQuery:
    def test_strips_conversational_prefix(self):
        from vc_knowledge.services.query_service import normalize_query

        assert normalize_query("帮我查查乐正绫是谁") == "乐正绫"
        assert normalize_query("请问普通DISCO是什么") == "普通DISCO"

    def test_strips_trailing_punctuation(self):
        from vc_knowledge.services.query_service import normalize_query

        assert normalize_query("乐正绫？") == "乐正绫"

    def test_keeps_plain_title_untouched(self):
        from vc_knowledge.services.query_service import normalize_query

        assert normalize_query("乐正绫") == "乐正绫"

    def test_never_returns_empty(self):
        from vc_knowledge.services.query_service import normalize_query

        assert normalize_query("帮我查") == "帮我查", "削空时必须回退原文"


# ================================================================ list: 列表


class TestListService:
    def test_list_category_reports_total(self):
        transport = RecordingTransport([load_fixture("category_search_diantang")])
        service = ListService(transport=transport, cache_ttl_seconds=0)

        result = run(service.list_category("VOCALOID中文殿堂曲", limit=20))

        assert result.status == "ok"
        assert result.total == 1970, "总数必须来自 totalhits"
        assert len(result.titles) <= 20, "必须硬截断"
        assert result.category_url

    def test_parent_category_lists_subcategories(self):
        """父分类只含子分类：incategory 命中 0，补一次 subcat。"""
        transport = RecordingTransport([
            load_fixture("category_search_parent"),
            load_fixture("subcategory_parent"),
        ])
        service = ListService(transport=transport, cache_ttl_seconds=0)

        result = run(service.list_category("殿堂曲"))

        assert result.status == "ok"
        assert result.subcategories
        assert "子分类" in result.message
        assert len(transport.calls) == 2, "父分类应补发一次 subcat 请求"

    def test_category_prefix_normalized(self):
        transport = RecordingTransport([load_fixture("category_search_diantang")])
        service = ListService(transport=transport, cache_ttl_seconds=0)

        run(service.list_category("Category:VOCALOID中文殿堂曲"))

        assert transport.calls[0]["srsearch"] == 'incategory:"VOCALOID中文殿堂曲"', \
            "Category: 前缀必须削掉，否则 incategory 匹配不到"

    def test_missing_category(self):
        transport = RecordingTransport([
            load_fixture("category_search_missing"),
            load_fixture("subcategory_missing"),
        ])
        service = ListService(transport=transport, cache_ttl_seconds=0)

        result = run(service.list_category("完全不存在的分类ZZZ9999"))

        assert result.status == "not_found"
        assert result.message

    def test_limit_is_capped(self):
        transport = RecordingTransport([load_fixture("category_search_diantang")])
        service = ListService(transport=transport, cache_ttl_seconds=0)

        run(service.list_category("VOCALOID中文殿堂曲", limit=999))

        assert transport.calls[0]["srlimit"] == "50", "上限必须夹到 50"

    def test_subcategory_failure_degrades_gracefully(self):
        """补 subcat 失败不拖累主结论（就当分类是空的）。"""
        transport = RecordingTransport([
            load_fixture("category_search_parent"),
            ApiStatusError("HTTP 500"),
        ])
        service = ListService(transport=transport, cache_ttl_seconds=0)

        result = run(service.list_category("殿堂曲"))

        assert result.status == "not_found", "拿不到子分类时降级为 not_found"