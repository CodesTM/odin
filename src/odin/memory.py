"""Muninn — persistent SQLite memory, RBAC users, incidents, disk history, and chat state."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class MuninnMemory:
    """Thread-safe SQLite backing store for Odin 1.0."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=15)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        return conn

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS memories (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    category TEXT NOT NULL DEFAULT 'rule',
                    content TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS telegram_users (
                    telegram_id INTEGER PRIMARY KEY,
                    role TEXT NOT NULL CHECK(role IN ('admin', 'requester')),
                    display_name TEXT NOT NULL DEFAULT '',
                    auto_approve INTEGER NOT NULL DEFAULT 1,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS incidents (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    severity TEXT NOT NULL,
                    source TEXT NOT NULL,
                    title TEXT NOT NULL,
                    details TEXT NOT NULL DEFAULT '',
                    action_taken TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS disk_snapshots (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    pool_free_gb REAL,
                    pool_total_gb REAL,
                    ssd_free_gb REAL,
                    ssd_total_gb REAL,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS chat_messages (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    session_id TEXT NOT NULL,
                    role TEXT NOT NULL,
                    content TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS pending_requests (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    requester_telegram_id INTEGER NOT NULL,
                    requester_name TEXT NOT NULL,
                    media_type TEXT NOT NULL,
                    tmdb_id INTEGER NOT NULL,
                    title TEXT NOT NULL,
                    year TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'pending',
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS media_requests (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    telegram_id INTEGER NOT NULL,
                    requester_name TEXT NOT NULL,
                    media_type TEXT NOT NULL,
                    tmdb_id INTEGER NOT NULL,
                    title TEXT NOT NULL,
                    year TEXT NOT NULL DEFAULT '',
                    seasons_json TEXT NOT NULL DEFAULT '[]',
                    profile_id INTEGER,
                    profile_name TEXT NOT NULL DEFAULT '',
                    seerr_request_id INTEGER,
                    status TEXT NOT NULL DEFAULT 'requested',
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS kv_state (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                """
            )

    # ------------------------------------------------------------------
    # Memories (Muninn rules & preferences)
    # ------------------------------------------------------------------
    def add_memory(self, content: str, category: str = "rule") -> dict[str, Any]:
        now = _utc_now()
        with self._connect() as conn:
            cur = conn.execute(
                "INSERT INTO memories (category, content, created_at) VALUES (?, ?, ?)",
                (category.strip() or "rule", content.strip(), now),
            )
            return {
                "id": cur.lastrowid,
                "category": category,
                "content": content.strip(),
                "created_at": now,
            }

    def list_memories(self) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT id, category, content, created_at FROM memories ORDER BY id ASC"
            ).fetchall()
        return [dict(r) for r in rows]

    def delete_memory(self, memory_id: int) -> bool:
        with self._connect() as conn:
            cur = conn.execute("DELETE FROM memories WHERE id = ?", (memory_id,))
            return cur.rowcount > 0

    def format_memories_for_prompt(self) -> str:
        items = self.list_memories()
        if not items:
            return "(Még nincs mentett egyedi szabály.)"
        return "\n".join(f"- [#{m['id']} {m['category']}] {m['content']}" for m in items)

    # ------------------------------------------------------------------
    # Telegram RBAC Users
    # ------------------------------------------------------------------
    def seed_users(
        self, admin_ids: list[int], requester_ids: list[int], default_auto_approve: bool
    ) -> None:
        now = _utc_now()
        with self._connect() as conn:
            for uid in admin_ids:
                conn.execute(
                    """
                    INSERT INTO telegram_users (telegram_id, role, display_name, auto_approve, created_at)
                    VALUES (?, 'admin', 'Raven', 1, ?)
                    ON CONFLICT(telegram_id) DO UPDATE SET
                        role='admin',
                        display_name=CASE WHEN telegram_users.display_name IN ('', 'Admin') THEN 'Raven' ELSE telegram_users.display_name END
                    """,
                    (uid, now),
                )
            # Migrate any older 'Admin' request log entries to 'Raven'
            conn.execute(
                "UPDATE media_requests SET requester_name = 'Raven' WHERE requester_name = 'Admin'"
            )
            conn.execute(
                "UPDATE pending_requests SET requester_name = 'Raven' WHERE requester_name = 'Admin'"
            )
            for uid in requester_ids:
                if uid in admin_ids:
                    continue
                conn.execute(
                    """
                    INSERT OR IGNORE INTO telegram_users (telegram_id, role, display_name, auto_approve, created_at)
                    VALUES (?, 'requester', 'Requester', ?, ?)
                    """,
                    (uid, 1 if default_auto_approve else 0, now),
                )

    def upsert_user(
        self,
        telegram_id: int,
        role: str,
        display_name: str = "",
        auto_approve: bool = True,
    ) -> dict[str, Any]:
        if role not in ("admin", "requester"):
            raise ValueError("role must be 'admin' or 'requester'")
        now = _utc_now()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO telegram_users (telegram_id, role, display_name, auto_approve, created_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(telegram_id) DO UPDATE SET
                    role=excluded.role,
                    display_name=CASE WHEN excluded.display_name != '' THEN excluded.display_name ELSE telegram_users.display_name END,
                    auto_approve=excluded.auto_approve
                """,
                (telegram_id, role, display_name.strip(), 1 if auto_approve else 0, now),
            )
            row = conn.execute(
                "SELECT * FROM telegram_users WHERE telegram_id = ?", (telegram_id,)
            ).fetchone()
        return dict(row)

    def get_user(self, telegram_id: int) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM telegram_users WHERE telegram_id = ?", (telegram_id,)
            ).fetchone()
        return dict(row) if row else None

    def list_users(self) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM telegram_users ORDER BY role ASC, telegram_id ASC"
            ).fetchall()
        return [dict(r) for r in rows]

    def remove_user(self, telegram_id: int) -> bool:
        with self._connect() as conn:
            cur = conn.execute(
                "DELETE FROM telegram_users WHERE telegram_id = ?", (telegram_id,)
            )
            return cur.rowcount > 0

    def get_admin_ids(self) -> list[int]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT telegram_id FROM telegram_users WHERE role = 'admin'"
            ).fetchall()
        return [int(r["telegram_id"]) for r in rows]

    # ------------------------------------------------------------------
    # Incidents (Huginn log)
    # ------------------------------------------------------------------
    def log_incident(
        self,
        severity: str,
        source: str,
        title: str,
        details: str = "",
        action_taken: str = "",
    ) -> dict[str, Any]:
        now = _utc_now()
        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO incidents (severity, source, title, details, action_taken, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (severity, source, title, details[:2000], action_taken[:500], now),
            )
            return {
                "id": cur.lastrowid,
                "severity": severity,
                "source": source,
                "title": title,
                "details": details[:2000],
                "action_taken": action_taken[:500],
                "created_at": now,
            }

    def list_incidents(self, limit: int = 30) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM incidents ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
        return [dict(r) for r in rows]

    # ------------------------------------------------------------------
    # Disk Snapshots (for 7-day trend)
    # ------------------------------------------------------------------
    def record_disk_snapshot(
        self,
        pool_free_gb: float | None,
        pool_total_gb: float | None,
        ssd_free_gb: float | None,
        ssd_total_gb: float | None,
    ) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO disk_snapshots (pool_free_gb, pool_total_gb, ssd_free_gb, ssd_total_gb, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (pool_free_gb, pool_total_gb, ssd_free_gb, ssd_total_gb, _utc_now()),
            )

    def get_disk_trend(self, days: int = 7) -> dict[str, Any]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM disk_snapshots ORDER BY id DESC LIMIT ?", (days * 2 + 2,)
            ).fetchall()
        if not rows:
            return {"samples": 0}
        latest = dict(rows[0])
        oldest = dict(rows[-1])
        delta_pool = None
        if latest.get("pool_free_gb") is not None and oldest.get("pool_free_gb") is not None:
            delta_pool = round(latest["pool_free_gb"] - oldest["pool_free_gb"], 2)
        return {
            "samples": len(rows),
            "latest": latest,
            "oldest_compared": oldest,
            "pool_free_delta_gb": delta_pool,
        }

    # ------------------------------------------------------------------
    # Chat History (per session)
    # ------------------------------------------------------------------
    def append_chat(self, session_id: str, role: str, content: str) -> None:
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO chat_messages (session_id, role, content, created_at) VALUES (?, ?, ?, ?)",
                (session_id, role, content[:8000], _utc_now()),
            )

    def recent_chat(self, session_id: str, limit: int = 12) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT role, content, created_at FROM chat_messages
                WHERE session_id = ? ORDER BY id DESC LIMIT ?
                """,
                (session_id, limit),
            ).fetchall()
        return [dict(r) for r in reversed(rows)]

    def clear_chat(self, session_id: str) -> None:
        with self._connect() as conn:
            conn.execute("DELETE FROM chat_messages WHERE session_id = ?", (session_id,))

    # ------------------------------------------------------------------
    # Pending Media Requests (when auto_approve=False)
    # ------------------------------------------------------------------
    def create_pending_request(
        self,
        requester_telegram_id: int,
        requester_name: str,
        media_type: str,
        tmdb_id: int,
        title: str,
        year: str = "",
    ) -> int:
        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO pending_requests
                    (requester_telegram_id, requester_name, media_type, tmdb_id, title, year, status, created_at)
                VALUES (?, ?, ?, ?, ?, ?, 'pending', ?)
                """,
                (requester_telegram_id, requester_name, media_type, tmdb_id, title, year, _utc_now()),
            )
            return int(cur.lastrowid)

    def get_pending_request(self, req_id: int) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM pending_requests WHERE id = ?", (req_id,)
            ).fetchone()
        return dict(row) if row else None

    def set_pending_request_status(self, req_id: int, status: str) -> None:
        with self._connect() as conn:
            conn.execute(
                "UPDATE pending_requests SET status = ? WHERE id = ?", (status, req_id)
            )

    # ------------------------------------------------------------------
    # Media Request Ownership Log (who requested what — foundation for self-delete)
    # ------------------------------------------------------------------
    def record_media_request(
        self,
        *,
        telegram_id: int,
        requester_name: str,
        media_type: str,
        tmdb_id: int,
        title: str,
        year: str = "",
        seasons: list[int] | str | None = None,
        profile_id: int | None = None,
        profile_name: str = "",
        seerr_request_id: int | None = None,
    ) -> dict[str, Any]:
        now = _utc_now()
        seasons_json = json.dumps(seasons if seasons is not None else [])
        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO media_requests (
                    telegram_id, requester_name, media_type, tmdb_id, title, year,
                    seasons_json, profile_id, profile_name, seerr_request_id, status, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'requested', ?)
                """,
                (
                    int(telegram_id),
                    requester_name.strip() or f"User {telegram_id}",
                    media_type,
                    int(tmdb_id),
                    title.strip(),
                    year.strip(),
                    seasons_json,
                    profile_id,
                    profile_name.strip(),
                    seerr_request_id,
                    now,
                ),
            )
            return {
                "id": int(cur.lastrowid),
                "telegram_id": int(telegram_id),
                "requester_name": requester_name.strip(),
                "media_type": media_type,
                "tmdb_id": int(tmdb_id),
                "title": title.strip(),
                "year": year.strip(),
                "seasons": seasons if seasons is not None else [],
                "profile_id": profile_id,
                "profile_name": profile_name.strip(),
                "seerr_request_id": seerr_request_id,
                "status": "requested",
                "created_at": now,
            }

    def list_media_requests(
        self, *, telegram_id: int | None = None, limit: int = 50
    ) -> list[dict[str, Any]]:
        with self._connect() as conn:
            if telegram_id is not None:
                rows = conn.execute(
                    """
                    SELECT * FROM media_requests
                    WHERE telegram_id = ?
                    ORDER BY id DESC LIMIT ?
                    """,
                    (int(telegram_id), limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM media_requests ORDER BY id DESC LIMIT ?", (limit,)
                ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            d = dict(r)
            try:
                d["seasons"] = json.loads(d.pop("seasons_json", "[]"))
            except json.JSONDecodeError:
                d["seasons"] = []
            out.append(d)
        return out

    def list_active_media_requests(self) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM media_requests WHERE status = 'requested' ORDER BY id ASC"
            ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            d = dict(r)
            try:
                d["seasons"] = json.loads(d.pop("seasons_json", "[]"))
            except json.JSONDecodeError:
                d["seasons"] = []
            out.append(d)
        return out

    def mark_media_request_status(self, req_id: int, status: str) -> None:
        with self._connect() as conn:
            conn.execute(
                "UPDATE media_requests SET status = ? WHERE id = ?", (status, int(req_id))
            )

    def request_stats_by_user(self) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT
                    telegram_id,
                    MAX(requester_name) AS requester_name,
                    COUNT(*) AS total,
                    SUM(CASE WHEN media_type = 'movie' THEN 1 ELSE 0 END) AS movies,
                    SUM(CASE WHEN media_type = 'tv' THEN 1 ELSE 0 END) AS tv
                FROM media_requests
                GROUP BY telegram_id
                ORDER BY total DESC
                """
            ).fetchall()
        return [dict(r) for r in rows]

    # ------------------------------------------------------------------
    # Key-Value State
    # ------------------------------------------------------------------
    def get_kv(self, key: str, default: Any = None) -> Any:
        with self._connect() as conn:
            row = conn.execute("SELECT value FROM kv_state WHERE key = ?", (key,)).fetchone()
        if not row:
            return default
        try:
            return json.loads(row["value"])
        except json.JSONDecodeError:
            return row["value"]

    def set_kv(self, key: str, value: Any) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO kv_state (key, value, updated_at) VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at
                """,
                (key, json.dumps(value), _utc_now()),
            )
