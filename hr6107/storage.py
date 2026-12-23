from __future__ import annotations

import json
import os
import re
import secrets
import sqlite3
import threading
from datetime import datetime
from pathlib import Path
from typing import Any

_SAFE_TOKEN_RE = re.compile(r"[^a-zA-Z0-9_-]+")


def _sanitize_token(value: str, fallback: str = "snap") -> str:
    cleaned = _SAFE_TOKEN_RE.sub("_", value.strip()).strip("_")
    return cleaned[:24] or fallback


def _timestamp_slug(captured_at: str) -> str:
    try:
        dt = datetime.fromisoformat(captured_at)
        return dt.strftime("%Y%m%d_%H%M%S")
    except ValueError:
        digits = re.sub(r"\D+", "", captured_at)
        return (digits[:14] or "unknown").ljust(14, "0")


def _snapshot_row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    snap_id = int(row["id"])
    return {
        "id": snap_id,
        "call_id": row["call_id"],
        "captured_at": row["captured_at"],
        "trigger": row["trigger"],
        "filename": row["filename"],
        "width": int(row["width"]),
        "height": int(row["height"]),
        "size_bytes": int(row["size_bytes"]),
        "video_packets": int(row["video_packets"]),
        "url": f"/api/snapshots/{snap_id}/image",
    }


def _event_row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    try:
        data = json.loads(row["data_json"]) if row["data_json"] else {}
    except json.JSONDecodeError:
        data = {}
    return {
        "id": int(row["id"]),
        "time": row["created_at"],
        "direction": row["direction"],
        "level": row["level"],
        "message": row["message"],
        "call_id": row["call_id"],
        "data": data,
    }


def _call_row_to_dict(row: sqlite3.Row, snapshots: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    return {
        "id": int(row["id"]),
        "started_at": row["started_at"],
        "answered_at": row["answered_at"],
        "ended_at": row["ended_at"],
        "end_reason": row["end_reason"],
        "status": row["status"],
        "door_ip": row["door_ip"],
        "unlocked": bool(row["unlocked"]),
        "unlocked_at": row["unlocked_at"],
        "unlock_source": row["unlock_source"],
        "video_packets": int(row["video_packets"]),
        "audio_packets": int(row["audio_packets"]),
        "audio_tx_packets": int(row["audio_tx_packets"]),
        "snapshot_count": int(row["snapshot_count"]),
        "latest_snapshot_id": row["latest_snapshot_id"],
        "notes": row["notes"],
        "snapshots": snapshots if snapshots is not None else [],
    }


class Storage:
    """Thread-safe SQLite database and JPEG snapshot storage manager."""

    def __init__(
        self,
        db_path: Path,
        snapshots_dir: Path,
        max_snapshots: int = 500,
        max_event_logs: int = 20000,
    ) -> None:
        self.db_path = Path(db_path)
        self.snapshots_dir = Path(snapshots_dir)
        self.max_snapshots = max(1, int(max_snapshots))
        self.max_event_logs = max(100, int(max_event_logs))
        self._lock = threading.RLock()
        self._event_writes = 0

        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.snapshots_dir.mkdir(parents=True, exist_ok=True)

        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._init_schema()

    def _init_schema(self) -> None:
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL;")
            self._conn.execute("PRAGMA synchronous=NORMAL;")
            self._conn.execute("PRAGMA foreign_keys=ON;")
            self._conn.execute("PRAGMA busy_timeout=5000;")
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS call_sessions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    started_at TEXT NOT NULL,
                    answered_at TEXT,
                    ended_at TEXT,
                    end_reason TEXT,
                    status TEXT NOT NULL,
                    door_ip TEXT NOT NULL,
                    unlocked INTEGER NOT NULL DEFAULT 0,
                    unlocked_at TEXT,
                    unlock_source TEXT,
                    video_packets INTEGER NOT NULL DEFAULT 0,
                    audio_packets INTEGER NOT NULL DEFAULT 0,
                    audio_tx_packets INTEGER NOT NULL DEFAULT 0,
                    snapshot_count INTEGER NOT NULL DEFAULT 0,
                    latest_snapshot_id INTEGER,
                    notes TEXT
                );

                CREATE TABLE IF NOT EXISTS snapshots (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    call_id INTEGER REFERENCES call_sessions(id) ON DELETE SET NULL,
                    captured_at TEXT NOT NULL,
                    trigger TEXT NOT NULL,
                    filename TEXT NOT NULL UNIQUE,
                    width INTEGER NOT NULL,
                    height INTEGER NOT NULL,
                    size_bytes INTEGER NOT NULL,
                    video_packets INTEGER NOT NULL DEFAULT 0
                );

                CREATE TABLE IF NOT EXISTS event_logs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    created_at TEXT NOT NULL,
                    direction TEXT NOT NULL,
                    level TEXT NOT NULL,
                    message TEXT NOT NULL,
                    call_id INTEGER,
                    data_json TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_calls_started_at ON call_sessions(started_at DESC);
                CREATE INDEX IF NOT EXISTS idx_snapshots_captured_at ON snapshots(captured_at DESC);
                CREATE INDEX IF NOT EXISTS idx_snapshots_call_id ON snapshots(call_id);
                CREATE INDEX IF NOT EXISTS idx_events_call_id ON event_logs(call_id);
                """
            )
            self._conn.commit()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def _safe_resolve_snapshot(self, filename: str) -> Path | None:
        root = self.snapshots_dir.resolve()
        candidate = (root / filename).resolve()
        try:
            candidate.relative_to(root)
        except ValueError:
            return None
        return candidate

    def _remove_file(self, filename: str) -> None:
        path = self._safe_resolve_snapshot(filename)
        if path is not None and path.is_file():
            try:
                path.unlink()
            except OSError:
                pass

    def record_event(
        self,
        created_at: str,
        direction: str,
        level: str,
        message: str,
        data: dict[str, Any] | None = None,
        call_id: int | None = None,
    ) -> int:
        payload_json = json.dumps(data or {}, ensure_ascii=False, default=str)
        with self._lock:
            cur = self._conn.execute(
                """
                INSERT INTO event_logs (created_at, direction, level, message, call_id, data_json)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (created_at, direction, level, message, call_id, payload_json),
            )
            event_id = int(cur.lastrowid)
            self._event_writes += 1
            if self._event_writes % 200 == 0:
                self._prune_events_locked()
            self._conn.commit()
            return event_id

    def _prune_events_locked(self) -> None:
        total = int(self._conn.execute("SELECT COUNT(*) FROM event_logs").fetchone()[0])
        excess = total - self.max_event_logs
        if excess > 0:
            self._conn.execute(
                """
                DELETE FROM event_logs
                WHERE id IN (
                    SELECT id FROM event_logs ORDER BY id ASC LIMIT ?
                )
                """,
                (excess,),
            )

    def prune_events(self) -> int:
        with self._lock:
            total_before = int(self._conn.execute("SELECT COUNT(*) FROM event_logs").fetchone()[0])
            self._prune_events_locked()
            self._conn.commit()
            total_after = int(self._conn.execute("SELECT COUNT(*) FROM event_logs").fetchone()[0])
            return max(0, total_before - total_after)

    def recent_events(self, limit: int = 200) -> list[dict[str, Any]]:
        safe_limit = max(1, min(int(limit), 2000))
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM event_logs ORDER BY id DESC LIMIT ?",
                (safe_limit,),
            ).fetchall()
        rows.reverse()
        return [_event_row_to_dict(row) for row in rows]

    def query_events(
        self,
        limit: int = 100,
        offset: int = 0,
        after_id: int | None = None,
        direction: str | None = None,
        level: str | None = None,
        call_id: int | None = None,
    ) -> list[dict[str, Any]]:
        safe_limit = max(1, min(int(limit), 1000))
        safe_offset = max(0, int(offset))
        clauses: list[str] = []
        params: list[Any] = []
        if after_id is not None:
            clauses.append("id > ?")
            params.append(int(after_id))
        if direction:
            clauses.append("direction = ?")
            params.append(direction)
        if level:
            clauses.append("level = ?")
            params.append(level)
        if call_id is not None:
            clauses.append("call_id = ?")
            params.append(int(call_id))

        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        order = "ASC" if after_id is not None else "DESC"
        sql = f"SELECT * FROM event_logs {where} ORDER BY id {order} LIMIT ? OFFSET ?"
        params.extend([safe_limit, safe_offset])
        with self._lock:
            rows = self._conn.execute(sql, params).fetchall()
        return [_event_row_to_dict(row) for row in rows]

    def create_call(self, started_at: str, door_ip: str) -> int:
        with self._lock:
            cur = self._conn.execute(
                """
                INSERT INTO call_sessions (started_at, status, door_ip)
                VALUES (?, 'RINGING', ?)
                """,
                (started_at, door_ip),
            )
            self._conn.commit()
            return int(cur.lastrowid)

    def mark_call_answered(self, call_id: int, answered_at: str) -> None:
        with self._lock:
            self._conn.execute(
                """
                UPDATE call_sessions
                SET answered_at = ?, status = 'ACTIVE'
                WHERE id = ?
                """,
                (answered_at, int(call_id)),
            )
            self._conn.commit()

    def mark_call_unlocked(self, call_id: int, unlocked_at: str, source: str) -> None:
        with self._lock:
            self._conn.execute(
                """
                UPDATE call_sessions
                SET unlocked = 1, unlocked_at = ?, unlock_source = ?
                WHERE id = ?
                """,
                (unlocked_at, source, int(call_id)),
            )
            self._conn.commit()

    def finish_call(
        self,
        call_id: int,
        ended_at: str,
        status: str,
        end_reason: str,
        video_packets: int,
        audio_packets: int,
        audio_tx_packets: int,
    ) -> None:
        with self._lock:
            self._conn.execute(
                """
                UPDATE call_sessions
                SET ended_at = ?,
                    status = ?,
                    end_reason = ?,
                    video_packets = ?,
                    audio_packets = ?,
                    audio_tx_packets = ?
                WHERE id = ?
                """,
                (
                    ended_at,
                    status,
                    end_reason,
                    max(0, int(video_packets)),
                    max(0, int(audio_packets)),
                    max(0, int(audio_tx_packets)),
                    int(call_id),
                ),
            )
            self._conn.commit()

    def _snapshots_for_call_ids_locked(self, call_ids: list[int]) -> dict[int, list[dict[str, Any]]]:
        if not call_ids:
            return {}
        placeholders = ",".join("?" for _ in call_ids)
        rows = self._conn.execute(
            f"SELECT * FROM snapshots WHERE call_id IN ({placeholders}) ORDER BY id ASC",
            call_ids,
        ).fetchall()
        grouped: dict[int, list[dict[str, Any]]] = {}
        for row in rows:
            cid = int(row["call_id"])
            grouped.setdefault(cid, []).append(_snapshot_row_to_dict(row))
        return grouped

    def list_calls(self, limit: int = 30, offset: int = 0) -> list[dict[str, Any]]:
        safe_limit = max(1, min(int(limit), 200))
        safe_offset = max(0, int(offset))
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM call_sessions ORDER BY id DESC LIMIT ? OFFSET ?",
                (safe_limit, safe_offset),
            ).fetchall()
            call_ids = [int(row["id"]) for row in rows]
            grouped = self._snapshots_for_call_ids_locked(call_ids)
        return [_call_row_to_dict(row, grouped.get(int(row["id"]), [])) for row in rows]

    def get_call(self, call_id: int) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM call_sessions WHERE id = ?",
                (int(call_id),),
            ).fetchone()
            if row is None:
                return None
            snap_rows = self._conn.execute(
                "SELECT * FROM snapshots WHERE call_id = ? ORDER BY id ASC",
                (int(call_id),),
            ).fetchall()
            event_rows = self._conn.execute(
                "SELECT * FROM event_logs WHERE call_id = ? ORDER BY id ASC",
                (int(call_id),),
            ).fetchall()
        result = _call_row_to_dict(row, [_snapshot_row_to_dict(r) for r in snap_rows])
        result["events"] = [_event_row_to_dict(r) for r in event_rows]
        return result

    def save_snapshot(
        self,
        jpeg_bytes: bytes,
        captured_at: str,
        trigger: str,
        width: int,
        height: int,
        call_id: int | None = None,
        video_packets: int = 0,
    ) -> dict[str, Any]:
        if not jpeg_bytes:
            raise ValueError("snapshot image bytes are empty")
        slug = _timestamp_slug(captured_at)
        call_tag = f"c{int(call_id)}" if call_id is not None else "manual"
        trigger_tag = _sanitize_token(trigger, "snap")
        rand_tag = secrets.token_hex(2)
        filename = f"{slug}_{call_tag}_{trigger_tag}_{rand_tag}.jpg"
        dest_path = self._safe_resolve_snapshot(filename)
        if dest_path is None:
            raise ValueError("unsafe snapshot filename")
        tmp_path = dest_path.with_suffix(".jpg.tmp")

        self.snapshots_dir.mkdir(parents=True, exist_ok=True)
        tmp_path.write_bytes(jpeg_bytes)
        os.replace(tmp_path, dest_path)

        files_to_remove: list[str] = []
        with self._lock:
            try:
                cur = self._conn.execute(
                    """
                    INSERT INTO snapshots (
                        call_id, captured_at, trigger, filename, width, height, size_bytes, video_packets
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        int(call_id) if call_id is not None else None,
                        captured_at,
                        trigger_tag,
                        filename,
                        int(width),
                        int(height),
                        len(jpeg_bytes),
                        max(0, int(video_packets)),
                    ),
                )
                snap_id = int(cur.lastrowid)
                if call_id is not None:
                    self._conn.execute(
                        """
                        UPDATE call_sessions
                        SET snapshot_count = snapshot_count + 1,
                            latest_snapshot_id = ?
                        WHERE id = ?
                        """,
                        (snap_id, int(call_id)),
                    )
                files_to_remove = self._prune_snapshots_locked()
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                self._remove_file(filename)
                raise

        for stale in files_to_remove:
            self._remove_file(stale)

        return {
            "id": snap_id,
            "call_id": int(call_id) if call_id is not None else None,
            "captured_at": captured_at,
            "trigger": trigger_tag,
            "filename": filename,
            "width": int(width),
            "height": int(height),
            "size_bytes": len(jpeg_bytes),
            "video_packets": max(0, int(video_packets)),
            "url": f"/api/snapshots/{snap_id}/image",
        }

    def _prune_snapshots_locked(self) -> list[str]:
        total = int(self._conn.execute("SELECT COUNT(*) FROM snapshots").fetchone()[0])
        excess = total - self.max_snapshots
        if excess <= 0:
            return []
        old_rows = self._conn.execute(
            "SELECT id, call_id, filename FROM snapshots ORDER BY id ASC LIMIT ?",
            (excess,),
        ).fetchall()
        removed_files: list[str] = []
        affected_calls: set[int] = set()
        for row in old_rows:
            self._conn.execute("DELETE FROM snapshots WHERE id = ?", (int(row["id"]),))
            removed_files.append(str(row["filename"]))
            if row["call_id"] is not None:
                affected_calls.add(int(row["call_id"]))
        for cid in affected_calls:
            self._refresh_call_snapshot_stats_locked(cid)
        return removed_files

    def _refresh_call_snapshot_stats_locked(self, call_id: int) -> None:
        row = self._conn.execute(
            "SELECT COUNT(*) AS cnt, MAX(id) AS latest_id FROM snapshots WHERE call_id = ?",
            (int(call_id),),
        ).fetchone()
        self._conn.execute(
            "UPDATE call_sessions SET snapshot_count = ?, latest_snapshot_id = ? WHERE id = ?",
            (int(row["cnt"]), row["latest_id"], int(call_id)),
        )

    def list_snapshots(
        self,
        limit: int = 30,
        offset: int = 0,
        call_id: int | None = None,
    ) -> list[dict[str, Any]]:
        safe_limit = max(1, min(int(limit), 200))
        safe_offset = max(0, int(offset))
        with self._lock:
            if call_id is not None:
                rows = self._conn.execute(
                    "SELECT * FROM snapshots WHERE call_id = ? ORDER BY id DESC LIMIT ? OFFSET ?",
                    (int(call_id), safe_limit, safe_offset),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM snapshots ORDER BY id DESC LIMIT ? OFFSET ?",
                    (safe_limit, safe_offset),
                ).fetchall()
        return [_snapshot_row_to_dict(row) for row in rows]

    def get_snapshot(self, snapshot_id: int) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM snapshots WHERE id = ?",
                (int(snapshot_id),),
            ).fetchone()
        return _snapshot_row_to_dict(row) if row is not None else None

    def snapshot_file_path(self, snapshot_id: int) -> Path | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT filename FROM snapshots WHERE id = ?",
                (int(snapshot_id),),
            ).fetchone()
        if row is None:
            return None
        path = self._safe_resolve_snapshot(str(row["filename"]))
        if path is None or not path.is_file():
            return None
        return path

    def delete_snapshot(self, snapshot_id: int) -> bool:
        with self._lock:
            row = self._conn.execute(
                "SELECT call_id, filename FROM snapshots WHERE id = ?",
                (int(snapshot_id),),
            ).fetchone()
            if row is None:
                return False
            self._conn.execute("DELETE FROM snapshots WHERE id = ?", (int(snapshot_id),))
            if row["call_id"] is not None:
                self._refresh_call_snapshot_stats_locked(int(row["call_id"]))
            self._conn.commit()
            filename = str(row["filename"])
        self._remove_file(filename)
        return True

    def summary(self) -> dict[str, Any]:
        with self._lock:
            call_row = self._conn.execute(
                "SELECT COUNT(*) AS cnt, MAX(started_at) AS last_call FROM call_sessions"
            ).fetchone()
            snap_row = self._conn.execute(
                "SELECT COUNT(*) AS cnt, COALESCE(SUM(size_bytes), 0) AS total_bytes FROM snapshots"
            ).fetchone()
            event_count = int(self._conn.execute("SELECT COUNT(*) FROM event_logs").fetchone()[0])

        db_size = 0
        for candidate in (
            self.db_path,
            Path(f"{self.db_path}-wal"),
            Path(f"{self.db_path}-shm"),
        ):
            if candidate.is_file():
                try:
                    db_size += candidate.stat().st_size
                except OSError:
                    pass

        return {
            "total_calls": int(call_row["cnt"]),
            "last_call": call_row["last_call"],
            "total_snapshots": int(snap_row["cnt"]),
            "snapshots_size_bytes": int(snap_row["total_bytes"]),
            "total_events": event_count,
            "db_size_bytes": db_size,
            "db_path": str(self.db_path),
            "snapshots_dir": str(self.snapshots_dir),
            "max_snapshots": self.max_snapshots,
            "max_event_logs": self.max_event_logs,
        }
