from __future__ import annotations

import asyncio
import re
import threading
import time
from pathlib import Path
from typing import Callable, Optional

import requests

from config_store import get_app_data_dir, restrict_permissions
from models import ExecutorConfig

_TOKEN_URL_RE = re.compile(r"/bot[^/\s]+/")


def _redact_token(text: str) -> str:
    return _TOKEN_URL_RE.sub("/bot<REDACTED>/", str(text))


class TelegramSignalListener:
    """Reads live Telegram channel/group messages via Telethon (recommended) or Bot API."""

    def __init__(
        self,
        on_message: Callable[[str, str], None],
        log_fn: Callable[[str], None],
        status_fn: Callable[[str, str], None],
        on_stopped_fn: Callable[[], None],
    ):
        self._on_message = on_message
        self._log = log_fn
        self._status = status_fn
        self._on_stopped = on_stopped_fn

        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._cfg = ExecutorConfig()
        self._loop: Optional[asyncio.AbstractEventLoop] = None

    @property
    def is_running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def start(self, cfg: ExecutorConfig) -> bool:
        if self.is_running:
            return False
        self._cfg = cfg
        self._stop_event.clear()
        target = self._run_telethon if cfg.telegram_mode == "telethon" else self._run_bot_api
        self._thread = threading.Thread(target=target, name="TelegramListener", daemon=True)
        self._thread.start()
        return True

    def stop(self) -> None:
        self._stop_event.set()
        loop = self._loop
        if loop is not None and loop.is_running():
            try:
                loop.call_soon_threadsafe(lambda: None)
            except Exception:
                pass

    def join(self, timeout: float = 5.0) -> None:
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=timeout)

    # --- Mode 1: Telethon User Client (reads bot-posted channel signals!) ---

    def _resolve_channel_target(self, raw: str) -> int | str:
        s = raw.strip()
        try:
            return int(s)
        except ValueError:
            return s

    def _run_telethon(self) -> None:
        cfg = self._cfg
        try:
            from telethon import TelegramClient, events  # type: ignore
        except ImportError:
            self._log("Telethon is not installed. Run: pip install telethon")
            self._on_stopped()
            return

        if not cfg.tg_api_id or not cfg.tg_api_hash or not cfg.tg_channel:
            self._log("Telethon requires API ID, API Hash, and Channel ID/Username.")
            self._on_stopped()
            return

        try:
            api_id = int(cfg.tg_api_id)
        except ValueError:
            self._log("Telegram API ID must be a number (get one from https://my.telegram.org).")
            self._on_stopped()
            return

        session_path = str(get_app_data_dir() / cfg.tg_session_name)
        channel_target = self._resolve_channel_target(cfg.tg_channel)

        loop = asyncio.new_event_loop()
        self._loop = loop
        asyncio.set_event_loop(loop)

        async def _runner() -> None:
            client = TelegramClient(session_path, api_id, cfg.tg_api_hash)
            self._status("Connecting to Telegram (Telethon)...", "#f59e0b")
            await client.connect()
            restrict_permissions(Path(f"{session_path}.session"))
            if not await client.is_user_authorized():
                self._log(
                    f"Telegram session '{session_path}.session' is not logged in yet! "
                    "Run `python3 login_telegram.py` once in your terminal to sign in."
                )
                await client.disconnect()
                return

            entity = await client.get_entity(channel_target)
            title = getattr(entity, "title", None) or getattr(entity, "username", str(channel_target))
            self._log(f"Connected to Telegram channel: {title} (Telethon)")
            self._status("Listening (Telethon)", "#22c55e")

            @client.on(events.NewMessage(chats=entity))
            async def _handler(event) -> None:
                text = event.raw_text or ""
                msg_key = f"tg:{event.chat_id}:{event.id}"
                try:
                    self._on_message(text, msg_key)
                except Exception as exc:
                    self._log(f"Error processing signal {msg_key}: {exc}")

            while not self._stop_event.is_set():
                if not client.is_connected():
                    self._status("Reconnecting Telegram...", "#f59e0b")
                    try:
                        await client.connect()
                        self._status("Listening (Telethon)", "#22c55e")
                    except Exception as exc:
                        self._log(f"Telegram reconnect error: {exc}")
                await asyncio.sleep(0.5)

            await client.disconnect()
            self._log("Disconnected from Telegram (Telethon).")

        try:
            loop.run_until_complete(_runner())
        except Exception as exc:
            self._log(f"Telethon listener error: {exc}")
        finally:
            try:
                loop.close()
            except Exception:
                pass
            self._loop = None
            self._on_stopped()

    # --- Mode 2: Telegram Bot API Long-Polling ---

    def _run_bot_api(self) -> None:
        cfg = self._cfg
        token = cfg.tg_bot_token.strip()
        allowed_chat = cfg.tg_channel.strip()
        if not token:
            self._log("Telegram Bot Token is required for Bot API mode.")
            self._on_stopped()
            return

        session = requests.Session()
        base_url = f"https://api.telegram.org/bot{token}/getUpdates"
        offset: Optional[int] = None

        try:
            self._status("Connecting to Telegram (Bot API)...", "#f59e0b")
            # Flush old backlog so pre-existing signals are NOT executed on startup
            init_resp = session.get(base_url, params={"timeout": 0, "limit": 100}, timeout=10)
            init_data = init_resp.json()
            if not init_resp.ok or not init_data.get("ok"):
                self._log(f"Telegram Bot API error: {init_data.get('description', init_resp.text)}")
                return
            updates = init_data.get("result", [])
            if updates:
                offset = int(updates[-1]["update_id"]) + 1
            self._log(
                f"Connected via Telegram Bot API (skipped {len(updates)} historical update(s)). "
                "Note: Telegram Bot API cannot receive posts made by another bot — use Telethon "
                "mode when reading from a bot-published signal channel."
            )
            self._status("Listening (Bot API)", "#22c55e")

            while not self._stop_event.is_set():
                try:
                    params = {"timeout": 15, "allowed_updates": '["message","channel_post"]'}
                    if offset is not None:
                        params["offset"] = offset
                    resp = session.get(base_url, params=params, timeout=22)
                    data = resp.json()
                    if not resp.ok or not data.get("ok"):
                        self._log(f"Bot API poll error: {data.get('description', resp.text)}")
                        self._stop_event.wait(3.0)
                        continue
                    for upd in data.get("result", []):
                        offset = int(upd["update_id"]) + 1
                        msg = upd.get("channel_post") or upd.get("message")
                        if not isinstance(msg, dict):
                            continue
                        chat = msg.get("chat", {})
                        chat_id_str = str(chat.get("id", ""))
                        chat_user = f"@{chat['username']}" if chat.get("username") else ""
                        if allowed_chat and allowed_chat not in (chat_id_str, chat_user, chat.get("username", "")):
                            continue
                        text = msg.get("text") or msg.get("caption") or ""
                        if text:
                            msg_key = f"bot:{chat_id_str}:{msg.get('message_id')}"
                            self._on_message(text, msg_key)
                except requests.RequestException as exc:
                    self._log(f"Bot API network error: {_redact_token(str(exc))} — retrying...")
                    self._stop_event.wait(3.0)
        except Exception as exc:
            self._log(f"Bot API listener error: {exc}")
        finally:
            session.close()
            self._log("Disconnected from Telegram (Bot API).")
            self._on_stopped()
