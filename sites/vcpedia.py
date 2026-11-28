"""VCPedia 站点描述。

反爬行为（2026-11-28 实测，改动前务必先读）：

  | User-Agent                                  | api.php 响应            |
  |---------------------------------------------|-------------------------|
  | Chrome 122 完整浏览器 UA                    | 200                     |
  | curl/* / 空 UA / Go-http-client / Scrapy     | 200                     |
  | MaiBot-VC-Knowledge/0.2.0（本插件）          | 200                     |
  | python-requests/2.31                        | 567 + HTML 拦截页       |

即：**黑名单式拦截**，不是「必须伪装浏览器」。2026-11-27 的旧结论
（浏览器 UA 必 403、非浏览器才放行）已被站点改规则推翻，别按旧结论排障。

本插件仍声明自己是 bot（`user_agent`）而不是伪装浏览器：伪装没有任何收益
（现在谁都能通），却会在站点改规则时把「被拦」伪装成正常流量，排障更难。
站点策略随时可能变——变了要改的是这里，不是调用方。
"""

from .base import SiteSpec

VCPEDIA = SiteSpec(
    name="vcpedia",
    label="VCPedia",
    api_base="https://vcpedia.cn",
    api_path="/api.php",
    article_path="/wiki/",
    user_agent="MaiBot-VC-Knowledge/0.2.0 (+https://vcpedia.cn; MaiBot plugin)",
    # 站点首页明示：站内所有内容遵守 CC BY-NC-SA 3.0 CN。NC = 禁止商用，
    # 因此本插件只缓存标题/重定向/分类等事实性元数据，不缓存正文。
    license="CC BY-NC-SA 3.0 CN",
    supports_extracts=True,     # 实测扩展列表含 TextExtracts
    supports_cirrussearch=True,  # 实测含 CirrusSearch，incategory 能拿 totalhits
    supports_works=True,         # Template:<创作者> + 作品分类是本站的编辑习惯
)
