from __future__ import annotations

import os
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


def resolve_timezone(tz_name: str = "Asia/Shanghai"):
    try:
        return ZoneInfo(tz_name)
    except ZoneInfoNotFoundError:
        if tz_name in {"Asia/Shanghai", "Asia/Chongqing", "Asia/Hong_Kong", "PRC", "CST"}:
            return timezone(timedelta(hours=8), name=tz_name)
        return timezone.utc


def local_now_iso(tz_name: str = "Asia/Shanghai", timespec: str = "seconds") -> str:
    return datetime.now(resolve_timezone(tz_name)).isoformat(timespec=timespec)


def _env_int(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    return int(raw.strip())


def _env_float(name: str, default: float) -> float:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    return float(raw.strip())


@dataclass(frozen=True)
class Settings:
    device_ip: str = "172.30.2.47"
    listen_ip: str = "0.0.0.0"
    door_ip: str = "172.30.2.36"
    control_port: int = 46752
    audio_port: int = 46753
    video_port: int = 46754
    web_host: str = "127.0.0.1"
    web_port: int = 8088
    unlock_cooldown_seconds: float = 10.0
    ring_timeout_seconds: float = 30.0
    auth_required: bool = False
    unlock_idle_enabled: bool = False
    timezone_name: str = "Asia/Shanghai"
    db_path_override: Path | None = None
    snapshots_dir_override: Path | None = None
    max_snapshots: int = 500
    max_event_logs: int = 20000
    snapshot_ring_delay_seconds: float = 1.2
    snapshot_answer_delay_seconds: float = 1.0
    snapshot_wait_timeout_seconds: float = 12.0
    base_dir: Path = Path(__file__).resolve().parent.parent
    data_dir: Path = Path(__file__).resolve().parent.parent

    @property
    def profile_path(self) -> Path:
        return self.base_dir / "protocol_profile.json"

    @property
    def token_path(self) -> Path:
        return self.data_dir / ".hr6107_api_token"

    @property
    def log_path(self) -> Path:
        return self.data_dir / "hr6107_service.jsonl"

    @property
    def db_path(self) -> Path:
        return self.db_path_override or (self.data_dir / "hr6107.db")

    @property
    def snapshots_dir(self) -> Path:
        return self.snapshots_dir_override or (self.data_dir / "snapshots")

    def api_token(self) -> str:
        configured = os.getenv("HR6107_API_TOKEN")
        if configured:
            return configured
        if self.token_path.exists():
            return self.token_path.read_text(encoding="utf-8").strip()
        token = secrets.token_urlsafe(32)
        self.token_path.parent.mkdir(parents=True, exist_ok=True)
        self.token_path.write_text(token, encoding="utf-8")
        return token


def load_settings() -> Settings:
    auth_value = os.getenv("HR6107_AUTH_REQUIRED", "0").strip().lower()
    unlock_idle_value = os.getenv("HR6107_UNLOCK_IDLE_ENABLED", "0").strip().lower()
    tz_name = (os.getenv("HR6107_TIMEZONE") or os.getenv("TZ") or "Asia/Shanghai").strip()
    db_override = os.getenv("HR6107_DB_PATH", "").strip()
    snapshots_override = os.getenv("HR6107_SNAPSHOTS_DIR", "").strip()
    return Settings(
        device_ip=os.getenv("HR6107_DEVICE_IP", "172.30.2.47"),
        listen_ip=os.getenv("HR6107_LISTEN_IP", "0.0.0.0"),
        door_ip=os.getenv("HR6107_DOOR_IP", "172.30.2.36"),
        web_host=os.getenv("HR6107_WEB_HOST", "127.0.0.1"),
        web_port=_env_int("HR6107_WEB_PORT", 8088),
        data_dir=Path(os.getenv("HR6107_DATA_DIR", str(Path(__file__).resolve().parent.parent))),
        auth_required=auth_value in {"1", "true", "yes", "on"},
        unlock_idle_enabled=unlock_idle_value in {"1", "true", "yes", "on"},
        timezone_name=tz_name or "Asia/Shanghai",
        db_path_override=Path(db_override) if db_override else None,
        snapshots_dir_override=Path(snapshots_override) if snapshots_override else None,
        max_snapshots=max(1, _env_int("HR6107_MAX_SNAPSHOTS", 500)),
        max_event_logs=max(100, _env_int("HR6107_MAX_EVENT_LOGS", 20000)),
        snapshot_ring_delay_seconds=max(0.0, _env_float("HR6107_SNAPSHOT_RING_DELAY", 1.2)),
        snapshot_answer_delay_seconds=max(0.0, _env_float("HR6107_SNAPSHOT_ANSWER_DELAY", 1.0)),
        snapshot_wait_timeout_seconds=max(1.0, _env_float("HR6107_SNAPSHOT_WAIT_TIMEOUT", 12.0)),
    )
