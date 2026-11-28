"""索引同步：把站点的标题、重定向、分类拉进本地库。

编排纪律借自 mohobot 的 `sync.py`（每个来源独立游标、独立失败计数、
连续失败熔断、进度落盘、慢速限流），但**不借**它的字段级合并与内容哈希：
索引里只有标题，没有可比对的字段，优先级与冲突记录无处施力。

与 mohobot 的一个关键差异：**每轮都重拉一遍标题表**，不做「上次之后的新增」。
VCPedia 主命名空间有 10,883 条（实测 `siteinfo statistics`），`aplimit=500`
也就是 22 个请求、几十秒；写入是幂等的 `INSERT OR IGNORE`，重拉没有副作用。
真正的增量同步需要站点给出「最近变更」游标，而 `list=recentchanges` 按时间窗
查询会在停机一周后漏掉大量条目——用一个 22 请求的全量枚举换掉这个坑，划算。

游标只在**一轮没跑完**时有用：进程重启或熔断后，从上次的 `apcontinue` 续，
不必从头再来。
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from datetime import datetime
from typing import Callable

from .. import client
from ..sites.base import SiteSpec
from .resolver import normalize_key
from .store import IndexStore


@dataclass
class SyncStats:
    """一轮同步的统计，直接进日志。"""

    site: str
    pages: int = 0
    redirects: int = 0
    categories: int = 0
    requests: int = 0
    failed: int = 0
    elapsed: float = 0.0
    aborted: str = ""
    completed: bool = False

    def as_dict(self) -> dict[str, object]:
        return {
            "site": self.site,
            "pages": self.pages,
            "redirects": self.redirects,
            "categories": self.categories,
            "requests": self.requests,
            "failed": self.failed,
            "elapsed": round(self.elapsed, 1),
            "aborted": self.aborted,
            "completed": self.completed,
        }

    def summary_text(self) -> str:
        parts = [
            "条目 %d" % self.pages,
            "重定向 %d" % self.redirects,
            "分类 %d" % self.categories,
        ]
        text = "%s 索引：%s（%d 请求 / %.1fs）" % (
            self.site,
            "、".join(parts),
            self.requests,
            self.elapsed,
        )
        if self.failed:
            text += "，失败 %d 次" % self.failed
        if self.aborted:
            text += "，已中止：%s" % self.aborted
        return text


#: 三个阶段：名字、中文标签、请求构造、响应解析、写入
_PAGES = "pages"
_REDIRECTS = "redirects"
_CATEGORIES = "categories"


def sync_site(
    store: IndexStore,
    transport,
    spec: SiteSpec,
    *,
    interval: float = 0.3,
    max_fail: int = 30,
    page_limit: int = 500,
    max_requests: int | None = None,
) -> SyncStats:
    """同步一个站点。阻塞实现，调用方负责丢进线程池。

    `max_requests` 是给试跑用的上限：到顶就停，并把原因写进 `aborted`，
    不会假装同步完成（`completed` 仍为 False）。
    """
    stats = SyncStats(site=spec.name)
    started = time.monotonic()
    budget = {"left": max_requests}

    try:
        _run_phase(
            store, transport, spec, stats,
            phase=_PAGES,
            build=lambda cursor: client.build_allpages_params(cursor, page_limit, 0, False),
            parse=client.parse_allpages_payload,
            apply=lambda items: store.upsert_pages(
                spec.name,
                [(title, normalize_key(title), False, "") for title in items],
            ),
            interval=interval,
            max_fail=max_fail,
            budget=budget,
            counter="pages",
        )
        if not stats.aborted:
            _run_phase(
                store, transport, spec, stats,
                phase=_REDIRECTS,
                build=lambda cursor: client.build_redirect_targets_params(cursor, page_limit),
                parse=client.parse_redirect_targets_payload,
                apply=lambda items: store.upsert_pages(
                    spec.name,
                    [
                        (source, normalize_key(source), True, target)
                        for source, target in items.items()
                    ],
                ),
                interval=interval,
                max_fail=max_fail,
                budget=budget,
                counter="redirects",
            )
        if not stats.aborted:
            _run_phase(
                store, transport, spec, stats,
                phase=_CATEGORIES,
                build=lambda cursor: client.build_allcategories_params(cursor, page_limit),
                parse=client.parse_allcategories_payload,
                apply=lambda items: store.upsert_categories(
                    spec.name, [(name, normalize_key(name)) for name in items]
                ),
                interval=interval,
                max_fail=max_fail,
                budget=budget,
                counter="categories",
            )
    finally:
        stats.elapsed = time.monotonic() - started

    stats.completed = not stats.aborted and bool(store.get_meta(spec.name, "done:pages", ""))
    return stats


def _run_phase(
    store: IndexStore,
    transport,
    spec: SiteSpec,
    stats: SyncStats,
    *,
    phase: str,
    build: Callable[[dict[str, str]], dict[str, str]],
    parse: Callable[[object], tuple],
    apply: Callable[[object], int],
    interval: float,
    max_fail: int,
    budget: dict[str, int | None],
    counter: str,
) -> None:
    """跑完一个枚举阶段。失败只计数与熔断，不抛给上层。"""
    cursor = store.get_cursor(spec.name, phase)
    consecutive = 0

    while True:
        if budget["left"] is not None:
            if budget["left"] <= 0:
                stats.aborted = "达到请求上限（试跑模式），%s 未跑完" % phase
                store.set_cursor(spec.name, phase, cursor)
                return
            budget["left"] -= 1

        try:
            payload = transport.get_json(build(cursor))
            stats.requests += 1
        except Exception as exc:  # noqa: BLE001 - 单页失败不该中断整轮
            stats.failed += 1
            consecutive += 1
            if consecutive >= max_fail:
                stats.aborted = "连续失败 %d 次（%s 阶段）：%s" % (consecutive, phase, exc)
                store.set_cursor(spec.name, phase, cursor)
                return
            time.sleep(max(interval, 0.5))
            continue

        items, next_cursor = parse(payload)
        consecutive = 0
        added = apply(items)
        setattr(stats, counter, getattr(stats, counter) + max(0, int(added)))

        if not next_cursor:
            # 一轮跑完：清游标，记完成时间。下次同步从头部重来（幂等写入）。
            store.set_cursor(spec.name, phase, {})
            store.set_meta(spec.name, "done:%s" % phase, datetime.now().isoformat(timespec="seconds"))
            return

        cursor = next_cursor
        store.set_cursor(spec.name, phase, cursor)
        if interval > 0:
            time.sleep(interval)
