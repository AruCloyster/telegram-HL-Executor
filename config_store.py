from __future__ import annotations

import json
import os
import sys
from pathlib import Path

from models import ExecutorConfig, TrackedTicket

APP_DIR_NAME = "TelegramHLExecutor"
CONFIG_FILENAME = "executor_config.json"
STATE_FILENAME = "order_state.json"
LOG_FILENAME = "hl_executor.log"

ENV_HL_PRIVATE_KEY = "HL_API_PRIVATE_KEY"
ENV_TG_API_HASH = "TG_API_HASH"
ENV_TG_BOT_TOKEN = "TG_BOT_TOKEN"


def _is_writable_dir(path: Path) -> bool:
    try:
        path.mkdir(parents=True, exist_ok=True)
        probe = path / ".write_probe"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink(missing_ok=True)
        return True
    except OSError:
        return False


def restrict_permissions(path: Path) -> None:
    """Enforce owner-only (0600) permissions on POSIX systems."""
    if os.name == "posix" and path.exists():
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass


def _write_private_bytes(path: Path, raw: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    if os.name == "posix":
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            os.write(fd, raw)
        finally:
            os.close(fd)
    else:
        tmp.write_bytes(raw)
    tmp.replace(path)
    restrict_permissions(path)


def get_app_data_dir() -> Path:
    if getattr(sys, "frozen", False):
        base_dir = Path(sys.executable).resolve().parent
    else:
        base_dir = Path(__file__).resolve().parent
    if _is_writable_dir(base_dir):
        return base_dir

    if os.name == "nt":
        root = Path(os.environ.get("APPDATA", str(Path.home())))
    else:
        root = Path(os.environ.get("XDG_CONFIG_HOME", str(Path.home() / ".config")))
    fallback = root / APP_DIR_NAME
    fallback.mkdir(parents=True, exist_ok=True)
    return fallback


def get_config_path() -> Path:
    return get_app_data_dir() / CONFIG_FILENAME


def get_state_path() -> Path:
    return get_app_data_dir() / STATE_FILENAME


def get_log_path() -> Path:
    return get_app_data_dir() / LOG_FILENAME


def env_secrets() -> dict[str, str]:
    return {
        "api_private_key": os.environ.get(ENV_HL_PRIVATE_KEY, "").strip(),
        "tg_api_hash": os.environ.get(ENV_TG_API_HASH, "").strip(),
        "tg_bot_token": os.environ.get(ENV_TG_BOT_TOKEN, "").strip(),
    }


def load_config(path: Path | None = None) -> ExecutorConfig:
    cfg_path = path or get_config_path()
    data: dict = {}
    if cfg_path.exists():
        with cfg_path.open("r", encoding="utf-8") as f:
            data = json.load(f)
    for field_name, val in env_secrets().items():
        if val:
            data[field_name] = val
    return ExecutorConfig.from_dict(data)


def save_config(config: ExecutorConfig, path: Path | None = None) -> Path:
    cfg_path = path or get_config_path()
    payload = config.to_dict()
    # Never write environment-supplied secrets to disk
    for field_name, env_val in env_secrets().items():
        if env_val and payload.get(field_name) == env_val:
            payload[field_name] = ""
    _write_private_bytes(cfg_path, json.dumps(payload, indent=2).encode("utf-8"))
    return cfg_path


def load_tracked_state(path: Path | None = None) -> dict[int, TrackedTicket]:
    st_path = path or get_state_path()
    if not st_path.exists():
        return {}
    try:
        with st_path.open("r", encoding="utf-8") as f:
            raw = json.load(f)
        out: dict[int, TrackedTicket] = {}
        for item in raw.get("tickets", []):
            tk = TrackedTicket.from_dict(item)
            out[tk.mt5_ticket] = tk
        return out
    except Exception:
        return {}


def save_tracked_state(tickets: dict[int, TrackedTicket], path: Path | None = None) -> None:
    st_path = path or get_state_path()
    raw = json.dumps({"tickets": [t.to_dict() for t in tickets.values()]}, indent=2).encode("utf-8")
    _write_private_bytes(st_path, raw)
