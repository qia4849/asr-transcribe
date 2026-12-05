"""SQLite 任务表。单进程串行处理，一个文件就够，不需要 Redis。

幂等规则：
    同一 key 且 size 未变且状态 DONE  -> 跳过
    同一 key 但 size 变了            -> 视为内容更新，重跑
    FAILED 且 attempts >= max_retry  -> 放弃
"""

import sqlite3
from datetime import datetime
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS tasks (
    key         TEXT PRIMARY KEY,
    rel         TEXT NOT NULL,
    size        INTEGER NOT NULL,
    status      TEXT NOT NULL,
    attempts    INTEGER NOT NULL DEFAULT 0,
    error       TEXT,
    duration    REAL,
    chars       INTEGER,
    elapsed     REAL,
    updated_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_status ON tasks(status);
-- 键值表，目前只存 last_scan_date：记录扫到哪一天，
-- 停机超过扫描窗口后靠它把漏掉的日期补回来
CREATE TABLE IF NOT EXISTS meta (
    key         TEXT PRIMARY KEY,
    value       TEXT NOT NULL
);
"""


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


class Store:
    def __init__(self, db_path: str):
        Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(db_path, timeout=30)
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.executescript(SCHEMA)
        self.conn.commit()

    def should_process(self, key: str, size: int, max_retry: int) -> tuple[bool, str]:
        row = self.conn.execute(
            "SELECT status, attempts, size FROM tasks WHERE key=?", (key,)
        ).fetchone()
        if row is None:
            return True, "新任务"
        status, attempts, old_size = row
        if status == "DONE" and old_size == size:
            return False, "已完成"
        if status == "DONE" and old_size != size:
            return True, "文件已更新"
        if status == "FAILED" and attempts >= max_retry:
            return False, f"失败已达上限({attempts})"
        return True, f"上次状态 {status}"

    def retry_candidates(self, max_retry: int, limit: int = 5000) -> list[tuple[str, int]]:
        """列出还需要重试的 (key, size)。

        PENDING 一律重试（文件当时还在写），FAILED 只要没到上限也重试。
        增量扫描只看得见「新出现的文件」，这些历史欠账不会再出现在扫描
        结果里，必须由任务表主动交出来，否则它们永远轮不到——这是丢数据的口子。
        """
        return self.conn.execute(
            "SELECT key, size FROM tasks "
            "WHERE status='PENDING' OR (status='FAILED' AND attempts < ?) "
            "ORDER BY updated_at LIMIT ?",
            (max_retry, limit),
        ).fetchall()

    def mark_running(self, key: str, rel: str, size: int) -> None:
        self.conn.execute(
            "INSERT INTO tasks(key, rel, size, status, attempts, updated_at) "
            "VALUES(?,?,?,'RUNNING',1,?) "
            "ON CONFLICT(key) DO UPDATE SET "
            "  status='RUNNING', attempts=attempts+1, size=excluded.size, "
            "  error=NULL, updated_at=excluded.updated_at",
            (key, rel, size, _now()),
        )
        self.conn.commit()

    def mark_pending(self, key: str, rel: str, size: int, reason: str) -> None:
        """文件还在写入，延后处理。不消耗重试次数，否则没写完就被判死。"""
        self.conn.execute(
            "INSERT INTO tasks(key, rel, size, status, attempts, error, updated_at) "
            "VALUES(?,?,?,'PENDING',0,?,?) "
            "ON CONFLICT(key) DO UPDATE SET "
            "  status='PENDING', size=excluded.size, error=excluded.error, "
            "  updated_at=excluded.updated_at",
            (key, rel, size, reason[:200], _now()),
        )
        self.conn.commit()

    def mark_done(
        self, key: str, duration: float, chars: int, elapsed: float
    ) -> None:
        self.conn.execute(
            "UPDATE tasks SET status='DONE', duration=?, chars=?, elapsed=?, "
            "error=NULL, updated_at=? WHERE key=?",
            (duration, chars, elapsed, _now(), key),
        )
        self.conn.commit()

    def mark_failed(self, key: str, error: str) -> int:
        """记一次失败，返回累计重试次数。上层据此判断是否已达放弃上限。"""
        self.conn.execute(
            "UPDATE tasks SET status='FAILED', error=?, updated_at=? WHERE key=?",
            (error[:500], _now(), key),
        )
        self.conn.commit()
        row = self.conn.execute("SELECT attempts FROM tasks WHERE key=?", (key,)).fetchone()
        return row[0] if row else 0

    def stats(self) -> dict:
        rows = self.conn.execute(
            "SELECT status, COUNT(*) FROM tasks GROUP BY status"
        ).fetchall()
        return {status: count for status, count in rows}

    def get_meta(self, key: str, default: str = "") -> str:
        row = self.conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return row[0] if row else default

    def set_meta(self, key: str, value: str) -> None:
        self.conn.execute(
            "INSERT INTO meta(key, value) VALUES(?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, value),
        )
        self.conn.commit()

    def close(self) -> None:
        self.conn.close()
