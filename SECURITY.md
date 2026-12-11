# Security Guide

## Built-In Protections
1. **No withdrawal permissions required**: Always use a trade-only **Hyperliquid API / Agent Wallet** (`https://app.hyperliquid.xyz/API`) instead of your main wallet private key. API wallets can only place and cancel orders — they cannot withdraw funds.
2. **Never echoes secrets over HTTP**: `GET /api/state` masks `api_private_key`, `tg_api_hash`, and `tg_bot_token` (returning only boolean `*_set` indicators).
3. **Optional zero-disk-secret mode via environment variables**:
   ```bash
   export HL_API_PRIVATE_KEY="0x..."
   export TG_API_HASH="..."
   export TG_BOT_TOKEN="..."   # only if using Bot API mode
   python3 app.py
   ```
   Secrets supplied via environment variables are never written to `executor_config.json`.
4. **Owner-only file permissions (`0600`)**: On Linux/macOS, `executor_config.json`, `order_state.json`, and Telethon `.session` files are automatically locked down to `0600` (readable/writable only by your user).
5. **Localhost-only + Anti-CSRF + Anti-DNS-Rebinding**: The Web UI binds strictly to `127.0.0.1`, validates `Host` and `Origin` headers, sets strict security headers (`X-Frame-Options: DENY`, `CSP`, `nosniff`), and requires a per-session `X-CSRF-Token` on every `POST` request.
6. **Redacted logs**: Telegram Bot API URL tokens are automatically redacted (`bot<REDACTED>`) if a network exception occurs.
7. **Git safety**: `.gitignore` excludes all `*_config.json`, `order_state.json`, `*.session`, `.env`, and `*.log` files.

## User Checklist Before Going Live
- Start on **Hyperliquid Testnet** with **Dry-Run Mode** checked.
- Fund a dedicated **Hyperliquid Sub-Account** only with capital you intend to automate.
- Keep **Max Notional Cap ($)** set to a sensible upper bound.
- Use a **private Telegram channel** where only your publisher bot has permission to post.
- Never share `executor_config.json` or `*.session` files.
