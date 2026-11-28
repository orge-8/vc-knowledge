"""索引查询：把口语写法映射到准确标题。

归一化规则借自 mohobot 的 `normalize.py`，但只保留与标题匹配有关的三条，
歌词/歌手/语种那套（`split_singers`、`detect_language`）在这里没有用途：

  1. NFKC：全角半角、兼容字符统一（「ＯＫ」→「OK」）；
  2. 去 `feat./ft.` 与标点空白：搜索时的噪声不该影响命中；
  3. 尾部括号分两类处理——**括号后缀只当别名，不当唯一键**。
     mohobot 的实测是硬证据：本地库去括号后有 81 个同名冲突组，
     其中 50 组演唱集合不同，是**不同的歌**。所以 `bracket_core` 只用来
     生成候选，最终是否命中仍由索引里的真实标题决定。

这条路径是「锦上添花」：索引未就绪或没命中时，调用方必须回退到在线搜索。
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass

from .store import IndexStore

# 归一化时保留的字符：字母数字 + 中日韩
_KEEP_RE = re.compile(r"[^0-9a-z\u3400-\u4dbf\u4e00-\u9fff\u3040-\u30ff\uac00-\ud7af]")
_FEAT_RE = re.compile(r"\b(?:feat|ft|featuring)\.?\s*[^)\]}]*", re.IGNORECASE)
# 名称尾部的括号组（半角/全角圆括号、方括号、书名号）
_TRAILING_BRACKET_RE = re.compile(r"\s*[\(（\[【]\s*([^\)）\]】]{1,40})\s*[\)）\]】]\s*$")


def nfkc(text: str) -> str:
    return unicodedata.normalize("NFKC", text or "")


def normalize_key(text: str) -> str:
    """匹配用的归一化键。**不可**用作唯一键——同名不同实体在中文维基里很常见。"""
    value = nfkc(text or "").strip()
    if not value:
        return ""
    value = _FEAT_RE.sub("", value)
    return _KEEP_RE.sub("", value.lower())


def bracket_core(text: str) -> str:
    """去掉尾部括号后缀后的核名（只剥一层）。"""
    value = nfkc(text or "").strip()
    match = _TRAILING_BRACKET_RE.search(value)
    if not match:
        return value
    return value[: match.start()].strip()


def alias_keys(text: str) -> list[str]:
    """一个写法可能对应的归一化键（原名 + 去括号核名），保持顺序去重。"""
    keys: list[str] = []
    for candidate in (text, bracket_core(text)):
        key = normalize_key(candidate)
        if key and key not in keys:
            keys.append(key)
    return keys


@dataclass(frozen=True)
class ResolvedTitle:
    """命中结果。`via` 说明靠什么命中的，便于日志排查与测试断言。"""

    title: str
    via: str  # exact / normalized / core / redirect / prefix


class IndexResolver:
    """按站点查索引。索引不可用时所有方法都返回空值，调用方据此回退。"""

    def __init__(self, store: IndexStore, site: str) -> None:
        self.store = store
        self.site = site

    def ready(self) -> bool:
        """词条索引是否可用（要求页面枚举已跑完）。"""
        return self.store.is_ready(self.site)

    def categories_ready(self) -> bool:
        """分类索引是否可用。

        与 `ready()` 分开判断：分类表是独立一轮同步的，只因为某一轮页面枚举
        没跑完就把分类纠错也关掉，等于让一个故障连带另一个功能。
        """
        return self.store.counts(self.site)["categories"] > 0

    # ------------------------------------------------------------ 词条

    def resolve(self, query: str) -> ResolvedTitle | None:
        raw = str(query or "").strip()
        if not raw or not self.ready():
            return None

        for index, key in enumerate(alias_keys(raw)):
            titles = self.store.find_by_norm(self.site, key)
            if not titles:
                continue
            title = _prefer(titles, raw)
            via = "exact" if index == 0 and title == raw else ("normalized" if index == 0 else "core")
            return self._follow_redirect(title, via)

        # 前缀只在前一项都没命中时才用，且要求唯一命中：
        # 多个前缀命中说明用户输入太短，交给在线搜索列候选更诚实。
        prefix_hits = [
            title
            for title in self.store.find_prefix(self.site, normalize_key(raw))
            if title
        ]
        if len(prefix_hits) == 1:
            return self._follow_redirect(prefix_hits[0], "prefix")
        return None

    def _follow_redirect(self, title: str, via: str) -> ResolvedTitle:
        """跳一次重定向。不做多级追踪——连环重定向是编辑缺陷，
        多跳一次就多一次猜错的机会，不如把标题原样交给在线接口（它自己会跟随）。"""
        target = self.store.redirect_target(self.site, title)
        if target and target != title:
            return ResolvedTitle(title=target, via="redirect")
        return ResolvedTitle(title=title, via=via)

    # ------------------------------------------------------------ 分类

    def resolve_category(self, name: str) -> str:
        """把分类名对齐到索引里存在的写法。找不到返回空串，调用方用原值。"""
        raw = str(name or "").strip()
        if not raw or not self.categories_ready():
            return ""
        exact = self.store.find_category(self.site, normalize_key(raw))
        if exact:
            return exact
        return ""


def _prefer(titles: list[str], raw: str) -> str:
    """多个标题归一到同一个键时，优先原样相等的那一个。

    MediaWiki 的标题首字母大小写不敏感（`$wgCapitalLinks`），
    查 `ilem` 会命中 `Ilem`；原样相等优先能避免把用户写的写法改掉。
    """
    for title in titles:
        if title == raw:
            return title
    for title in titles:
        if title[:1].lower() == raw[:1].lower():
            return title
    return titles[0]
