"""vc-knowledge 主入口。

三个工具：
  vc_lookup   查一个词（角色/歌曲/创作者/术语）
  vc_list     列一个分类下的词条（带总数，硬截断）
  vc_works    按创作者或歌手列作品（走 Template: 数据源，仅支持的站点）

纯 Tool 型插件：不注册 Command、不挂 Hook、不调 ctx 的聊天能力，
所以 manifest 的 capabilities 是空数组。

数据来源是 `sites/` 里的站点描述，默认 VCPedia；备用站点由 `[site].fallbacks`
决定（默认空 = 不回落）。本地索引（`index/`）在 on_load 后**后台**建立，
只存标题/重定向/分类；未就绪时工具照常走在线搜索，不阻塞、不报错。

本文件刻意不写 `from __future__ import annotations`：
check_plugin.py 会因此直接判 FAIL（它会让 pydantic 解析配置模型失败）。
参考插件 moegirl_wiki_plugin 每个文件都写了这一行，照抄会卡在门禁。
"""

import asyncio
import contextlib
from pathlib import Path
from typing import Any, ClassVar

from maibot_sdk import MaiBotPlugin, PluginConfigBase, Tool
from maibot_sdk.types import CONFIG_RELOAD_SCOPE_SELF, ToolParameterInfo, ToolParamType

# 必须用**相对导入**：真机 Runner 把插件目录当包加载（plugin_loader 走
# spec_from_file_location + submodule_search_locations），此时 `import client`
# 会 ModuleNotFoundError —— 实测 Host 1.4.8 直接加载失败。
from . import client
from .config import SUPPORTED_CONFIG_VERSION, VcKnowledgeConfig
from .index import IndexResolver, IndexStore, sync_site
from .services import AuthBlocked, ListService, QueryService, Transport, WorksService
from .services.http import HttpError, RequestTimeout
from .sites import DEFAULT_SITE, SiteSpec, get_site, resolve_chain, split_sites
from .sites.base import UnknownSite

# 工具级总时限：单请求 8 秒 + 一次重试 + 并发重叠，12 秒覆盖实测最坏情况。
# 超时后如实报错，不静默返回空结果 —— 否则「网络挂了」会被 LLM 说成「没这个词条」。
_TOTAL_BUDGET_SECONDS = 12.0

# 索引库文件名，落在 ctx.paths.data_dir 下
_INDEX_DB_NAME = "vc_index.db"

# 首轮索引延迟：宿主加载插件、连 adapter、预热模型都在启动这几秒里，
# 此时再向社区站发 20 多个请求只会互相拖慢；也让「on_load 不发网络请求」成为可验证的性质。
_INDEX_FIRST_DELAY_SECONDS = 5.0


def client_ua(spec: SiteSpec) -> str:
    """站点 UA。统一走这里，避免各处写字面量把站点识别（或拦截规则）改坏。"""
    return spec.user_agent


class VcKnowledge(MaiBotPlugin):
    """中V 知识查询插件。辅助方法一律放在装饰器之前，避免装饰器绑错函数。"""

    config_model: ClassVar[type[PluginConfigBase] | None] = VcKnowledgeConfig

    def __init__(self) -> None:
        super().__init__()
        self._transport: Transport | None = None
        self._query: QueryService | None = None
        self._lister: ListService | None = None
        self._works: WorksService | None = None
        self._spec: SiteSpec | None = None
        self._last_error: str = ""
        self._index_store: IndexStore | None = None
        self._index_transport: Transport | None = None
        self._index_task: asyncio.Task | None = None

    # ============================================================ 生命周期

    async def on_load(self) -> None:
        cfg = self.config
        spec = self._chain()[0]
        self.ctx.logger.info(
            "vc-knowledge v%s 已加载 (站点=%s, timeout=%ss, parallel=%d, cache_ttl=%ss, index=%s)",
            SUPPORTED_CONFIG_VERSION,
            spec.name,
            cfg.network.timeout_seconds,
            cfg.network.max_parallel,
            cfg.cache.ttl_seconds,
            "on" if cfg.index.enabled else "off",
        )
        # 不做握手预热：预热解决不了本机出口的延迟抖动（实测萌百 13-16s、
        # VCPedia 0.3-13s 都随出口波动），只会让每次重启都向站点白打一次请求。
        self._ensure_services()
        self._start_index_task()

    async def on_unload(self) -> None:
        await self._stop_index_task()
        self._close_index()
        self._close_transport()
        self.ctx.logger.info("vc-knowledge 已卸载")

    async def on_config_update(self, scope: str, config_data: dict[str, Any], version: str) -> None:
        del config_data
        if scope != CONFIG_RELOAD_SCOPE_SELF:
            return
        # 配置变了：先停后台任务（它握着旧站点的 transport），再丢连接与服务，
        # 下次调用按新配置重建，随后按新配置重启索引任务。
        await self._stop_index_task()
        self._close_index()
        self._close_transport()
        self.ctx.logger.info(
            "vc-knowledge 配置已更新 version=%s，服务与索引将按新配置重建", version
        )
        self._start_index_task()

    # ============================================================ 站点

    def _chain(self) -> list[SiteSpec]:
        """默认站 + 备用站。配置写错时**退回默认站并报错**，不静默按错的跑。"""
        cfg = self.config
        try:
            return resolve_chain(
                cfg.site.default or DEFAULT_SITE,
                split_sites(cfg.site.fallbacks),
                cfg.site.api_base_override,
            )
        except UnknownSite as exc:
            self.ctx.logger.error("站点配置无效，已退回 %s：%s", DEFAULT_SITE, exc)
            return [get_site(DEFAULT_SITE)]

    def _activate(self, spec: SiteSpec) -> None:
        """把服务切到指定站点。

        三种情况保持不动：
          - 已有外部注入的 transport（测试夹具：`_query` 有值但 `_spec` 为空）；
          - 当前正是这个站点；
          - 什么都没建过（直接建目标站点，省一次拆装）。
        """
        if self._query is not None and self._spec is None:
            return
        if (
            self._query is not None
            and self._spec is not None
            and self._spec.name == spec.name
            and self._spec.api_base == spec.api_base
        ):
            return
        if self._transport is not None:
            self._close_transport()
        self._ensure_services(spec)

    # ============================================================ 内部辅助

    def _close_transport(self) -> None:
        if self._transport is not None:
            try:
                self._transport.close()
            except Exception:  # noqa: BLE001 - 卸载/重载阶段不再抛错
                pass
        self._transport = None
        self._query = None
        self._lister = None
        self._works = None
        self._spec = None

    def _close_index(self) -> None:
        if self._index_transport is not None:
            try:
                self._index_transport.close()
            except Exception:  # noqa: BLE001
                pass
        self._index_transport = None
        if self._index_store is not None:
            try:
                self._index_store.close()
            except Exception:  # noqa: BLE001
                pass
        self._index_store = None

    def _ensure_services(self, spec: SiteSpec | None = None) -> SiteSpec:
        if self._query is not None and self._transport is not None:
            return self._spec or spec or self._chain()[0]
        target = spec or self._spec or self._chain()[0]
        cfg = self.config
        self._transport = Transport(
            target,
            timeout=cfg.network.timeout_seconds,
            user_agent=client_ua(target),
            max_parallel=cfg.network.max_parallel,
        )
        self._query = QueryService(
            transport=self._transport,
            prefer_exact_title=cfg.tool.prefer_exact_title,
            cache_ttl_seconds=cfg.cache.ttl_seconds,
            max_entries=128,
            default_max_candidates=cfg.result.max_candidates,
        )
        self._lister = ListService(
            transport=self._transport,
            cache_ttl_seconds=cfg.cache.ttl_seconds,
            default_limit=cfg.result.list_limit,
        )
        # 作品清单变动很慢，缓存给得更长，减少对社区站的重复请求
        self._works = WorksService(
            transport=self._transport,
            cache_ttl_seconds=max(cfg.cache.ttl_seconds, 600),
            default_limit=cfg.result.works_limit,
        )
        self._spec = target
        return target

    # ------------------------------------------------------------ 索引

    def _store(self) -> IndexStore | None:
        cfg = self.config
        if not getattr(cfg.index, "enabled", True):
            return None
        if self._index_store is not None:
            return self._index_store
        try:
            base = Path(self.ctx.paths.data_dir)
        except Exception as exc:  # noqa: BLE001 - 没有 data_dir 时放弃索引，不影响查询
            self.ctx.logger.warning("vc-knowledge 取不到 data_dir，本地索引停用：%s", exc)
            return None
        try:
            self._index_store = IndexStore(base / _INDEX_DB_NAME)
        except Exception as exc:  # noqa: BLE001
            self.ctx.logger.warning("vc-knowledge 索引库打开失败，本地索引停用：%s", exc)
            return None
        return self._index_store

    def _resolver(self, spec: SiteSpec) -> IndexResolver | None:
        store = self._store()
        if store is None:
            return None
        return IndexResolver(store, spec.name)

    def _canonical_title(self, spec: SiteSpec, query: str) -> str:
        """用索引把口语写法换成准确标题。命中不了就返回空串，走原查询。"""
        resolver = self._resolver(spec)
        if resolver is None:
            return ""
        try:
            hit = resolver.resolve(query)
        except Exception as exc:  # noqa: BLE001 - 索引是锦上添花，坏了不许拖垮查询
            self.ctx.logger.warning("vc-knowledge 索引解析失败（%s）：%s", query, exc)
            return ""
        return hit.title if hit else ""

    def _start_index_task(self) -> None:
        if self._index_task is not None and not self._index_task.done():
            return
        if self._store() is None:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            # 同步上下文（如部分测试）里没有事件循环，索引留给下次 on_load
            return
        self._index_task = loop.create_task(self._index_loop())

    async def _stop_index_task(self) -> None:
        task, self._index_task = self._index_task, None
        if task is None or task.done():
            return
        task.cancel()
        # 最多等 1 秒：同步跑在 asyncio.to_thread 里，取消协程不会中断线程，
        # 无上限地等会让 on_unload 卡在它身上。超时就放手，线程自己收尾。
        with contextlib.suppress(Exception):
            await asyncio.wait({task}, timeout=1.0)

    async def _index_loop(self) -> None:
        """首轮建索引，之后按间隔重拉。异常只记录，不终止循环。"""
        first = True
        while True:
            if first:
                first = False
                await asyncio.sleep(_INDEX_FIRST_DELAY_SECONDS)
            try:
                await self._sync_index_once()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                self.ctx.logger.warning("vc-knowledge 索引同步异常：%s", exc)
            await asyncio.sleep(max(1, int(self.config.index.refresh_hours)) * 3600)

    async def _sync_index_once(self) -> None:
        store = self._store()
        if store is None:
            return
        spec = self._chain()[0]
        cfg = self.config.index
        transport = self._index_transport_for(spec)
        stats = await asyncio.to_thread(
            sync_site,
            store,
            transport,
            spec,
            interval=float(cfg.interval_seconds),
            max_fail=int(cfg.max_fail),
            page_limit=500,
        )
        log = self.ctx.logger.info if stats.completed else self.ctx.logger.warning
        log("vc-knowledge %s", stats.summary_text())

    def _index_transport_for(self, spec: SiteSpec) -> Transport:
        """索引同步用**独立** transport：不复用查询连接，避免长任务占锁拖慢工具调用。"""
        current = self._index_transport
        if current is not None and current.spec.name == spec.name:
            return current
        if current is not None:
            with contextlib.suppress(Exception):
                current.close()
        self._index_transport = Transport(
            spec,
            timeout=max(10, int(self.config.network.timeout_seconds)),
            user_agent=client_ua(spec),
            max_parallel=1,
        )
        return self._index_transport

    # ------------------------------------------------------------ 失败回落

    async def _run_chain(self, call, accept, chain: list[SiteSpec] | None = None):
        """按站点链依次尝试，返回 (站点, 结果, 错误)。

        切站的两种条件：网络/反爬故障，或业务上的「查不到」。
        「有歧义」不算失败——那是有效答案，切站只会让候选池混乱。
        """
        specs = chain if chain is not None else self._chain()
        last_result = None
        last_error: Exception | None = None
        last_spec: SiteSpec | None = specs[-1] if specs else None
        for spec in specs:
            last_spec = spec
            self._activate(spec)
            try:
                result = await asyncio.wait_for(call(spec), timeout=_TOTAL_BUDGET_SECONDS)
            except Exception as exc:  # noqa: BLE001 - 统一在这里分型
                if not isinstance(
                    exc, (AuthBlocked, RequestTimeout, HttpError, TimeoutError, asyncio.TimeoutError)
                ):
                    raise
                last_error = exc
                self.ctx.logger.warning("vc-knowledge 站点 %s 请求失败：%s", spec.label, exc)
                continue
            last_result = result
            if accept(result):
                return spec, result, None
        return last_spec, last_result, last_error

    def _report_error(self, tool: str, exc: Exception, spec: SiteSpec | None) -> str:
        """把异常翻译成给 LLM 看的话。

        关键：区分「网络/反爬故障」与「确实没查到」。
        前者必须让 LLM 知道「这次没查成」，后者才是「没有这个词条」。
        """
        label = spec.label if spec is not None else "数据源"
        if isinstance(exc, AuthBlocked):
            # 文案由插件组装，不直接透传异常消息：状态码的含义必须稳定可读，
            # 否则 LLM 会把「被反爬拦了」当成「没有这个词条」。
            # 状态码跟着异常走（实测站点用 403 与 567 两种），不写死 403。
            status = int(getattr(exc, "status", 403) or 403)
            text = (
                "%s 拒绝了请求（%s）。站点反爬（VCPedia 为 Anubis）拦下了这次查询："
                "实测该站按 User-Agent 黑名单拦截，对 python-requests 一族返回 HTML 拦截页。"
                "本次没有查到结果，不代表词条不存在。"
            ) % (label, status)
        elif isinstance(exc, RequestTimeout):
            # 必须放在 HttpError 之前判断：RequestTimeout 是 HttpError 的子类，
            # 顺序反了会被归到「查询失败」分支，丢失「超时」这个关键信息。
            text = "查询 %s 超时（站点或本地网络响应过慢），本次没有查到结果。" % label
        elif isinstance(exc, (TimeoutError, asyncio.TimeoutError)):
            # asyncio.wait_for 在外层总预算耗尽时抛的是内建 TimeoutError
            text = "查询 %s 超时（站点或本地网络响应过慢），本次没有查到结果。" % label
        elif isinstance(exc, HttpError):
            text = "查询 %s 失败：%s" % (label, exc)
        else:
            text = "查询 %s 时出现异常：%s" % (label, exc)

        if text != self._last_error:
            # 同样的错误不重复刷日志，但变化时必须记，否则排障无据
            self.ctx.logger.warning("vc-knowledge %s 失败: %s", tool, exc)
            self._last_error = text
        return text

    @staticmethod
    def _format_lookup(result: Any) -> str:
        if result.status == "ok" and result.page is not None:
            page = result.page
            lines = ["词条：%s" % page.title]
            if page.summary:
                lines.append("摘要：%s" % _truncate(page.summary, 800))
            lines.append("链接：%s" % page.url)
            if page.categories:
                lines.append("分类：%s" % "、".join(page.categories[:4]))
            if client.looks_like_song(page.categories):
                # 只在这一层加，不进 LookupResult：QueryService 会缓存结果对象，
                # 写进去会把文案固化成旧格式。提示不点任何插件/工具名——
                # 那些插件卸载后，点名就变成误导；这里说的是本工具的能力边界。
                lines.append(
                    "（注：本工具只提供词条摘要；歌词原文与逐项创作署名"
                    "（作词/作曲/编曲等）不在摘要内。）"
                )
            if result.candidates:
                lines.append("")
                lines.append("相关词条：")
                for index, item in enumerate(result.candidates, start=1):
                    lines.append("%d. %s" % (index, item.title))
                    if item.description:
                        lines.append("   %s" % _truncate(item.description, 120))
                    lines.append("   %s" % item.url)
            return "\n".join(lines)

        if result.status == "ambiguous":
            lines = [result.message or "以下词条可能相关："]
            for index, item in enumerate(result.candidates, start=1):
                lines.append("%d. %s" % (index, item.title))
                if item.description:
                    lines.append("   %s" % _truncate(item.description, 120))
                lines.append("   %s" % item.url)
            return "\n".join(lines)

        return result.message or "未找到明显匹配的词条。"

    @staticmethod
    def _format_list(result: Any) -> str:
        if result.status == "not_found":
            return result.message or "没有找到该分类下的词条。"

        if result.subcategories:
            lines = [result.message or "该分类只含子分类："]
            for name in result.subcategories[:20]:
                lines.append("- %s" % name)
            if len(result.subcategories) > 20:
                lines.append("（还有 %d 个子分类未列出）" % (len(result.subcategories) - 20))
            lines.append("分类页：%s" % result.category_url)
            return "\n".join(lines)

        shown = len(result.titles)
        header = "分类「%s」共 %d 个词条" % (result.category, result.total)
        if result.total > shown:
            header += "，下面列出前 %d 个" % shown
        lines = [header + "："]
        lines.extend("- %s" % title for title in result.titles)
        if result.total > shown:
            lines.append("完整列表见：%s" % result.category_url)
        return "\n".join(lines)

    @staticmethod
    def _format_works(result: Any, spec: SiteSpec | None = None) -> str:
        if result.status == "ambiguous":
            lines = [result.message or "匹配到多个模板："]
            for index, item in enumerate(result.candidates, start=1):
                lines.append("%d. %s" % (index, item.title))
            lines.append("请指明具体是哪一个，再查一次。")
            return "\n".join(lines)

        if result.status == "not_found":
            return result.message or "没有找到对应的作品清单。"

        shown = len(result.items)
        header = "模板「Template:%s」共收录 %d 个作品" % (result.template, result.total)
        if result.total > shown:
            header += "，下面列出前 %d 个" % shown
        lines = [header + "："]
        lines.extend("- %s" % item.title for item in result.items)
        if result.dropped:
            lines.append("（已剔除 %d 条非作品条目，如作者页、专辑页、失效链接）" % result.dropped)
        if result.message:
            # 分类分页未取全时如实说明，避免 LLM 把不完整清单当完整清单转述
            lines.append("注：%s" % result.message)
        lines.append("模板页：%s" % client.template_url(result.template, spec))
        return "\n".join(lines)

    # ============================================================ Tool 1

    @Tool(
        "vc_lookup",
        description=(
            "查询中V（中文歌声合成）词条，返回摘要、链接、分类与相关词条。"
            "适用于：虚拟歌手是谁、某首中V 歌曲是什么、P 主/创作者是谁、"
            "社团与活动介绍、以及中V 圈的术语和梗。数据源当前为 VCPedia。"
            "只返回摘要与链接，**不含歌词原文，也不含逐项创作署名**"
            "（作词/作曲/编曲/调校等）；要歌词或署名明细请用专门的歌词库工具。"
            "如果返回的是候选列表而不是摘要，说明词条名有歧义，需要挑定一个再查。"
            "只覆盖中V 领域，动画、游戏等其它百科词条不在收录范围。"
        ),
        detailed_description=(
            "调用建议：query 传词条名本身（如「乐正绫」「普通DISCO」「ilem」），"
            "不要带「帮我查」「是谁」这类问句成分。"
            "想列某个分类下的所有词条用 vc_list；"
            "想知道某位创作者或歌手写过哪些作品用 vc_works。"
        ),
        parameters=[
            ToolParameterInfo(
                name="query",
                param_type=ToolParamType.STRING,
                description="要查询的词条名或关键词，如「乐正绫」「普通DISCO」",
                required=True,
            ),
            ToolParameterInfo(
                name="mode",
                param_type=ToolParamType.STRING,
                description="summary 返回主词条摘要；candidates 只返回候选列表",
                required=False,
                enum_values=["summary", "candidates"],
                default="summary",
            ),
            ToolParameterInfo(
                name="max_candidates",
                param_type=ToolParamType.INTEGER,
                description="候选数量上限，留空用配置默认值",
                required=False,
            ),
        ],
    )
    async def tool_vc_lookup(
        self,
        query: str = "",
        mode: str = "summary",
        max_candidates: int | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        del kwargs
        text = str(query or "").strip()
        if not text:
            return {"success": False, "content": "查询词不能为空。", "error": "empty_query"}

        normalized_mode = str(mode or "summary").strip() or "summary"
        if normalized_mode not in ("summary", "candidates"):
            normalized_mode = "summary"

        def call(spec: SiteSpec):
            assert self._query is not None
            return self._query.lookup(
                text,
                mode=normalized_mode,
                max_candidates=max_candidates,
                canonical=self._canonical_title(spec, text),
            )

        spec, result, error = await self._run_chain(call, lambda r: r.status != "not_found")
        if error is not None:
            return {
                "success": False,
                "content": self._report_error("lookup", error, spec),
                "error": error.__class__.__name__,
            }

        # not_found / ambiguous 是正常业务结果，对 LLM 而言调用本身是成功的
        return {"success": True, "content": self._format_lookup(result)}

    # ============================================================ Tool 2

    @Tool(
        "vc_list",
        description=(
            "列出中V 维基一个分类下的词条，并给出该分类的词条总数。"
            "适用于「殿堂曲都有哪些」「中文传说曲有哪些」这类问题。"
            "返回的是前 N 个词条加总数与分类页链接，不会翻页；"
            "只列分类成员名，不含条目正文。"
            "如果该分类本身只含子分类，会列出子分类名供你接着查。"
        ),
        detailed_description=(
            "分类名要尽量精确，如「VOCALOID中文殿堂曲」而不是「殿堂曲」"
            "（后者只含分子分类）。不确定分类名时，可以先用 vc_lookup 查相关词条，"
            "从它返回的分类字段里取准确的分类名。"
        ),
        parameters=[
            ToolParameterInfo(
                name="category",
                param_type=ToolParamType.STRING,
                description="分类名，可带或不带「Category:」前缀，如「VOCALOID中文殿堂曲」",
                required=True,
            ),
            ToolParameterInfo(
                name="limit",
                param_type=ToolParamType.INTEGER,
                description="返回条数上限，默认 20，最大 50",
                required=False,
            ),
        ],
    )
    async def tool_vc_list(
        self,
        category: str = "",
        limit: int | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        del kwargs
        text = str(category or "").strip()
        if not text:
            return {"success": False, "content": "分类名不能为空。", "error": "empty_category"}

        def call(spec: SiteSpec):
            assert self._lister is not None
            return self._lister.list_category(text, limit=limit)

        spec, result, error = await self._run_chain(call, lambda r: r.status != "not_found")
        if error is not None:
            return {
                "success": False,
                "content": self._report_error("list", error, spec),
                "error": error.__class__.__name__,
            }

        return {"success": True, "content": self._format_list(result)}

    # ============================================================ Tool 3

    @Tool(
        "vc_works",
        description=(
            "列出某位创作者（P 主、曲师、词作）或某位虚拟歌手的作品清单。"
            "适用于「ilem 写过哪些歌」「洛天依 2013 年唱了哪些歌」这类问题。"
            "口径是站点的**作品模板**（由编者维护），覆盖面比人工整理的曲库更全，"
            "但可能滞后于站点最新编辑；只给作品名与链接，不含歌词与逐项署名。"
            "如果名字匹配到多个模板，会返回候选让你指定，不会擅自挑一个。"
        ),
        detailed_description=(
            "数据来自 VCPedia 的作品模板（Template:创作者名 或 Template:歌手名/年份），"
            "因此只能覆盖建了模板的创作者。歌手想按年份查时传 year。"
            "要查作品本身的介绍（作词作曲、歌词等）请改用 vc_lookup；"
            "要歌词原文，用专门的歌词库工具。"
        ),
        parameters=[
            ToolParameterInfo(
                name="name",
                param_type=ToolParamType.STRING,
                description="创作者名或歌手名，如「ilem」「纯白」「洛天依」",
                required=True,
            ),
            ToolParameterInfo(
                name="year",
                param_type=ToolParamType.STRING,
                description="可选，仅歌手有效，四位年份如「2013」",
                required=False,
            ),
            ToolParameterInfo(
                name="limit",
                param_type=ToolParamType.INTEGER,
                description="返回作品条数上限，默认 40",
                required=False,
            ),
        ],
    )
    async def tool_vc_works(
        self,
        name: str = "",
        year: str = "",
        limit: int | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        del kwargs
        text = str(name or "").strip()
        if not text:
            return {"success": False, "content": "名字不能为空。", "error": "empty_name"}

        # 作品清单依赖站点的模板与分类编辑习惯，能力位没声明的站点直接不查：
        # 换到别的维基上，同一套分类关键词会静默误判（把专辑当歌曲，或全过滤掉）。
        specs = [spec for spec in self._chain() if spec.supports_works]
        if not specs:
            return {
                "success": True,
                "content": (
                    "当前配置的数据源不提供作品清单（该数据依赖模板与分类约定，"
                    "仅部分站点支持）。可以改用 vc_lookup 查具体作品。"
                ),
            }

        def call(spec: SiteSpec):
            assert self._works is not None
            return self._works.works(text, year=str(year or "").strip(), limit=limit)

        spec, result, error = await self._run_chain(
            call, lambda r: r.status != "not_found", chain=specs
        )
        if error is not None:
            return {
                "success": False,
                "content": self._report_error("works", error, spec),
                "error": error.__class__.__name__,
            }

        return {"success": True, "content": self._format_works(result, spec)}


def _truncate(text: str, limit: int) -> str:
    """压缩空白后截断，避免摘要里的换行把结果撑得很长。"""
    compact = " ".join(str(text or "").split())
    if len(compact) <= limit:
        return compact
    return compact[: max(0, limit - 1)].rstrip() + "…"


def create_plugin() -> VcKnowledge:
    """Runner 加载入口。"""
    return VcKnowledge()
