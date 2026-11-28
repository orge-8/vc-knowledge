"""站点注册表。

新增一个站点的完整动作（当前只有 VCPedia 走完过一遍）：
  1. 在 `sites/<name>.py` 里写 SiteSpec，能力位按实测填，不要照抄；
  2. 在这里加进 `SITES`；
  3. `index/sync.py` 只能沿用 MediaWiki 的 allpages/allcategories 接口，
     站点若有额外拦截（Cookie、风控、UA 白名单），在该站点的 Spec 或
     传输层分支里处理，不要塞进 services。

`RESERVED_SITES` 是**尚未实现**的站点：写进配置会得到明确报错，
而不是静默退化成「没查到」。
"""

from typing import Iterable

from .base import SiteSpec, UnknownSite
from .vcpedia import VCPEDIA

SITES: dict[str, SiteSpec] = {
    VCPEDIA.name: VCPEDIA,
}

DEFAULT_SITE = VCPEDIA.name

#: 计划中但未实现。值写挡住它的原因，报错时直接回给用户。
RESERVED_SITES: dict[str, str] = {
    "moegirl": (
        "萌娘百科：2026-11-28 本机 curl 访问 mzh.moegirl.org.cn 报 TLS 握手失败"
        "（schannel error 35），可达性未定性，因此未实现适配器"
    ),
    "cvsa": (
        "CVSA/中V档案馆：是结构化 REST 接口而非 MediaWiki，"
        "需要独立适配器与字段映射，不是加个 SiteSpec 就能用"
    ),
}


def get_site(name: str, api_base_override: str = "") -> SiteSpec:
    """按名字取站点；未注册抛 UnknownSite，并说明是「未实现」还是「不存在」。"""
    key = str(name or "").strip().lower()
    if not key:
        key = DEFAULT_SITE
    spec = SITES.get(key)
    if spec is None:
        if key in RESERVED_SITES:
            raise UnknownSite("站点「%s」尚未实现：%s" % (key, RESERVED_SITES[key]))
        raise UnknownSite(
            "未知站点「%s」，当前可用：%s" % (key, "、".join(sorted(SITES)))
        )
    return spec.with_api_base(api_base_override)


def resolve_chain(default: str, fallbacks: Iterable[str], api_base_override: str = "") -> list[SiteSpec]:
    """主备站点链：默认站在前，备用站按配置顺序在后，去重。

    未实现的备用站**不静默跳过**：写错了配置应该立刻知道，否则用户会以为
    回落生效了，实际上一直在单站裸奔。
    """
    chain: list[SiteSpec] = []
    seen: set[str] = set()
    for name in [default, *list(fallbacks or [])]:
        spec = get_site(name, api_base_override)
        if spec.name in seen:
            continue
        seen.add(spec.name)
        chain.append(spec)
    return chain


def split_sites(raw: str) -> list[str]:
    """把配置里的逗号分隔站点名切成列表（兼容中英文逗号与空格）。"""
    text = str(raw or "").replace("，", ",")
    return [item.strip() for item in text.split(",") if item.strip()]
