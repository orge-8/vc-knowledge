"""站点描述：只有数据与能力位，不含任何抓取逻辑。

借鉴 mohobot 的 `SourceAdapter` 契约（适配器自带许可声明，站点独有的怪癖
只出现在该站点自己的模块里），但刻意收窄了范围：

  - **不引入** `list_titles()` / `fetch()` 那套全量抓取契约。全量抓取目前只有
    本地索引一处用得上（`index/sync.py`），在线查询是另一套编排
    （`services/*`）。为一个用途写两层抽象，两边都会别扭。
  - 能力位用布尔而不是「试一次看报错」：VCPedia 有 TextExtracts 与 CirrusSearch，
    B站维基没有前者，PRTS 没有后者（2026-11-28 实测 `siteinfo&siprop=extensions`）。
    能力位写在这里，调用方据此决定「能不能承诺摘要 / 能不能报总数」，
    而不是等字段缺失后猜。
"""

from dataclasses import dataclass, replace
from urllib.parse import urlsplit


@dataclass(frozen=True)
class SiteSpec:
    """一个 MediaWiki 站点的静态描述。

    `api_path` 是**含子路径的完整路径**：B站维基的接口在
    `https://wiki.biligame.com/zzz/api.php`，所以 api_path 会是 `/zzz/api.php`，
    不能用「host + 固定 /api.php」拼。
    """

    name: str
    label: str
    api_base: str
    api_path: str = "/api.php"
    article_path: str = "/wiki/"
    user_agent: str = ""
    license: str = ""
    # ---- 能力位：缺哪个就不在工具描述里承诺哪个 ----
    supports_extracts: bool = True
    supports_cirrussearch: bool = True
    supports_works: bool = False

    @property
    def host(self) -> str:
        return urlsplit(self.api_base).netloc

    def with_api_base(self, api_base: str) -> "SiteSpec":
        """配置项覆盖站点地址；空串表示不覆盖。"""
        cleaned = str(api_base or "").strip().rstrip("/")
        if not cleaned:
            return self
        return replace(self, api_base=cleaned)


class UnknownSite(ValueError):
    """配置里写了未注册的站点名。"""
