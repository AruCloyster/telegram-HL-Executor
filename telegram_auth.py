from __future__ import annotations

import asyncio
from pathlib import Path
import threading
from typing import Any, Optional

from config_store import get_app_data_dir, restrict_permissions
from models import sanitize_session_name


class TelethonWebAuth:
    """Thread-safe 2-step Telethon login flow usable directly from the Web UI (no CLI required)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._thread: Optional[threading.Thread] = None
        self._client: Any = None
        self._phone: str = ""
        self._phone_code_hash: str = ""
        self._session_path: str = ""

    def _ensure_loop(self) -> asyncio.AbstractEventLoop:
        if self._loop is not None and self._loop.is_running():
            return self._loop
        loop = asyncio.new_event_loop()
        ready = threading.Event()

        def _runner() -> None:
            asyncio.set_event_loop(loop)
            ready.set()
            loop.run_forever()

        t = threading.Thread(target=_runner, name="TelethonAuthLoop", daemon=True)
        t.start()
        ready.wait(timeout=3.0)
        self._loop = loop
        self._thread = t
        return loop

    def _run_coro(self, coro: Any, timeout: float = 30.0) -> Any:
        loop = self._ensure_loop()
        fut = asyncio.run_coroutine_threadsafe(coro, loop)
        return fut.result(timeout=timeout)

    def _cleanup_client(self) -> None:
        if self._client is not None:
            try:
                self._run_coro(self._client.disconnect(), timeout=5.0)
            except Exception:
                pass
            self._client = None
        self._phone = ""
        self._phone_code_hash = ""

    def session_exists(self, session_name: str) -> bool:
        name = sanitize_session_name(session_name)
        return (get_app_data_dir() / f"{name}.session").is_file()

    def send_code(
        self, api_id_str: str, api_hash: str, phone: str, session_name: str
    ) -> dict[str, Any]:
        try:
            from telethon import TelegramClient  # type: ignore
        except ImportError:
            return {"ok": False, "error": "Telethon is not installed. Run: pip install telethon"}

        if not api_id_str or not api_hash or not phone:
            return {"ok": False, "error": "API ID, API Hash, and Phone Number (+countrycode...) are required."}

        try:
            api_id = int(api_id_str)
        except ValueError:
            return {"ok": False, "error": "Telegram API ID must be a number."}

        with self._lock:
            self._cleanup_client()
            clean_name = sanitize_session_name(session_name)
            session_path = str(get_app_data_dir() / clean_name)

            async def _step1() -> dict[str, Any]:
                client = TelegramClient(session_path, api_id, api_hash)
                await client.connect()
                restrict_permissions(Path(f"{session_path}.session"))
                if await client.is_user_authorized():
                    me = await client.get_me()
                    await client.disconnect()
                    return {
                        "ok": True,
                        "already_authorized": True,
                        "user": getattr(me, "username", None) or str(me.id),
                    }
                sent = await client.send_code_request(phone)
                self._client = client
                self._phone = phone
                self._phone_code_hash = sent.phone_code_hash
                self._session_path = session_path
                return {"ok": True, "already_authorized": False}

            try:
                return self._run_coro(_step1(), timeout=25.0)
            except Exception as exc:
                self._cleanup_client()
                return {"ok": False, "error": str(exc)}

    def verify_code(self, code: str, password: str = "") -> dict[str, Any]:
        try:
            from telethon.errors import SessionPasswordNeededError  # type: ignore
        except ImportError:
            return {"ok": False, "error": "Telethon is not installed."}

        code_clean = code.strip()
        if not code_clean and not password:
            return {"ok": False, "error": "Enter the login code sent by Telegram."}

        with self._lock:
            if self._client is None:
                return {"ok": False, "error": "No pending login session. Click 'Send Login Code' first."}

            async def _step2() -> dict[str, Any]:
                try:
                    if code_clean:
                        await self._client.sign_in(
                            phone=self._phone,
                            code=code_clean,
                            phone_code_hash=self._phone_code_hash,
                        )
                    elif password:
                        await self._client.sign_in(password=password)
                except SessionPasswordNeededError:
                    if not password:
                        return {
                            "ok": False,
                            "needs_password": True,
                            "error": "2FA password required — enter your Telegram cloud password and click Verify again.",
                        }
                    await self._client.sign_in(password=password)

                me = await self._client.get_me()
                restrict_permissions(Path(f"{self._session_path}.session"))
                await self._client.disconnect()
                self._client = None
                self._phone = ""
                self._phone_code_hash = ""
                return {
                    "ok": True,
                    "user": getattr(me, "username", None) or str(me.id),
                }

            try:
                return self._run_coro(_step2(), timeout=25.0)
            except Exception as exc:
                return {"ok": False, "error": str(exc)}

    def shutdown(self) -> None:
        with self._lock:
            self._cleanup_client()
            if self._loop is not None and self._loop.is_running():
                self._loop.call_soon_threadsafe(self._loop.stop)
            self._loop = None
            self._thread = None
