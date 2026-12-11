# Telegram → Hyperliquid Auto-Executor

Reads Clean-Format (`KEY=VALUE`) signals from a Telegram channel, translates MT5 lot sizes into real Hyperliquid base/notional sizes (with per-user **Size Multiplier** and optional **Equity Ratio** scaling), and executes them on [Hyperliquid](https://app.hyperliquid.xyz/trade) (Testnet or Mainnet) — including HIP-3 perps like **`GOLD-USDC` (`xyz:GOLD`)**.

## Safety First
- **Starts in Dry-Run + Testnet mode by default** — nothing touches real funds until you explicitly test and disable Dry-Run.
- Use a trade-only **Hyperliquid API / Agent Wallet** (`https://app.hyperliquid.xyz/API`) — it can place/cancel trades and **cannot withdraw funds**.
- See [SECURITY.md](SECURITY.md) for CSRF protection, secret masking, `0600` permissions, and optional environment-variable key loading.

## Lot → Hyperliquid Notional Translation
```text
HL Coin Size = MT5 Lots × MT5 Contract Size × Effective Multiplier
Notional USD = HL Coin Size × Entry Price
```
- When **Auto-scale by Equity Ratio** is checked (and the signal includes `EQUITY`):
  `Effective Multiplier = (HL Account Equity ÷ Signal EQUITY) × Size Multiplier`
- Prices automatically follow Hyperliquid perp tick rules (max 5 sig-figs and `6 - szDecimals` decimals).

---

## Option A — Windows Quick Start (No Terminal Needed)
### 1. Standalone `.exe` (Easiest for End Users)
- Download `TelegramHLExecutor.exe` from **GitHub Releases / Actions** (or build it yourself on Windows by double-clicking **`build_windows_exe.bat`**).
- Double-click **`TelegramHLExecutor.exe`** — your browser automatically opens **`http://127.0.0.1:8766`**.
- Under **3. Telegram Signal Reader**, enter your `API ID`, `API Hash` (from https://my.telegram.org), and phone number → click **Send Login Code** → enter the code from Telegram → **Verify & Sign In** (no command line required!).

### 2. Run from Source on Windows
- Install Python 3.11+ from https://www.python.org/downloads/windows/ (check *"Add python.exe to PATH"*).
- Double-click **`run_windows.bat`** — it automatically creates `.venv`, installs dependencies, starts the app, and opens `http://127.0.0.1:8766`.

---

## Option B — Linux / macOS Quick Start
```bash
cd telegram-hl-executor
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/python app.py
```
Your browser opens **`http://127.0.0.1:8766`** (pass `--no-browser` on headless servers, `--auto-start` to start listening immediately, or `--login` for CLI Telegram login).

---

## Building the Windows `.exe` Automatically on GitHub
This repo includes `.github/workflows/build-windows.yml`. Pushing a git tag (e.g. `v1.0.0`) or triggering the workflow manually in GitHub **Actions** automatically runs the unit tests on `windows-latest` and outputs a ready-to-download **`TelegramHLExecutor.exe`** artifact.

---

## Disclaimer & Risk Warning
- **Not Financial Advice**: This software is provided strictly for educational and automation purposes. Nothing in this repository constitutes financial, investment, or trading advice.
- **High Risk of Loss**: Leveraged perpetual futures trading carries a substantial risk of rapid financial loss, including total loss of deposited margin. Bugs, network latency, slippage, exchange downtime, or misconfigured contract sizes / multipliers can result in unintended orders or losses.
- **No Warranty / No Liability**: Licensed under the [MIT License](LICENSE). The software is provided **"AS IS"**, without warranty of any kind. You are solely responsible for auditing the code, verifying all symbol mappings and risk limits in **Dry-Run** mode, complying with applicable laws and exchange/Telegram terms of service, and managing your own capital.
- **No Affiliation**: This project is independent open-source software and is not affiliated with, endorsed by, or officially connected to Hyperliquid, MetaQuotes/MetaTrader, or Telegram.

## License
Released under the [MIT License](LICENSE).
