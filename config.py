"""插件配置模型。

分节是为了 WebUI 里能分组展示；每节都继承 PluginConfigBase 并用 Field 描述，
Runner 据此生成默认 config.toml 与表单 schema。

三点刻意不做：
  - **不声明 `enabled`**：`[plugin].enabled` 是宿主保留键，由 Host 解释
    （启动激活、WebUI 启停开关）。Host 的 `_restore_host_reserved_plugin_keys`
    会把它带回归一化配置，插件模型无需声明。
  - **不提供 Cookie / 认证项**：VCPedia 的 api.php 在当前反爬策略下
    不需要认证（非浏览器 UA 直接放行）。给个「Cookie」空字段只会让人
    以为要填、以为填了能解决 403，误导排障。
  - **不把站点列表暴露成工具参数**：`[site]` 是运维配置。模型对各站点的
    收录范围与反爬差异没有认知，让它选站点只会选错（见 README「为什么不做 site 参数」）。

`config_version` 与 `_manifest.json` 的 version 必须同步，改版本时两处一起改。
"""

from maibot_sdk import Field, PluginConfigBase

# 与 _manifest.json 的 version 保持同步；改版本时两处一起改
SUPPORTED_CONFIG_VERSION = "0.2.1"


class PluginSection(PluginConfigBase):
    """插件基础信息。"""

    __ui_label__ = "插件"
    __ui_icon__ = "package"
    __ui_order__ = 0

    config_version: str = Field(
        default=SUPPORTED_CONFIG_VERSION,
        description="配置版本，请勿手动修改。",
        json_schema_extra={
            "disabled": True,
            "hidden": True,
            "label": "配置版本",
            "order": 99,
        },
    )


class SiteSection(PluginConfigBase):
    """数据来源站点。"""

    __ui_label__ = "数据来源"
    __ui_icon__ = "globe"
    __ui_order__ = 1

    default: str = Field(
        default="vcpedia",
        description="默认查询的站点标识。当前可用：vcpedia",
        json_schema_extra={"label": "默认站点", "order": 0},
    )

    fallbacks: str = Field(
        default="",
        description=(
            "备用站点，逗号分隔。默认站网络故障或查不到时才依次尝试。"
            "留空表示不回落；未实现的站点名会直接报错，不会静默跳过"
        ),
        json_schema_extra={"label": "备用站点", "order": 1},
    )

    api_base_override: str = Field(
        default="",
        description="覆盖默认站点的接口地址（如镜像站）。留空用内置地址；仅调试用",
        json_schema_extra={"label": "接口地址覆盖", "order": 2},
    )


class IndexSection(PluginConfigBase):
    """本地轻索引。"""

    __ui_label__ = "本地索引"
    __ui_icon__ = "database"
    __ui_order__ = 2

    enabled: bool = Field(
        default=True,
        description=(
            "是否在后台建立标题/重定向/分类索引。"
            "关闭后所有查询走在线搜索，功能不受影响，只是别名与分类纠错失效"
        ),
        json_schema_extra={"label": "启用本地索引", "order": 0},
    )

    refresh_hours: int = Field(
        default=6,
        ge=1,
        le=168,
        description="索引刷新间隔（小时）。每轮都是增量续跑，不会清空重建",
        json_schema_extra={"label": "刷新间隔（小时）", "order": 1},
    )

    interval_seconds: float = Field(
        default=0.3,
        ge=0.0,
        le=5.0,
        description="同步时两次请求之间的最小间隔（秒），对社区站保持克制",
        json_schema_extra={"label": "同步请求间隔（秒）", "order": 2},
    )

    max_fail: int = Field(
        default=30,
        ge=1,
        le=200,
        description="连续失败多少次后中止本轮同步（退避无效时止损）",
        json_schema_extra={"label": "连续失败熔断阈值", "order": 3},
    )


class NetworkSection(PluginConfigBase):
    """网络访问配置。"""

    __ui_label__ = "网络"
    __ui_icon__ = "wifi"
    __ui_order__ = 3

    timeout_seconds: int = Field(
        default=8,
        ge=1,
        le=60,
        description="单次请求超时（秒）。站点响应受本地出口影响，实测 0.3~13 秒波动",
        json_schema_extra={"label": "请求超时（秒）", "order": 0},
    )

    max_parallel: int = Field(
        default=3,
        ge=1,
        le=5,
        description="一次工具调用内并发请求数。实测并发 3 比串行快约 2.5 倍，不建议超过 3",
        json_schema_extra={"label": "并发请求数", "order": 1},
    )


class CacheSection(PluginConfigBase):
    """本地缓存配置。"""

    __ui_label__ = "缓存"
    __ui_icon__ = "archive"
    __ui_order__ = 4

    ttl_seconds: int = Field(
        default=300,
        ge=0,
        le=86400,
        description="缓存生存时间（秒），0 表示禁用缓存",
        json_schema_extra={"label": "缓存生存时间（秒）", "order": 0},
    )


class ResultSection(PluginConfigBase):
    """结果返回配置。"""

    __ui_label__ = "结果"
    __ui_icon__ = "list"
    __ui_order__ = 5

    max_candidates: int = Field(
        default=5,
        ge=1,
        le=20,
        description="查询词条时返回的候选数量上限",
        json_schema_extra={"label": "候选词条上限", "order": 0},
    )

    list_limit: int = Field(
        default=20,
        ge=1,
        le=50,
        description="列分类时返回的词条数量上限（总数仍会说明，不会翻页）",
        json_schema_extra={"label": "列表条数上限", "order": 1},
    )

    works_limit: int = Field(
        default=40,
        ge=1,
        le=100,
        description="列作品时返回的作品数量上限",
        json_schema_extra={"label": "作品条数上限", "order": 2},
    )


class ToolSection(PluginConfigBase):
    """工具行为配置。"""

    __ui_label__ = "工具"
    __ui_icon__ = "tool"
    __ui_order__ = 6

    prefer_exact_title: bool = Field(
        default=True,
        description=(
            "是否优先精确标题匹配。开启时只有标题完全相等（或唯一候选且标题以关键词开头）"
            "才当作主词条；关闭后只要有结果就返回候选列表"
        ),
        json_schema_extra={"label": "优先精确标题匹配", "order": 0},
    )


class VcKnowledgeConfig(PluginConfigBase):
    """vc-knowledge 顶层配置。"""

    plugin: PluginSection = Field(default_factory=PluginSection)
    site: SiteSection = Field(default_factory=SiteSection)
    index: IndexSection = Field(default_factory=IndexSection)
    network: NetworkSection = Field(default_factory=NetworkSection)
    cache: CacheSection = Field(default_factory=CacheSection)
    result: ResultSection = Field(default_factory=ResultSection)
    tool: ToolSection = Field(default_factory=ToolSection)
