"""站点注册表与主备回落的测试。

重点不是「能取到 vcpedia」，而是三件容易写错的事：
  1. 未实现的站点名要**报错**，不能静默跳过（否则用户以为回落生效了）；
  2. 站点链要有序去重（同一个站配两次不该查两遍）；
  3. 能力位要如实描述站点（写错会让工具承诺它给不出的东西）。
"""

import pytest

from vc_knowledge.sites import (
    DEFAULT_SITE,
    RESERVED_SITES,
    SITES,
    get_site,
    resolve_chain,
    split_sites,
)
from vc_knowledge.sites.base import UnknownSite


class TestRegistry:
    def test_default_site_is_registered(self):
        assert DEFAULT_SITE in SITES
        assert get_site("").name == DEFAULT_SITE

    def test_unknown_site_lists_available(self):
        with pytest.raises(UnknownSite) as excinfo:
            get_site("wikipedia")
        assert "wikipedia" in str(excinfo.value)
        assert DEFAULT_SITE in str(excinfo.value)

    def test_reserved_site_says_not_implemented(self):
        """萌百/CVSA 是计划中的站点：报错要说「尚未实现 + 原因」，
        而不是「未知站点」——两者的处置完全不同。"""
        assert "moegirl" in RESERVED_SITES
        with pytest.raises(UnknownSite) as excinfo:
            get_site("moegirl")
        assert "尚未实现" in str(excinfo.value)

    def test_name_is_case_insensitive(self):
        assert get_site("VCPedia").name == "vcpedia"


class TestApiBaseOverride:
    def test_override_applies(self):
        spec = get_site("vcpedia", "https://mirror.example.com")
        assert spec.api_base == "https://mirror.example.com"
        assert spec.host == "mirror.example.com"

    def test_trailing_slash_is_stripped(self):
        assert get_site("vcpedia", "https://m.example.com/").api_base == "https://m.example.com"

    def test_empty_override_keeps_default(self):
        assert get_site("vcpedia", "  ").api_base == SITES["vcpedia"].api_base


class TestCapabilityBits:
    def test_vcpedia_declares_what_was_measured(self):
        """2026-11-28 实测 siteinfo&siprop=extensions：TextExtracts 与
        CirrusSearch 都在，作品模板也确实是本站的编辑习惯。"""
        spec = get_site("vcpedia")
        assert spec.supports_extracts is True
        assert spec.supports_cirrussearch is True
        assert spec.supports_works is True

    def test_license_is_declared(self):
        assert "BY-NC-SA" in get_site("vcpedia").license


class TestChain:
    def test_single_site_chain(self):
        chain = resolve_chain("vcpedia", [])
        assert [spec.name for spec in chain] == ["vcpedia"]

    def test_order_follows_config(self):
        chain = resolve_chain("vcpedia", ["vcpedia"])
        assert [spec.name for spec in chain] == ["vcpedia"]

    def test_duplicates_are_dropped(self):
        """同一个站配两次不该查两遍：第二遍必然打同一个接口，纯浪费。"""
        chain = resolve_chain("vcpedia", ["vcpedia", "vcpedia"])
        assert len(chain) == 1

    def test_reserved_fallback_raises_not_skips(self):
        with pytest.raises(UnknownSite):
            resolve_chain("vcpedia", ["moegirl"])

    def test_override_applies_to_chain(self):
        chain = resolve_chain("vcpedia", [], "https://m.example.com")
        assert chain[0].api_base == "https://m.example.com"


class TestSplitSites:
    def test_empty(self):
        assert split_sites("") == []

    def test_comma_variants(self):
        assert split_sites("a, b，c") == ["a", "b", "c"]

    def test_ignores_blank_items(self):
        assert split_sites(" , ,") == []
