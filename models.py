"""VCPedia 查询插件的数据模型。

全部用 dataclass，不依赖 pydantic —— 这些对象只在插件内部流转，
不参与配置校验，也不需要序列化到 WebUI。
"""

from dataclasses import dataclass, field


@dataclass(slots=True)
class Candidate:
    """搜索结果里的一个候选词条。"""

    title: str
    url: str
    description: str = ""


@dataclass(slots=True)
class PageSummary:
    """一个词条的摘要信息，由单次 prop=extracts|info|categories|pageimages 拿到。"""

    title: str
    summary: str
    url: str
    categories: list[str] = field(default_factory=list)
    thumbnail_url: str | None = None
    page_id: int | None = None


@dataclass(slots=True)
class LookupResult:
    """查询结果。status 取 ok / ambiguous / not_found。"""

    status: str
    page: PageSummary | None = None
    candidates: list[Candidate] = field(default_factory=list)
    message: str = ""


@dataclass(slots=True)
class WorkItem:
    """创作者作品清单里的一项。kept=False 表示被噪声过滤规则剔除。"""

    title: str
    url: str
    kept: bool = True
    reason: str = ""


@dataclass(slots=True)
class WorksResult:
    """按创作者/歌手列作品的结果。

    status 取 ok / ambiguous / not_found。
    ambiguous 表示模板名匹配到多个候选，交由调用方选择，不替用户猜。
    """

    status: str
    template: str = ""
    items: list[WorkItem] = field(default_factory=list)
    candidates: list[Candidate] = field(default_factory=list)
    total: int = 0
    dropped: int = 0
    message: str = ""


@dataclass(slots=True)
class ListResult:
    """按分类列词条的结果。total 来自 CirrusSearch 的 totalhits。"""

    status: str
    category: str = ""
    titles: list[str] = field(default_factory=list)
    total: int = 0
    subcategories: list[str] = field(default_factory=list)
    category_url: str = ""
    message: str = ""