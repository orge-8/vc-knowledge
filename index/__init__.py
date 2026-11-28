"""本地轻索引：标题、重定向、分类。

只存元数据，不存正文。这不是为了省事：
VCPedia 全站内容遵守 CC BY-NC-SA 3.0 CN（站点首页明示），NC 阻止商用，
把正文抓进本地库会引入转载与署名义务；标题与分类属于事实性元数据，
风险最低——CVSA 对事实数据直接声明 CC0，是同一套判断逻辑。

三张表的游标分开存，借的是 mohobot `sync_state` 的教训：
多个枚举共用一个 key 时，并行任务会互相覆盖，重启后已完成的又重抓一遍。
"""

from .resolver import IndexResolver, ResolvedTitle, normalize_key
from .store import IndexStore
from .sync import SyncStats, sync_site

__all__ = [
    "IndexResolver",
    "IndexStore",
    "ResolvedTitle",
    "SyncStats",
    "normalize_key",
    "sync_site",
]
