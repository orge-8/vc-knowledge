"""索引存储的测试：建表幂等、写入去重、游标、重定向指向的保留规则。

有一条容易写错的语义单独测：重定向与条目是分两轮抓的，
**后到的空 target 不能把先前的指向冲掉**，否则别名映射会在第二轮流跑后消失。
"""

from vc_knowledge.index.store import IndexStore

SITE = "vcpedia"


def new_store(tmp_path):
    return IndexStore(tmp_path / "idx.db")


class TestSchema:
    def test_open_twice_is_idempotent(self, tmp_path):
        path = tmp_path / "idx.db"
        first = IndexStore(path)
        assert first.counts(SITE)["pages"] == 0
        first.close()
        second = IndexStore(path)
        assert second.counts(SITE)["pages"] == 0
        second.close()


class TestPages:
    def test_insert_counts_new_rows_only(self, tmp_path):
        store = new_store(tmp_path)
        rows = [("乐正绫", "乐正绫", False, ""), ("普通disco", "普通disco", False, "")]
        assert store.upsert_pages(SITE, rows) == 2
        assert store.upsert_pages(SITE, rows) == 0, "重复写入必须返回 0"
        assert store.counts(SITE)["pages"] == 2

    def test_redirect_target_survives_empty_later_row(self, tmp_path):
        store = new_store(tmp_path)
        store.upsert_pages(SITE, [("教主", "教主", True, "ilem")])
        store.upsert_pages(SITE, [("教主", "教主", True, "")])
        assert store.redirect_target(SITE, "教主") == "ilem"

    def test_find_by_norm(self, tmp_path):
        store = new_store(tmp_path)
        store.upsert_pages(SITE, [("普通DISCO", "普通disco", False, "")])
        assert store.find_by_norm(SITE, "普通disco") == ["普通DISCO"]
        assert store.find_by_norm(SITE, "不存在") == []

    def test_prefix_search_skips_redirects(self, tmp_path):
        store = new_store(tmp_path)
        store.upsert_pages(
            SITE,
            [
                ("洛天依", "洛天依", False, ""),
                ("洛天依十周年", "洛天依十周年", False, ""),
                ("洛天", "洛天", True, "洛天依"),
            ],
        )
        hits = store.find_prefix(SITE, "洛天", limit=10)
        assert "洛天依" in hits
        assert "洛天" not in hits, "重定向不该进候选池"

    def test_prefix_special_chars_are_neutralised(self, tmp_path):
        """LIKE 的 % 与 _ 必须被去掉，否则用户输入 % 会匹配全库。"""
        store = new_store(tmp_path)
        store.upsert_pages(SITE, [("abc", "abc", False, "")])
        assert store.find_prefix(SITE, "%") == []


class TestCategories:
    def test_insert_and_lookup(self, tmp_path):
        store = new_store(tmp_path)
        assert store.upsert_categories(SITE, [("VOCALOID中文殿堂曲", "vocaloid中文殿堂曲")]) == 1
        assert store.upsert_categories(SITE, [("VOCALOID中文殿堂曲", "vocaloid中文殿堂曲")]) == 0
        assert store.find_category(SITE, "vocaloid中文殿堂曲") == "VOCALOID中文殿堂曲"
        assert store.find_category(SITE, "没有") == ""


class TestCursorAndReady:
    def test_not_ready_before_any_page(self, tmp_path):
        store = new_store(tmp_path)
        assert store.is_ready(SITE) is False

    def test_ready_requires_completed_page_phase(self, tmp_path):
        store = new_store(tmp_path)
        store.upsert_pages(SITE, [("乐正绫", "乐正绫", False, "")])
        assert store.is_ready(SITE) is False, "抓到页面但没跑完枚举时不算就绪"
        store.set_meta(SITE, "done:pages", "2026-11-28T08:00:00")
        assert store.is_ready(SITE) is True

    def test_cursor_roundtrip(self, tmp_path):
        store = new_store(tmp_path)
        store.set_cursor(SITE, "pages", {"apcontinue": "Deepvocal", "continue": "-||"})
        assert store.get_cursor(SITE, "pages") == {
            "apcontinue": "Deepvocal",
            "continue": "-||",
        }
        store.set_cursor(SITE, "pages", {})
        assert store.get_cursor(SITE, "pages") == {}

    def test_broken_cursor_json_returns_empty(self, tmp_path):
        store = new_store(tmp_path)
        store.set_meta(SITE, "cursor:pages", "{not json")
        assert store.get_cursor(SITE, "pages") == {}


class TestClearSite:
    def test_clear_removes_rows_and_cursors(self, tmp_path):
        store = new_store(tmp_path)
        store.upsert_pages(SITE, [("乐正绫", "乐正绫", False, "")])
        store.upsert_categories(SITE, [("殿堂曲", "殿堂曲")])
        store.set_cursor(SITE, "pages", {"apcontinue": "x"})
        store.set_meta(SITE, "done:pages", "2026-11-28T08:00:00")

        store.clear_site(SITE)

        assert store.counts(SITE) == {"pages": 0, "redirects": 0, "categories": 0}
        assert store.get_cursor(SITE, "pages") == {}, "清空后不能从旧游标续跑"
