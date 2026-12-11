from __future__ import annotations

import asyncio
from pathlib import Path

from config_store import get_app_data_dir, load_config, restrict_permissions, save_config
from models import ExecutorConfig


async def _do_login() -> None:
    try:
        from telethon import TelegramClient  # type: ignore
    except ImportError:
        print("Telethon is not installed. Run: pip install -r requirements.txt")
        return

    cfg = load_config()
    print("=== One-Time Telegram Session Login (Telethon) ===")
    print("Get your API ID and API Hash from https://my.telegram.org -> API development tools\n")

    api_id_str = cfg.tg_api_id or input("Telegram API ID: ").strip()
    api_hash = cfg.tg_api_hash or input("Telegram API Hash: ").strip()
    session_name = cfg.tg_session_name or "hl_telegram_session"
    channel = cfg.tg_channel or input("Signal Channel (@username or -100... ID, optional): ").strip()

    api_id = int(api_id_str)
    session_path = str(get_app_data_dir() / session_name)

    client = TelegramClient(session_path, api_id, api_hash)
    await client.start()
    restrict_permissions(Path(f"{session_path}.session"))
    me = await client.get_me()
    print(f"\nLogged in successfully as: {getattr(me, 'username', None) or me.id}")
    print(f"Session saved at: {session_path}.session (permissions set to 0600 — NEVER share this file!)")

    updated = ExecutorConfig.from_dict(
        {
            **cfg.to_dict(),
            "telegram_mode": "telethon",
            "tg_api_id": str(api_id),
            "tg_api_hash": api_hash,
            "tg_channel": channel,
            "tg_session_name": session_name,
        }
    )
    save_config(updated)
    print("Saved Telegram settings into executor_config.json.")

    if channel:
        try:
            target = int(channel) if channel.lstrip("-").isdigit() else channel
            ent = await client.get_entity(target)
            print(f"Verified access to channel: {getattr(ent, 'title', ent)}")
        except Exception as exc:
            print(f"Note: could not resolve channel '{channel}' yet ({exc}). You can update it in the Web UI.")

    await client.disconnect()


if __name__ == "__main__":
    asyncio.run(_do_login())
