"""索引解析器的测试：归一化规则 + 命中路径 + 未就绪时的降级。

归一化规则借自 mohobot，但只保留与标题匹配有关的部分。这里锁死三条行为：
  1. 括号后缀只生成候选，不当唯一键；
  2. 重定向只跳一层（连环重定向交给在线接口自己跟随）；
  3. 前缀命中要求唯一，多个命中交给在线搜索列候选。
"""

from vc_knowledge.index.resolver import (
    IndexResolver,
    alias_keys,
    bracket_core,
    normalize_key,
)
from vc_knowledge.index.store import IndexStore

SITE = "vcpedia"


def build(tmp_path, rows=None, categories=None, ready=True):
    store = IndexStore(tmp_path / "idx.db")
    if rows:
        store.upsert_pages(SITE, rows)
    if categories:
        store.upsert_categories(
            SITE, [(name, normalize_key(name)) for name in categories]
        )
    if ready:
        store.set_meta(SITE, "done:pages", "2026-11-28T08:00:00")
    return IndexResolver(store, SITE)


class TestNormalize:
    def test_keeps_alnum_and_cjk(self):
        assert normalize_key("普通 DISCO!") == "普通disco"

    def test_nfkc_folds_fullwidth(self):
        assert normalize_key("ＯＫ") == normalize_key("OK")

    def test_drops_feat_clause(self):
        assert normalize_key("歌名 feat. 某人") == "歌名"

    def test_drops_punctuation(self):
        assert normalize_key("《霜雪千年》") == "霜雪千年"

    def test_empty(self):
        assert normalize_key("") == ""
        assert normalize_key("   ") == ""


class TestBracket:
    def test_core_strips_trailing_bracket(self):
        assert bracket_core("彼岸花(洛天依)") == "彼岸花"

    def test_core_strips_only_one_layer(self):
        assert bracket_core("X(中文版)(洛天依)") == "X(中文版)"

    def test_core_without_bracket_is_identity(self):
        assert bracket_core("洛天依") == "洛天依"

    def test_alias_keys_include_both(self):
        keys = alias_keys("彼岸花(洛天依)")
        assert "彼岸花洛天依" in keys
        assert "彼岸花" in keys

    def test_alias_keys_dedupe(self):
        assert alias_keys("洛天依") == ["洛天依"]


class TestResolve:
    def test_exact_hit(self, tmp_path):
        resolver = build(tmp_path, [("乐正绫", "乐正绫", False, "")])
        hit = resolver.resolve("乐正绫")
        assert hit is not None and hit.title == "乐正绫" and hit.via == "exact"

    def test_normalized_hit(self, tmp_path):
        """用户写「普通disco」，索引里是「普通DISCO」——归一后命中。"""
        resolver = build(tmp_path, [("普通DISCO", normalize_key("普通DISCO"), False, "")])
        hit = resolver.resolve("普通 disco")
        assert hit is not None and hit.title == "普通DISCO"

    def test_core_hit_via_bracket(self, tmp_path):
        resolver = build(tmp_path, [("彼岸花", "彼岸花", False, "")])
        hit = resolver.resolve("彼岸花(洛天依)")
        assert hit is not None and hit.title == "彼岸花" and hit.via == "core"

    def test_redirect_followed_once(self, tmp_path):
        resolver = build(tmp_path, [("教主", "教主", True, "ilem")])
        hit = resolver.resolve("教主")
        assert hit is not None and hit.title == "ilem" and hit.via == "redirect"

    def test_redirect_chain_is_not_followed_twice(self, tmp_path):
        """连环重定向只跳一层：多跳一次就多一次猜错的机会。"""
        resolver = build(
            tmp_path,
            [("A", "a", True, "B"), ("B", "b", True, "C")],
        )
        hit = resolver.resolve("A")
        assert hit is not None and hit.title == "B"

    def test_prefix_only_when_unique(self, tmp_path):
        resolver = build(tmp_path, [("洛天依", "洛天依", False, "")])
        hit = resolver.resolve("洛天")
        assert hit is not None and hit.title == "洛天依" and hit.via == "prefix"

    def test_ambiguous_prefix_returns_none(self, tmp_path):
        """「洛天」能前缀命中两条时，不该替用户挑一个。"""
        resolver = build(
            tmp_path,
            [("洛天依", "洛天依", False, ""), ("洛天依十周年", "洛天依十周年", False, "")],
        )
        assert resolver.resolve("洛天") is None

    def test_miss_returns_none(self, tmp_path):
        resolver = build(tmp_path, [("乐正绫", "乐正绫", False, "")])
        assert resolver.resolve("完全不存在的词条") is None

    def test_not_ready_returns_none(self, tmp_path):
        resolver = build(tmp_path, [("乐正绫", "乐正绫", False, "")], ready=False)
        assert resolver.resolve("乐正绫") is None, "索引未就绪时必须退回在线搜索"

    def test_empty_query(self, tmp_path):
        resolver = build(tmp_path, [("乐正绫", "乐正绫", False, "")])
        assert resolver.resolve("   ") is None


class TestResolveCategory:
    def test_hit(self, tmp_path):
        resolver = build(tmp_path, categories=["VOCALOID中文殿堂曲"])
        assert resolver.resolve_category("VOCALOID中文殿堂曲") == "VOCALOID中文殿堂曲"

    def test_miss_returns_empty_for_caller_fallback(self, tmp_path):
        resolver = build(tmp_path, categories=["VOCALOID中文殿堂曲"])
        assert resolver.resolve_category("完全不同的分类") == ""
