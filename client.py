"""MediaWiki API 客户端：请求参数拼装 + 响应解析。

站点相关的常量（地址、UA、许可、能力位）全部在 `sites/` 里，本模块不持有
任何一个站点的地址——`page_url()` / `category_url()` 需要站点地址时由调用方
传 `SiteSpec` 进来，省略则用默认站点，便于旧测试与单站点路径少改。

设计要点全部来自实测，不是照抄参考插件：

1. **反爬是黑名单式，不是「必须伪装浏览器」**。2026-11-28 复测 VCPedia 的
   `api.php`：完整浏览器 UA、`curl/*`、空 UA、`Go-http-client`、`Scrapy` 与本插件
   的 UA 全是 200；只有 `python-requests/*` 收到 567 + HTML 拦截页。
   （2026-11-27 的旧结论是「浏览器 UA 必 403、非浏览器才放行」，现已不成立。）
   站点策略随时会改，所以 403/567 必须明确报错，不能悄悄退化成「没找到词条」。
   UA 写在 `sites/vcpedia.py`。

2. **不做 PoW 解题**。站点目前对 `api.php` 不发挑战；若将来恢复，
   本插件会以 403/567 明确报错（可切备用站点），不会静默降级成空结果。
   需要解题实现时，可参考 cv_lyric_context 的 `vcpedia_client.py`：它从 403 页
   解析 `anubis_challenge`、对 nonce 做 sha256、调 pass-challenge 并复用 JWT cookie。
   那是另一个插件的实现，与本插件无代码依赖。

3. **只用标准库**。devkit venv 与系统 Python 都没有 aiohttp，
   引入第三方依赖会让插件加载受制于宿主的装包行为。

本模块的函数都是纯的（输入 JSON，输出 dataclass），便于离线测试。
真正的网络收发在 services/http.py。
"""

import html
import re

from .models import Candidate, PageSummary
from .sites.base import SiteSpec
from .sites.vcpedia import VCPEDIA


class ApiError(Exception):
    """api.php 返回了 error 结构，或响应格式不符合预期。"""


def titles_match(left: str, right: str) -> bool:
    """按 MediaWiki 的标题语义判断两个标题是否指同一个页面。

    规则来自 `$wgCapitalLinks`（主命名空间默认开启）：
    **只有首字母**大小写不敏感，其余字符仍然敏感。

    这个区别是实测出来的：传 `ilem` 查询，站点返回的标题是 `Ilem`。
    用 `==` 严格比较会让精确命中退化成候选列表；用 `lower()` 全文比较
    又会把 `ABC` 和 `abc` 这样两个确实不同的标题判成同一个。
    """
    a = str(left or "")
    b = str(right or "")
    if not a or not b:
        return False
    return a[:1].lower() == b[:1].lower() and a[1:] == b[1:]


def page_url(title: str, spec: SiteSpec | None = None) -> str:
    """词条页面地址。

    站点 articlepath 是 `/$1`（实测 siteinfo），但 MediaWiki 同时兼容
    `/index.php?title=` 与 `/wiki/` 前缀。这里用 `page_info` 里返回的
    canonicalurl / fullurl 优先，仅在缺失时才拼。
    """
    from urllib.parse import quote

    site = spec or VCPEDIA
    return site.api_base + site.article_path + quote(title.replace(" ", "_"), safe="")


def category_url(category: str, spec: SiteSpec | None = None) -> str:
    """分类页地址。"""
    from urllib.parse import quote

    site = spec or VCPEDIA
    return site.api_base + "/" + quote("Category:" + category.replace(" ", "_"), safe="")


def template_url(name: str, spec: SiteSpec | None = None) -> str:
    """模板页地址（`works` 用来给出「清单出处」）。

    冒号按原样保留（`safe=":"`）：MediaWiki 的规范地址里命名空间分隔符不编码，
    编码成 `%3A` 虽然也能跳转，但塞进聊天窗口后用户读起来是乱码一样的字符串。
    """
    from urllib.parse import quote

    site = spec or VCPEDIA
    return site.api_base + "/" + quote("Template:" + name.replace(" ", "_"), safe=":")


def strip_prefix(title: str) -> str:
    """去掉 MediaWiki 的命名空间前缀，如 `Category:XXX` -> `XXX`。"""
    _, sep, rest = str(title or "").partition(":")
    return rest if sep else str(title or "")


def clean_snippet(raw: object) -> str:
    """把搜索片段里的 <span class="searchmatch"> 之类标签去掉并反转义。"""
    text = str(raw or "")
    text = re.sub(r"<[^>]+>", "", text)
    return html.unescape(text).strip()


# 判定「这是歌曲词条」的信号：分类名以「歌曲」「曲」结尾，或以「的音乐作品」结尾。
# 刻意**不复用** works_service 的 `_WORK_CATEGORY_MARKERS`：
#   - 那套标记含「曲艺」，会把「曲艺家」这类**人物**页判成歌曲；
#   - 它按「包含」匹配，`歌曲列表` / `根据歌曲改编的作品` 也会误命中；
#   - 它漏掉成就分类（「VOCALOID中文殿堂曲」「中文传说曲」不含「歌曲」二字）。
# 这里只决定「要不要在结果里加一行能力边界提示」，判错只是提示多余或缺失，
# 不影响任何数据结论，所以取「后缀」这种偏差更小的写法。
_SONG_SUFFIXES = ("歌曲", "曲", "的音乐作品")


def looks_like_song(categories: list[str]) -> bool:
    """分类里是否有「这是首歌」的强信号。空分类返回 False。"""
    for item in categories or []:
        name = str(item).strip()
        if not name:
            continue
        if any(name.endswith(suffix) for suffix in _SONG_SUFFIXES):
            return True
    return False


def build_search_params(query: str, limit: int) -> dict[str, str]:
    """一次请求同时拿搜索结果与每个结果的摘要/分类/缩略图。

    实测 prop=extracts|info|categories|pageimages 可以在同一个响应里
    返回全部字段，省掉「先搜再逐个查详情」的请求。
    """
    return {
        "action": "query",
        "generator": "search",
        "gsrsearch": query,
        "gsrlimit": str(limit),
        "gsrnamespace": "0",
        "prop": "extracts|info|categories|pageimages",
        "inprop": "url",
        "exintro": "1",
        "explaintext": "1",
        "exchars": "1200",
        "pithumbsize": "400",
        "cllimit": "20",
        "format": "json",
    }


def build_page_params(title: str) -> dict[str, str]:
    """按标题取单个词条的完整字段。"""
    return {
        "action": "query",
        "titles": title,
        "prop": "extracts|info|categories|pageimages",
        "inprop": "url",
        "redirects": "1",
        "exintro": "1",
        "explaintext": "1",
        "exchars": "1200",
        "pithumbsize": "400",
        "cllimit": "20",
        "format": "json",
    }


def build_category_search_params(category: str, limit: int) -> dict[str, str]:
    """用 CirrusSearch 的 incategory 检索分类成员。

    选它而不是 list=categorymembers，因为 incategory 会额外给出
    `searchinfo.totalhits`（实测殿堂曲分类 1970 条），
    而 categorymembers 只给当前页，拿不到总数就无法告诉用户「共 N 个」。
    """
    return {
        "action": "query",
        "list": "search",
        "srsearch": 'incategory:"%s"' % category,
        "srlimit": str(limit),
        "srnamespace": "0",
        "srprop": "snippet",
        "format": "json",
    }


def build_subcategory_params(category: str, limit: int = 50) -> dict[str, str]:
    """列一个分类下的子分类（父分类只含子分类时用）。"""
    return {
        "action": "query",
        "list": "categorymembers",
        "cmtitle": "Category:" + category,
        "cmtype": "subcat",
        "cmlimit": str(limit),
        "format": "json",
    }


def build_template_search_params(name: str, limit: int = 10) -> dict[str, str]:
    """在模板命名空间（ns=10）里搜创作者/歌手模板名。

    实测 `周存` 能搜到 `Template:JUSF周存`、`著小白` 能搜到 `Template:著小生`，
    但也会混入别名（`ilem` 同时命中 `Template:教主`），所以调用方必须处理
    多候选，不能直接取第一条。
    """
    return {
        "action": "query",
        "list": "search",
        "srsearch": name,
        "srlimit": str(limit),
        "srnamespace": "10",
        "format": "json",
    }


def build_generator_links_params(note: str) -> dict[str, str]:
    """一次请求同时取「模板里链到的页面」+「每页的分类」+「页面是否存在」。

    这是 works 工具的核心优化，实测依此把两轮请求合并成一轮：
      - generator=links 把模板引用的页面当结果集
      - prop=categories 顺带返回分类（用于判定是不是作品）
      - 页面不存在时响应里带 `missing`（红链，模板写了但页面没建）

    实测 Template:ilem 返回 87 页 / 792ms，含 3 条红链。

    ⚠ `cllimit` 用 `max` 而非固定数字：实测 `Template:洛天依/2013` 187 页
    共有 1000+ 条分类，`cllimit=500` 会在中途截断，导致 102 页**一条分类都拿不到**。
    那些页面会被 `is_work_page` 当成「无法确认是作品」剔除 ——
    实测保留数从 177 首掉到 80 首，漏掉 97 首（54%）。
    即便如此 `cllimit=max` 仍可能分页，调用方必须处理 `continue.clcontinue`。
    """
    return {
        "action": "query",
        "generator": "links",
        "titles": "Template:" + note,
        "gplnamespace": "0",
        "gpllimit": "500",
        "prop": "categories|info",
        "inprop": "url",
        "cllimit": "max",
        "format": "json",
    }


# ----------------------------------------------------------------- 解析


def _iter_pages(payload: dict) -> list[dict]:
    """取 pages 并按结果顺序排好，保证「搜 X，第一条是 X」。

    MediaWiki 的 pages 是 dict，JSON 解析后顺序不保证 —— 实测
    `gsrsearch=普通DISCO` 的响应里 dict 顺序是 index 5,1,2,3,4，
    直接取值会让第 5 名（`单身Disco`）变成首条结果。

    排序依据两种，按可靠性依次尝试：
      1. `query.pageids`：显式顺序，最可靠
      2. 每页自身的 `index`：generator（search/links）会带，
         实测 `generator=search` **没有** pageids，只能靠它
    两者都缺时才退回 dict 顺序（不再排序，避免臆造顺序）。
    """
    query = payload.get("query") or {}
    pages = query.get("pages") or {}
    if not isinstance(pages, dict):
        return []

    page_ids = query.get("pageids") or []
    if isinstance(page_ids, list) and page_ids:
        ordered = []
        for page_id in page_ids:
            page = pages.get(str(page_id))
            if isinstance(page, dict):
                ordered.append(page)
        if ordered:
            return ordered

    values = [page for page in pages.values() if isinstance(page, dict)]
    if values and all("index" in page for page in values):
        # generator 结果自带书写顺序，比 dict 的偶然顺序有意义
        values.sort(key=lambda page: page.get("index", 10**9))
    return values


def _parse_categories(page: dict) -> list[str]:
    raw = page.get("categories")
    if not isinstance(raw, list):
        return []
    return [strip_prefix(item.get("title", "")) for item in raw if isinstance(item, dict)]


def _parse_thumbnail(page: dict) -> str | None:
    thumb = page.get("thumbnail")
    if isinstance(thumb, dict):
        source = thumb.get("source")
        if source:
            return str(source)
    return None


def parse_page_payload(payload: dict, spec: SiteSpec | None = None) -> PageSummary | None:
    """解析单具体词条查询。页面不存在返回 None，格式异常抛 ApiError。"""
    if not isinstance(payload, dict):
        raise ApiError("query 响应不是对象")
    pages = _iter_pages(payload)
    if not pages:
        return None
    page = pages[0]
    # MediaWiki 对不存在页面返回 {"-1": {"missing": ""}}；
    # 不拦的话会把空摘要当成「查到了但没内容」
    if "missing" in page or "invalid" in page:
        return None
    title = str(page.get("title", "")).strip()
    if not title:
        raise ApiError("页面数据缺少 title")
    return PageSummary(
        title=title,
        summary=str(page.get("extract", "") or "").strip(),
        url=str(page.get("fullurl", "") or page_url(title, spec)),
        categories=_parse_categories(page),
        thumbnail_url=_parse_thumbnail(page),
        page_id=page.get("pageid"),
    )


def parse_search_payload(payload: dict, spec: SiteSpec | None = None) -> list[PageSummary]:
    """解析 generator=search 的结果，保留搜索顺序，跳过缺失页面。"""
    if not isinstance(payload, dict):
        raise ApiError("search 响应不是对象")
    results: list[PageSummary] = []
    for page in _iter_pages(payload):
        if "missing" in page or "invalid" in page:
            continue
        title = str(page.get("title", "")).strip()
        if not title:
            continue
        results.append(
            PageSummary(
                title=title,
                summary=str(page.get("extract", "") or "").strip(),
                url=str(page.get("fullurl", "") or page_url(title, spec)),
                categories=_parse_categories(page),
                thumbnail_url=_parse_thumbnail(page),
                page_id=page.get("pageid"),
            )
        )
    return results


def to_candidates(pages: list[PageSummary]) -> list[Candidate]:
    """把 PageSummary 转成带摘要的候选。"""
    return [
        Candidate(title=page.title, url=page.url, description=page.summary)
        for page in pages
    ]


def parse_category_search_payload(payload: dict) -> tuple[list[str], int]:
    """解析 incategory 检索，返回 (标题列表, 总数)。"""
    if not isinstance(payload, dict):
        raise ApiError("分类检索响应不是对象")
    query = payload.get("query") or {}
    raw = query.get("search")
    if not isinstance(raw, list):
        return [], 0
    titles = [
        str(item.get("title", "")).strip()
        for item in raw
        if isinstance(item, dict) and str(item.get("title", "")).strip()
    ]
    searchinfo = query.get("searchinfo") or {}
    try:
        total = int(searchinfo.get("totalhits") or len(titles))
    except (TypeError, ValueError):
        total = len(titles)
    return titles, total


def parse_subcategory_payload(payload: dict) -> list[str]:
    """解析子分类列表，返回去掉 `Category:` 前缀的名字。"""
    if not isinstance(payload, dict):
        raise ApiError("分类成员响应不是对象")
    query = payload.get("query") or {}
    raw = query.get("categorymembers")
    if not isinstance(raw, list):
        return []
    return [
        strip_prefix(str(item.get("title", "")).strip())
        for item in raw
        if isinstance(item, dict) and str(item.get("title", "")).strip()
    ]


def parse_template_search_payload(payload: dict) -> list[str]:
    """解析 ns=10 搜索，返回去掉 `Template:` 前缀的模板名。"""
    if not isinstance(payload, dict):
        raise ApiError("模板检索响应不是对象")
    query = payload.get("query") or {}
    raw = query.get("search")
    if not isinstance(raw, list):
        return []
    names = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        title = str(item.get("title", "")).strip()
        if title.startswith("Template:"):
            names.append(title[len("Template:"):])
    return names


def parse_generator_links_payload(
    payload: dict, spec: SiteSpec | None = None
) -> tuple[dict[str, dict], dict[str, str]]:
    """解析 generator=links 的一页响应，返回 ({标题: 页面}, 续页参数)。

    调用方负责把多页响应**逐页喂进来合并**：`cllimit=max` 仍可能分页，
    实测 `Template:洛天依/2013` 要 3 页才把 187 页的分类取全。

    返回的页面字典里 `categories` 已被归一化成去掉 `Category:` 前缀的字符串列表，
    与 `_parse_categories` 保持一致，方便调用方直接判作品。

    模板不存在时 `query.pages` 缺失且无 `continue`：返回 ({}, {})，
    由调用方区分「模板不存在」与「存在但无链接」。
    """
    if not isinstance(payload, dict):
        raise ApiError("generator=links 响应不是对象")

    query = payload.get("query") or {}
    raw_pages = query.get("pages") or {}
    pages: dict[str, dict] = {}
    if isinstance(raw_pages, dict):
        for page in raw_pages.values():
            if not isinstance(page, dict):
                continue
            title = str(page.get("title", "")).strip()
            if not title:
                continue
            pages[title] = {
                "title": title,
                "missing": "missing" in page or "invalid" in page,
                "url": str(page.get("fullurl", "") or page_url(title, spec)),
                "categories": _parse_categories(page),
            }

    # 续页参数只保留字符串值，直接回填进下一次请求的 params
    cont = payload.get("continue")
    continuation: dict[str, str] = {}
    if isinstance(cont, dict):
        continuation = {
            str(key): str(value) for key, value in cont.items() if isinstance(value, str)
        }
    return pages, continuation

# ------------------------------------------------- 本地索引用的枚举接口
#
# 这三个接口只服务 index/sync.py：拉标题、拉重定向指向、拉分类名。
# 不用 generator=search 的原因：全量枚举要的是「一定范围的确定性结果」，
# 搜索接口的截断与排序规则都不适合。


def parse_continuation(payload: object) -> dict[str, str]:
    """取 MediaWiki 的续页参数。

    MediaWiki 要求把 `continue` 里的**所有**键原样带回下一次请求
    （新版还要求带 `continue=-||`），少带一个就会从头开始或直接报错。
    所以这里整块返回，不做键名筛选。
    """
    if not isinstance(payload, dict):
        return {}
    raw = payload.get("continue")
    if not isinstance(raw, dict):
        return {}
    return {str(key): str(value) for key, value in raw.items() if isinstance(value, (str, int))}


def build_allpages_params(
    cursor: dict[str, str] | None = None,
    limit: int = 500,
    ns: int = 0,
    redirects: bool | None = None,
) -> dict[str, str]:
    """枚举主命名空间页面标题。

    `redirects=True` 只取重定向（别名来源），`False` 只取非重定向，
    `None` 不限。分开取是为了让「条目」与「别名」落到不同的表里，
    否则重定向会混进词条候选，让 LLM 拿到一个点进去才跳转的标题。
    """
    params = {
        "action": "query",
        "list": "allpages",
        "apnamespace": str(ns),
        "aplimit": str(limit),
        "format": "json",
    }
    if redirects is True:
        params["apfilterredir"] = "redirects"
    elif redirects is False:
        params["apfilterredir"] = "nonredirects"
    if cursor:
        params.update(cursor)
    return params


def build_redirect_targets_params(
    cursor: dict[str, str] | None = None, limit: int = 500
) -> dict[str, str]:
    """取「重定向标题 → 目标标题」。

    单用 `list=allpages&apfilterredir=redirects` 只给标题，拿不到指向，
    别名就没法映射到目标词条（「教主」→「ilem」这条链路靠的就是指向）。
    改用 generator + prop=redirects 一次请求同时拿到两边。
    """
    params = {
        "action": "query",
        "generator": "allpages",
        "gapfilterredir": "redirects",
        "gapnamespace": "0",
        "gaplimit": str(limit),
        "prop": "redirects",
        "rdprop": "title",
        "rdlimit": "max",
        "format": "json",
    }
    if cursor:
        params.update(cursor)
    return params


def build_allcategories_params(
    cursor: dict[str, str] | None = None, limit: int = 500
) -> dict[str, str]:
    """枚举分类名，供 `vc_list` 做分类名纠错。"""
    params = {
        "action": "query",
        "list": "allcategories",
        "aclimit": str(limit),
        "format": "json",
    }
    if cursor:
        params.update(cursor)
    return params


def parse_allpages_payload(payload: object) -> tuple[list[str], dict[str, str]]:
    """返回 (标题列表, 续页参数)。"""
    if not isinstance(payload, dict):
        raise ApiError("allpages 响应不是对象")
    query = payload.get("query") or {}
    raw = query.get("allpages")
    if not isinstance(raw, list):
        return [], parse_continuation(payload)
    titles = [
        str(item.get("title", "")).strip()
        for item in raw
        if isinstance(item, dict) and str(item.get("title", "")).strip()
    ]
    return titles, parse_continuation(payload)


def parse_redirect_targets_payload(
    payload: object,
) -> tuple[dict[str, str], dict[str, str]]:
    """返回 ({重定向标题: 目标标题}, 续页参数)。

    一个重定向理论上只指向一个目标；`rdlimit=max` 是为了防止站点配置成
    多重指向时被截断。多个目标时取第一个——多目标重定向本身是编辑缺陷。
    """
    if not isinstance(payload, dict):
        raise ApiError("redirects 响应不是对象")
    query = payload.get("query") or {}
    pages = query.get("pages") or {}
    mapping: dict[str, str] = {}
    if isinstance(pages, dict):
        for page in pages.values():
            if not isinstance(page, dict):
                continue
            source = str(page.get("title", "")).strip()
            targets = page.get("redirects")
            if not source or not isinstance(targets, list):
                continue
            for item in targets:
                if isinstance(item, dict) and str(item.get("title", "")).strip():
                    mapping[source] = str(item["title"]).strip()
                    break
    return mapping, parse_continuation(payload)


def parse_allcategories_payload(payload: object) -> tuple[list[str], dict[str, str]]:
    """返回 (分类名列表, 续页参数)。"""
    if not isinstance(payload, dict):
        raise ApiError("allcategories 响应不是对象")
    query = payload.get("query") or {}
    raw = query.get("allcategories")
    if not isinstance(raw, list):
        return [], parse_continuation(payload)
    names: list[str] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        # 1.43 用 category 字段；老版本可能是 "*"
        name = str(item.get("category") or item.get("*") or "").strip()
        if name:
            names.append(name)
    return names, parse_continuation(payload)
