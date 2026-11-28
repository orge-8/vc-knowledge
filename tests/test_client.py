"""client.py 纯解析层测试：真实 JSON fixture -> dataclass。

这些测试不碰网络，全部用 2026-11-27 抓下的真实响应。
断言的是「真实响应长什么样」而不是「我以为它长什么样」，
所以 fixture 过期时测试会失败，这正是它的价值。
"""

from vc_knowledge import client

from conftest import load_fixture


# --------------------------------------------------------------- 参数构造


class TestBuildParams:
    def test_search_uses_generator_to_get_all_fields_in_one_request(self):
        params = client.build_search_params("乐正绫", 5)
        assert params["generator"] == "search"
        assert params["gsrnamespace"] == "0"
        # 四类字段必须在同一个请求里取，否则会退化成多轮请求
        assert params["prop"] == "extracts|info|categories|pageimages"
        assert params["exintro"] == "1"
        assert params["explaintext"] == "1"

    def test_generator_links_uses_cllimit_max_not_fixed_number(self):
        """回归测试：cllimit=500 会截断分类，导致大量作品被误删。

        实测 Template:洛天依/2013 用 cllimit=500 时 102 页拿不到任何分类，
        保留作品数 177 -> 80（漏 54%）。修复手段就是 cllimit=max + 处理 continue。
        """
        params = client.build_generator_links_params("ilem")
        assert params["cllimit"] == "max", "cllimit 必须为 max，固定数字会截断分类"
        assert params["generator"] == "links"
        assert params["titles"] == "Template:ilem"
        assert params["prop"] == "categories|info"

    def test_category_search_uses_incategory_for_totalhits(self):
        """用 incategory 而非 categorymembers，唯一理由是拿 totalhits。"""
        params = client.build_category_search_params("VOCALOID中文殿堂曲", 20)
        assert params["list"] == "search"
        assert params["srsearch"] == 'incategory:"VOCALOID中文殿堂曲"'

    def test_template_search_is_namespace_10(self):
        params = client.build_template_search_params("ilem")
        assert params["srnamespace"] == "10", "模板搜索必须限定 ns=10，否则混入主命名空间"


# --------------------------------------------------------------- 单页解析


class TestParsePage:
    def test_parse_real_page(self):
        page = client.parse_page_payload(load_fixture("page_ilem"))
        assert page is not None
        # 传 `ilem` 查询，站点返回 `Ilem`：MediaWiki 首字母自动大写，
        # 这是正常行为。查询命中判断因此必须大小写不敏感（见 conftest 说明）。
        assert page.title == "Ilem"
        assert page.title.lower() == "ilem"
        assert page.summary, "真实词条应有摘要"
        assert page.url.startswith("https://vcpedia.cn/")
        assert page.page_id

    def test_parse_missing_page_returns_none(self):
        """MediaWiki 对不存在页面返回 {"-1": {"missing": ""}}。

        不拦的话会把空摘要当成「查到了但没内容」，
        对 LLM 来说这是两种完全不同的结论。
        """
        assert client.parse_page_payload(load_fixture("page_missing")) is None


# --------------------------------------------------------------- 搜索解析


class TestParseSearch:
    def test_parse_search_fixture(self):
        pages = client.parse_search_payload(load_fixture("search_le_zhengling"))
        assert len(pages) == 5
        assert pages[0].title == "乐正绫", "精确命中应排在首位"
        assert all(page.summary for page in pages), "generator=search 应带回摘要"

    def test_search_results_ordered_by_index_not_dict_order(self):
        """MediaWiki pages 是 dict，JSON 顺序不保证。

        实测 `gsrsearch=普通DISCO` 的 dict 顺序是 index 5,1,2,3,4 ——
        不按 index 排会让第 5 名 `单身Disco` 变成首条结果，
        而它显然不是「普通DISCO」本身。

        注意：这个响应**没有** query.pageids，所以只能靠每页的 index。
        """
        payload = load_fixture("search_putong_disco")
        raw = payload["query"]["pages"]
        by_index = sorted(raw.values(), key=lambda page: page["index"])
        parsed = client.parse_search_payload(payload)
        assert [page.title for page in parsed] == [page["title"] for page in by_index]
        assert parsed[0].title == "普通DISCO", "index=1 的条目必须排第一"

    def test_non_dict_payload_raises(self):
        import pytest

        with pytest.raises(client.ApiError):
            client.parse_search_payload([])  # type: ignore[arg-type]


# --------------------------------------------------------------- 分类解析


class TestParseCategory:
    def test_totalhits_is_read_from_searchinfo(self):
        titles, total = client.parse_category_search_payload(
            load_fixture("category_search_diantang")
        )
        assert titles, "殿堂曲分类应有成员"
        assert total == 1970, "总数来自 searchinfo.totalhits，不是返回条数"

    def test_parent_category_returns_zero_hits(self):
        """父分类只含子分类时 incategory 命中 0，要靠 subcat 兜底。"""
        titles, total = client.parse_category_search_payload(
            load_fixture("category_search_parent")
        )
        assert titles == []
        assert total == 0

    def test_subcategories_strip_prefix(self):
        subs = client.parse_subcategory_payload(load_fixture("subcategory_parent"))
        assert len(subs) == 15
        assert all(not name.startswith("Category:") for name in subs)


# --------------------------------------------------- generator=links 解析


class TestParseGeneratorLinks:
    def test_parse_ilem_template(self):
        pages, cont = client.parse_generator_links_payload(load_fixture("generator_links_ilem"))
        assert len(pages) == 87
        assert cont, "ilem 模板的分类超过一页，必须返回续页参数"

        red = [title for title, page in pages.items() if page["missing"]]
        assert len(red) == 3, "ilem 模板实测有 3 条红链"

        # 分类已归一化成去掉 Category: 前缀的字符串
        ilem_page = pages["Ilem"]
        assert any("创作者" in cat for cat in ilem_page["categories"])

    def test_lty2013_needs_multiple_pages(self):
        """洛天依/2013 分类多到 cllimit=max 也要分页，是回归重点。"""
        pages, cont = client.parse_generator_links_payload(
            load_fixture("generator_links_lty2013")
        )
        assert len(pages) == 187
        assert "clcontinue" in cont, "该模板必须触发分类续页"

        no_cats = [
            title
            for title, page in pages.items()
            if not page["categories"] and not page["missing"]
        ]
        assert len(no_cats) > 50, (
            "单页响应里应有大量页面拿不到分类（这正是截断证据）；"
            "实测 %d 页，若这个数变小说明站点或参数变了" % len(no_cats)
        )

    def test_full_fixture_has_no_continuation(self):
        """补齐后的 fixture 不应再有续页参数。"""
        pages, cont = client.parse_generator_links_payload(
            load_fixture("generator_links_lty2013_full")
        )
        assert cont == {}
        assert len(pages) == 187
        no_cats = [
            title
            for title, page in pages.items()
            if not page["categories"] and not page["missing"]
        ]
        assert len(no_cats) <= 3, "补齐后剩 %d 页无分类（应为 2 个非作品页）" % len(no_cats)

    def test_missing_template_returns_empty(self):
        """模板不存在时响应只有 batchcomplete，没有 query。"""
        pages, cont = client.parse_generator_links_payload(
            load_fixture("generator_links_missing")
        )
        assert pages == {}
        assert cont == {}


# --------------------------------------------------------------- 工具函数


class TestHelpers:
    def test_strip_prefix(self):
        assert client.strip_prefix("Category:殿堂曲") == "殿堂曲"
        assert client.strip_prefix("殿堂曲") == "殿堂曲"
        assert client.strip_prefix("") == ""

    def test_page_url_quotes_chinese(self):
        url = client.page_url("乐正绫")
        assert "%" in url, "中文标题必须 URL 编码"
        assert " " not in url

    def test_looks_like_song_accepts_song_categories(self):
        """殿堂/传说/神话曲不含「歌曲」二字，但都以「曲」结尾，必须算歌曲。"""
        assert client.looks_like_song(["洛天依歌曲"]) is True
        assert client.looks_like_song(["VOCALOID中文殿堂曲"]) is True
        assert client.looks_like_song(["3月21日投稿的音乐作品"]) is True

    def test_looks_like_song_rejects_non_song_categories(self):
        """反例来自真实误判：曲艺家是人物、歌曲列表是页面、改编作品不是歌。"""
        assert client.looks_like_song(["曲艺家"]) is False
        assert client.looks_like_song(["歌曲列表"]) is False
        assert client.looks_like_song(["根据歌曲改编的作品"]) is False
        assert client.looks_like_song(["歌手"]) is False
        assert client.looks_like_song(["ACE Studio角色", "VOCALOID角色"]) is False

    def test_looks_like_song_handles_empty(self):
        assert client.looks_like_song([]) is False
        assert client.looks_like_song(["", "  "]) is False

    def test_clean_snippet_removes_html_and_unescapes(self):
        raw = '<span class="searchmatch">乐正绫</span> &amp; 洛天依'
        assert client.clean_snippet(raw) == "乐正绫 & 洛天依"

    def test_user_agent_is_not_a_browser(self):
        """回归测试：改成浏览器 UA 会触发 Anubis 403。

        断言的目标从 client 模块移到了站点描述（sites/vcpedia.py）：
        UA 是站点属性，不是客户端逻辑属性。有人「优化」UA 时这条会立刻失败。
        """
        from vc_knowledge.sites.vcpedia import VCPEDIA

        ua = VCPEDIA.user_agent.lower()
        assert "mozilla" not in ua
        assert "chrome" not in ua
        assert "safari" not in ua
        assert "maibot" in ua