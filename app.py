from __future__ import annotations

import argparse
import asyncio

from web_app import DEFAULT_HOST, DEFAULT_PORT, run_web_ui


def main() -> None:
    parser = argparse.ArgumentParser(description="Telegram -> Hyperliquid Signal Executor")
    parser.add_argument("--host", default=DEFAULT_HOST, help="Web UI bind host (default: 127.0.0.1)")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT, help="Web UI port (default: 8766)")
    parser.add_argument(
        "--auto-start",
        action="store_true",
        help="Automatically start listening to Telegram on launch using saved config",
    )
    parser.add_argument(
        "--no-browser",
        action="store_true",
        help="Do not automatically open the Web UI in your default browser on launch",
    )
    parser.add_argument(
        "--login",
        action="store_true",
        help="Run interactive CLI Telegram login instead of launching the Web UI",
    )
    args = parser.parse_args()

    if args.login:
        from login_telegram import _do_login

        asyncio.run(_do_login())
        return

    run_web_ui(
        host=args.host,
        port=args.port,
        auto_start=args.auto_start,
        open_browser=not args.no_browser,
    )


if __name__ == "__main__":
    main()
