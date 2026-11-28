"""索引存储：标准库 sqlite3，一张连接 + 一把锁。

为什么不用第三方 ORM：插件要能在宿主的裸 Python 里加载，多一个依赖就多一个
装包失败的机会（`services/http.py` 刻意手写传输层也是同一理由）。

为什么一把锁而不是连接池：索引写入只发生在后台同步（一个线程），
读取发生在工具调用（事件循环线程）。冲突很轻，`check_same_thread=False`
加互斥锁足够；连接池会把「多线程并发写同一个 db」这个坑重新引进来。
"""

from __future__ import annotations

import json
import sqlite3
import threading
from pathlib import Path
from typing import Iterable

SCHEMA_VERSION = 1

_SCHEMA = """
CREATE TABLE IF NOT EXISTS pages (
    site        TEXT NOT NULL,
    title       TEXT NOT NULL,
    norm        TEXT NOT NULL,
    is_redirect INTEGER NOT NULL DEFAULT 0,
    target      TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (site, title)
);
CREATE INDEX IF NOT EXISTS idx_pages_norm ON pages(site, norm);

CREATE TABLE IF NOT EXISTS categories (
    site TEXT NOT NULL,
    name TEXT NOT NULL,
    norm TEXT NOT NULL,
    PRIMARY KEY (site, name)
);
CREATE INDEX IF NOT EXISTS idx_categories_norm ON categories(site, norm);

CREATE TABLE IF NOT EXISTS meta (
    site  TEXT NOT NULL,
    key   TEXT NOT NULL,
    value TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (site, key)
);
"""


class IndexStore:
    """一个站点一份索引，共用同一个库文件。"""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self._lock = threading.Lock()
        self._conn: sqlite3.Connection | None = None

    # ------------------------------------------------------------ 连接

    def _ensure(self) -> sqlite3.Connection:
        if self._conn is not None:
            return self._conn
        self.path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.path), check_same_thread=False, timeout=10)
        # WAL：同步在后台写的同时，工具调用仍可读（不让查询等写完）
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.executescript(_SCHEMA)
        conn.execute(
            "INSERT OR IGNORE INTO meta(site, key, value) VALUES('', 'schema_version', ?)",
            (str(SCHEMA_VERSION),),
        )
        conn.commit()
        self._conn = conn
        return conn

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                try:
                    self._conn.close()
                finally:
                    self._conn = None

    # ------------------------------------------------------------ 写入

    def upsert_pages(self, site: str, rows: Iterable[tuple[str, str, bool, str]]) -> int:
        """写入页面行，返回新增条数。

        参数行：`(title, norm, is_redirect, target)`。
        已存在的行只在 `target` 非空时更新指向——重定向与条目是分两轮抓的，
        先到的条目行不能被后来的空 target 冲掉。
        """
        payload = [(site, title, norm, 1 if is_redirect else 0, target) for title, norm, is_redirect, target in rows]
        if not payload:
            return 0
        with self._lock:
            conn = self._ensure()
            before = conn.execute("SELECT COUNT(*) FROM pages WHERE site=?", (site,)).fetchone()[0]
            conn.executemany(
                """
                INSERT INTO pages(site, title, norm, is_redirect, target)
                VALUES(?, ?, ?, ?, ?)
                ON CONFLICT(site, title) DO UPDATE SET
                    norm        = excluded.norm,
                    is_redirect = excluded.is_redirect,
                    target      = CASE WHEN excluded.target <> '' THEN excluded.target ELSE pages.target END
                """,
                payload,
            )
            conn.commit()
            after = conn.execute("SELECT COUNT(*) FROM pages WHERE site=?", (site,)).fetchone()[0]
        return int(after - before)

    def upsert_categories(self, site: str, rows: Iterable[tuple[str, str]]) -> int:
        payload = [(site, name, norm) for name, norm in rows]
        if not payload:
            return 0
        with self._lock:
            conn = self._ensure()
            before = conn.execute("SELECT COUNT(*) FROM categories WHERE site=?", (site,)).fetchone()[0]
            conn.executemany(
                "INSERT OR IGNORE INTO categories(site, name, norm) VALUES(?, ?, ?)",
                payload,
            )
            conn.commit()
            after = conn.execute("SELECT COUNT(*) FROM categories WHERE site=?", (site,)).fetchone()[0]
        return int(after - before)

    # ------------------------------------------------------------ 元信息 / 游标

    def get_meta(self, site: str, key: str, default: str = "") -> str:
        with self._lock:
            conn = self._ensure()
            row = conn.execute(
                "SELECT value FROM meta WHERE site=? AND key=?", (site, key)
            ).fetchone()
        return str(row[0]) if row else default

    def set_meta(self, site: str, key: str, value: str) -> None:
        with self._lock:
            conn = self._ensure()
            conn.execute(
                "INSERT INTO meta(site, key, value) VALUES(?, ?, ?) "
                "ON CONFLICT(site, key) DO UPDATE SET value=excluded.value",
                (site, key, str(value)),
            )
            conn.commit()

    def get_cursor(self, site: str, phase: str) -> dict[str, str]:
        raw = self.get_meta(site, "cursor:%s" % phase, "")
        if not raw:
            return {}
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            return {}
        if not isinstance(data, dict):
            return {}
        return {str(key): str(value) for key, value in data.items()}

    def set_cursor(self, site: str, phase: str, cursor: dict[str, str] | None) -> None:
        self.set_meta(site, "cursor:%s" % phase, json.dumps(cursor or {}, ensure_ascii=False))

    def clear_site(self, site: str) -> None:
        """全量重建前清空该站点（游标一起清，否则会从中间续跑）。"""
        with self._lock:
            conn = self._ensure()
            conn.execute("DELETE FROM pages WHERE site=?", (site,))
            conn.execute("DELETE FROM categories WHERE site=?", (site,))
            conn.execute("DELETE FROM meta WHERE site=? AND key LIKE 'cursor:%'", (site,))
            conn.commit()

    # ------------------------------------------------------------ 查询

    def counts(self, site: str) -> dict[str, int]:
        with self._lock:
            conn = self._ensure()
            pages = conn.execute("SELECT COUNT(*) FROM pages WHERE site=?", (site,)).fetchone()[0]
            redirects = conn.execute(
                "SELECT COUNT(*) FROM pages WHERE site=? AND is_redirect=1", (site,)
            ).fetchone()[0]
            categories = conn.execute(
                "SELECT COUNT(*) FROM categories WHERE site=?", (site,)
            ).fetchone()[0]
        return {"pages": int(pages), "redirects": int(redirects), "categories": int(categories)}

    def is_ready(self, site: str) -> bool:
        """索引是否可用：至少抓到过页面，且第一轮枚举已完整结束。"""
        if self.counts(site)["pages"] <= 0:
            return False
        return bool(self.get_meta(site, "done:pages", ""))

    def find_by_norm(self, site: str, norm: str, limit: int = 5) -> list[str]:
        if not norm:
            return []
        with self._lock:
            conn = self._ensure()
            rows = conn.execute(
                "SELECT title FROM pages WHERE site=? AND norm=? LIMIT ?",
                (site, norm, int(limit)),
            ).fetchall()
        return [str(row[0]) for row in rows]

    def find_prefix(self, site: str, norm: str, limit: int = 5) -> list[str]:
        """前缀匹配，只用于「用户输入是词条名前缀」这一种情况。

        不用 LIKE '%x%'：中文 N-gram 之外的子串匹配会把「十周年」匹配到
        「乐正绫十周年」，反而把候选池搅浑。前缀足够覆盖「洛天」→「洛天依」。
        """
        cleaned = norm.replace("%", "").replace("_", "")
        if not cleaned:
            # 先去通配符再判空：顺序反了会拼出 LIKE '%'，把全库都匹配出来
            return []
        with self._lock:
            conn = self._ensure()
            rows = conn.execute(
                "SELECT title FROM pages WHERE site=? AND norm LIKE ? AND is_redirect=0 LIMIT ?",
                (site, cleaned + "%", int(limit)),
            ).fetchall()
        return [str(row[0]) for row in rows]

    def redirect_target(self, site: str, title: str) -> str:
        with self._lock:
            conn = self._ensure()
            row = conn.execute(
                "SELECT target FROM pages WHERE site=? AND title=?", (site, title)
            ).fetchone()
        return str(row[0]) if row and row[0] else ""

    def find_category(self, site: str, norm: str) -> str:
        if not norm:
            return ""
        with self._lock:
            conn = self._ensure()
            row = conn.execute(
                "SELECT name FROM categories WHERE site=? AND norm=? LIMIT 1", (site, norm)
            ).fetchone()
        return str(row[0]) if row else ""
