from __future__ import annotations

from collections import deque
from datetime import datetime
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path
import secrets
import threading
from typing import Any, Optional
from urllib.parse import parse_qs, urlparse
import webbrowser

from config_store import env_secrets, get_log_path, load_config, restrict_permissions, save_config
from executor_engine import ExecutionEngine
from hl_client import HyperliquidClient
from models import ExecutorConfig
from telegram_auth import TelethonWebAuth
from telegram_listener import TelegramSignalListener

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8766
MAX_LOG_ENTRIES = 1000


def _setup_file_logger() -> logging.Logger:
    logger = logging.getLogger("telegram_hl_executor")
    if logger.handlers:
        return logger
    logger.setLevel(logging.INFO)
    try:
        log_path = get_log_path()
        handler = RotatingFileHandler(
            log_path, maxBytes=2 * 1024 * 1024, backupCount=3, encoding="utf-8"
        )
        handler.setFormatter(logging.Formatter("%(asctime)s | %(message)s", "%Y-%m-%d %H:%M:%S"))
        logger.addHandler(handler)
        restrict_permissions(log_path)
    except OSError:
        pass
    return logger


class ExecutorController:
    def __init__(
        self,
        hl_client: Optional[HyperliquidClient] = None,
        config_path: Optional[Path] = None,
        state_path: Optional[Path] = None,
    ):
        self._file_logger = _setup_file_logger()
        self._config_path = config_path
        self._lock = threading.Lock()
        self._state = "stopped"
        self._status_text = "Stopped"
        self._status_color = "#ef4444"
        self._log_seq = 0
        self._logs: deque[tuple[int, str]] = deque(maxlen=MAX_LOG_ENTRIES)

        try:
            self._config = load_config(self._config_path)
        except Exception as exc:
            self._config = ExecutorConfig()
            self.add_log(f"Could not load saved config: {exc}")

        self._hl = hl_client or HyperliquidClient(log_fn=self.add_log)
        self._engine = ExecutionEngine(self._hl, log_fn=self.add_log, state_path=state_path)
        self._engine.configure(self._config)
        self._tg_auth = TelethonWebAuth()
        self._listener = TelegramSignalListener(
            on_message=self._on_telegram_message,
            log_fn=self.add_log,
            status_fn=self._set_status,
            on_stopped_fn=self._on_listener_stopped,
        )

    def add_log(self, message: str) -> None:
        ts = datetime.now().strftime("%H:%M:%S")
        line = f"[{ts}] {message}"
        self._file_logger.info(message)
        with self._lock:
            self._log_seq += 1
            self._logs.append((self._log_seq, line))

    def clear_logs(self) -> None:
        with self._lock:
            self._logs.clear()

    def _set_status(self, text: str, color: str) -> None:
        with self._lock:
            self._status_text = text
            self._status_color = color

    def _on_listener_stopped(self) -> None:
        with self._lock:
            self._state = "stopped"
            self._status_text = "Stopped"
            self._status_color = "#ef4444"

    def _on_telegram_message(self, text: str, msg_key: str) -> None:
        self._engine.process_raw_message(text, message_key=msg_key)

    @staticmethod
    def _redacted_config_dict(cfg: ExecutorConfig) -> dict[str, Any]:
        cfg_dict = cfg.to_dict()
        envs = env_secrets()
        for secret_field in ("api_private_key", "tg_api_hash", "tg_bot_token"):
            cfg_dict[f"{secret_field}_set"] = bool(cfg_dict.get(secret_field))
            cfg_dict[f"{secret_field}_from_env"] = bool(envs.get(secret_field))
            cfg_dict[secret_field] = ""
        return cfg_dict

    def get_snapshot(self, since_seq: int = 0) -> dict[str, Any]:
        with self._lock:
            state = self._state
            status_text = self._status_text
            status_color = self._status_color
            cfg_dict = self._redacted_config_dict(self._config)
            latest_seq = self._log_seq
            new_logs = [line for seq, line in self._logs if seq > since_seq]

        return {
            "state": state,
            "status_text": status_text,
            "status_color": status_color,
            "config": cfg_dict,
            "tg_session_exists": self._tg_auth.session_exists(self._config.tg_session_name),
            "stats": self._engine.get_stats(),
            "log_seq": latest_seq,
            "logs": new_logs,
        }

    def _parse_config(self, data: dict[str, Any]) -> ExecutorConfig:
        merged = dict(self._config.to_dict())
        secret_fields = ("api_private_key", "tg_api_hash", "tg_bot_token")
        for k, v in data.items():
            # Preserve existing saved secrets if the UI submits blank password fields
            if k in secret_fields and not str(v or "").strip() and not data.get(f"clear_{k}"):
                continue
            merged[k] = v
        for sf in secret_fields:
            if data.get(f"clear_{sf}"):
                merged[sf] = ""
        for sf, env_val in env_secrets().items():
            if env_val:
                merged[sf] = env_val
        cfg = ExecutorConfig.from_dict(merged)
        if cfg.size_multiplier <= 0:
            raise ValueError("Size multiplier must be > 0.")
        if cfg.min_notional_usd < 1.0:
            raise ValueError("Min notional must be >= $1.")
        return cfg

    def update_config(self, data: dict[str, Any], persist: bool = True) -> dict[str, Any]:
        cfg = self._parse_config(data)
        with self._lock:
            self._config = cfg
        self._engine.configure(cfg)
        if persist:
            path = save_config(cfg, self._config_path)
            self.add_log(f"Saved configuration to {path}")
        return {"ok": True, "config": self._redacted_config_dict(cfg)}

    def start(self, data: Optional[dict[str, Any]] = None) -> dict[str, Any]:
        with self._lock:
            if self._state != "stopped":
                return {"ok": False, "error": f"Listener is currently {self._state}."}
            base = data if data is not None else self._config.to_dict()

        cfg = self._parse_config(base)
        if not cfg.dry_run and not cfg.api_private_key:
            raise ValueError("API / Agent Wallet Private Key is required when Dry-Run is OFF.")

        with self._lock:
            self._config = cfg
        self._engine.configure(cfg)
        try:
            save_config(cfg, self._config_path)
        except Exception as exc:
            self.add_log(f"Warning: could not save config: {exc}")

        if self._listener.start(cfg):
            with self._lock:
                self._state = "running"
                self._status_text = "Starting..."
                self._status_color = "#f59e0b"
            if not cfg.dry_run:
                threading.Thread(target=self._engine.reconcile_with_live_hl, daemon=True).start()
            return {"ok": True}
        return {"ok": False, "error": "Listener thread is still active."}

    def stop(self) -> dict[str, Any]:
        with self._lock:
            if self._state != "running":
                return {"ok": True}
            self._state = "stopping"
            self._status_text = "Stopping..."
            self._status_color = "#f59e0b"
        self.add_log("Stopping Telegram listener...")
        self._listener.stop()
        return {"ok": True}

    def test_hyperliquid(self, data: Optional[dict[str, Any]] = None) -> dict[str, Any]:
        cfg = self._parse_config(data if data is not None else self._config.to_dict())
        res = self._hl.test_connection(cfg)
        if res.get("ok"):
            eq = res.get("equity")
            eq_str = f"${eq:,.2f}" if isinstance(eq, (int, float)) else "n/a"
            self.add_log(
                f"Hyperliquid {cfg.network.upper()} OK ({res.get('assets_count')} perps, "
                f"equity={eq_str}, positions={res.get('open_positions')}, open_orders={res.get('open_orders')})."
            )
        else:
            self.add_log(f"Hyperliquid test failed: {res.get('error')}")
        return res

    def simulate_signal(self, raw_text: str, data: Optional[dict[str, Any]] = None) -> dict[str, Any]:
        if data:
            self.update_config(data, persist=False)
        return self._engine.process_raw_message(raw_text, message_key=None)

    def tg_send_code(self, body: dict[str, Any]) -> dict[str, Any]:
        cfg_data = body.get("config")
        if isinstance(cfg_data, dict):
            self.update_config(cfg_data, persist=True)
        cfg = self._config
        phone = str(body.get("phone", "")).strip()
        res = self._tg_auth.send_code(cfg.tg_api_id, cfg.tg_api_hash, phone, cfg.tg_session_name)
        if res.get("ok"):
            if res.get("already_authorized"):
                self.add_log(f"Telegram session already signed in as {res.get('user')}.")
            else:
                self.add_log("Telegram login code sent — check your Telegram app.")
        else:
            self.add_log(f"Telegram login error: {res.get('error')}")
        return res

    def tg_verify_code(self, body: dict[str, Any]) -> dict[str, Any]:
        code = str(body.get("code", "")).strip()
        password = str(body.get("password", ""))
        res = self._tg_auth.verify_code(code, password=password)
        if res.get("ok"):
            self.add_log(f"Telegram login complete! Signed in as {res.get('user')}.")
        else:
            self.add_log(f"Telegram verify: {res.get('error')}")
        return res

    def clear_tracked(self) -> dict[str, Any]:
        self._engine.clear_tracked()
        return {"ok": True}

    def shutdown(self) -> None:
        self._listener.stop()
        self._listener.join(timeout=3.0)
        self._tg_auth.shutdown()


INDEX_HTML = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Telegram → Hyperliquid Signal Executor</title>
<style>
  :root {
    --bg: #0b1120;
    --card: #162033;
    --border: #2a3954;
    --text: #f1f5f9;
    --muted: #94a3b8;
    --accent: #2dd4bf;
    --green: #22c55e;
    --red: #ef4444;
    --amber: #f59e0b;
    --input-bg: #0a101d;
  }
  * { box-sizing: border-box; }
  body {
    margin: 0; font-family: system-ui, -apple-system, Segoe UI, Roboto, sans-serif;
    background: var(--bg); color: var(--text); line-height: 1.45;
  }
  .wrap { max-width: 960px; margin: 20px auto; padding: 0 16px 40px; }
  header { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 12px; margin-bottom: 14px; }
  h1 { margin: 0; font-size: 1.32rem; }
  .badges { display: flex; gap: 8px; flex-wrap: wrap; align-items: center; }
  .pill { padding: 5px 12px; border-radius: 999px; font-weight: 700; font-size: 0.82rem; border: 1px solid var(--border); background: #131d31; }
  .pill.live { background: #3b0d14; border-color: #dc2626; color: #fca5a5; }
  .pill.dry { background: #1c2a1b; border-color: #16a34a; color: #86efac; }
  .metrics { display: grid; grid-template-columns: repeat(auto-fit, minmax(150px, 1fr)); gap: 10px; margin-bottom: 14px; }
  .metric { background: var(--card); border: 1px solid var(--border); border-radius: 10px; padding: 10px 12px; }
  .metric-label { font-size: 0.72rem; color: var(--muted); text-transform: uppercase; letter-spacing: 0.05em; }
  .metric-val { font-size: 1.05rem; font-weight: 700; margin-top: 2px; }
  .card { background: var(--card); border: 1px solid var(--border); border-radius: 12px; padding: 16px; margin-bottom: 14px; }
  .card h2 { margin: 0 0 12px; font-size: 0.88rem; text-transform: uppercase; letter-spacing: 0.05em; color: var(--accent); }
  .grid { display: grid; grid-template-columns: 185px 1fr auto; gap: 10px; align-items: center; }
  .grid label { font-size: 0.88rem; color: #cbd5e1; }
  .span2 { grid-column: span 2; }
  input[type="text"], input[type="password"], input[type="number"], select, textarea {
    width: 100%; padding: 8px 10px; border-radius: 7px; border: 1px solid var(--border);
    background: var(--input-bg); color: var(--text); font-size: 0.9rem; font-family: inherit;
  }
  textarea { font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; font-size: 0.84rem; resize: vertical; }
  input:focus, select:focus, textarea:focus { outline: 2px solid var(--accent); border-color: transparent; }
  .row { display: flex; flex-wrap: wrap; gap: 14px; align-items: center; }
  .row label { display: flex; align-items: center; gap: 7px; font-size: 0.89rem; cursor: pointer; }
  .row input[type="number"] { width: 96px; }
  input[type="checkbox"] { width: 16px; height: 16px; accent-color: var(--accent); }
  table { width: 100%; border-collapse: collapse; margin-top: 10px; font-size: 0.88rem; }
  th, td { border-bottom: 1px solid var(--border); padding: 6px; text-align: left; }
  th { color: var(--muted); font-size: 0.78rem; text-transform: uppercase; }
  .controls { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; }
  button {
    padding: 8px 14px; border-radius: 8px; border: 1px solid var(--border);
    background: #24334d; color: var(--text); font-weight: 600; font-size: 0.88rem; cursor: pointer;
  }
  button:hover:not(:disabled) { background: #314568; }
  button:disabled { opacity: 0.45; cursor: not-allowed; }
  button.primary { background: #0d9488; border-color: #0d9488; color: #fff; }
  button.primary:hover:not(:disabled) { background: #0f766e; }
  button.danger { background: #dc2626; border-color: #dc2626; color: #fff; }
  button.small { padding: 5px 10px; font-size: 0.8rem; }
  .toast { margin-left: auto; font-size: 0.85rem; }
  .hint { font-size: 0.8rem; color: var(--muted); margin-top: 6px; }
  .log-box {
    background: #060b16; border: 1px solid var(--border); border-radius: 8px;
    padding: 10px 12px; height: 260px; overflow-y: auto;
    font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
    font-size: 0.82rem; white-space: pre-wrap; word-break: break-word; color: #dbeafe;
  }
  .hidden { display: none; }
  @media (max-width: 680px) { .grid { grid-template-columns: 1fr; } .span2 { grid-column: auto; } }
</style>
</head>
<body>
<div class="wrap">
  <header>
    <h1>Telegram → Hyperliquid Auto-Executor</h1>
    <div class="badges">
      <div id="modeBadge" class="pill dry">DRY-RUN (TESTNET)</div>
      <div id="statusPill" class="pill">Stopped</div>
    </div>
  </header>

  <div class="metrics">
    <div class="metric"><div class="metric-label">HL Network</div><div id="mNet" class="metric-val">TESTNET</div></div>
    <div class="metric"><div class="metric-label">Size Multiplier</div><div id="mMult" class="metric-val">1.0x</div></div>
    <div class="metric"><div class="metric-label">Tracked Tickets</div><div id="mTracked" class="metric-val">0</div></div>
    <div class="metric"><div class="metric-label">Signals Read</div><div id="mSignals" class="metric-val">0</div></div>
    <div class="metric"><div class="metric-label">Orders Sent</div><div id="mOrders" class="metric-val">0</div></div>
  </div>

  <div class="card">
    <h2>1. Hyperliquid Connection &amp; Safety</h2>
    <div class="grid">
      <label for="network">Network &amp; Mode</label>
      <div class="row span2">
        <select id="network" style="width:170px;">
          <option value="testnet">Hyperliquid Testnet</option>
          <option value="mainnet">Hyperliquid Mainnet</option>
        </select>
        <label><input id="dry_run" type="checkbox" checked> Dry-Run Mode (simulate without placing real orders)</label>
      </div>

      <label for="account_address">Main Wallet / Sub-Account Address</label>
      <input id="account_address" class="span2" type="text" placeholder="0x... (your MAIN HL wallet address from top-right of Hyperliquid — NOT the API wallet address)">

      <label for="api_private_key">API / Agent Private Key</label>
      <input id="api_private_key" type="password" autocomplete="off" placeholder="0x... (create a trade-only API Wallet in Hyperliquid Settings)">
      <button type="button" id="toggleKeyBtn">Show</button>

      <label>Execution Params</label>
      <div class="row span2">
        <label>Default Leverage: <input id="default_leverage" type="number" min="1" max="100" value="5">x</label>
        <label>Slippage (%): <input id="slippage_pct" type="number" step="0.05" min="0.05" max="10" value="0.5"></label>
        <label><input id="cross_margin" type="checkbox" checked> Cross Margin</label>
      </div>
    </div>
  </div>

  <div class="card">
    <h2>2. Lot → Notional Translation &amp; Size Multiplier</h2>
    <div class="row" style="margin-bottom:10px;">
      <label><b>Size Multiplier:</b> <input id="size_multiplier" type="number" step="0.05" min="0.0001" value="1.0">x</label>
      <label>Min Notional ($): <input id="min_notional_usd" type="number" step="0.5" min="1" value="10.5"></label>
      <label>Max Notional Cap ($): <input id="max_notional_usd" type="number" step="50" min="0" value="5000"></label>
      <label>Fallback Notional ($): <input id="fallback_notional_usd" type="number" step="10" min="0" value="0"></label>
    </div>
    <div class="row">
      <label><input id="scale_by_equity" type="checkbox"> Auto-scale by Equity Ratio (HL Equity ÷ Signal EQUITY × Multiplier)</label>
      <label><input id="strict_symbol_whitelist" type="checkbox"> Strict Whitelist Only</label>
      <label><input id="open_if_limit_missed" type="checkbox"> Market-enter on LIMIT_FILLED if limit missed</label>
    </div>
    <div class="hint">
      Formula: <code>HL Coin Size = MT5 Lots × Contract Size × Effective Multiplier</code> &nbsp;|&nbsp;
      <code>Notional USD = HL Coin Size × Entry Price</code> (rounded to Hyperliquid's <code>szDecimals</code> &amp; 5 sig-fig tick rules).
    </div>

    <table>
      <thead>
        <tr>
          <th>MT5 Symbol</th>
          <th>Hyperliquid Coin</th>
          <th>MT5 Contract Size (per 1.00 lot)</th>
          <th>Leverage (opt.)</th>
          <th></th>
        </tr>
      </thead>
      <tbody id="rulesBody"></tbody>
    </table>
    <div style="margin-top:8px;">
      <button type="button" class="small" id="addRuleBtn">+ Add Symbol Mapping</button>
    </div>
  </div>

  <div class="card">
    <h2>3. Telegram Signal Reader (Clean Machine-Code Format)</h2>
    <div class="grid">
      <label for="telegram_mode">Reader Mode</label>
      <select id="telegram_mode" class="span2">
        <option value="telethon">Telethon User Client (Recommended — reads bot-posted channel signals)</option>
        <option value="bot_api">Telegram Bot API Polling (only receives human/non-bot posts)</option>
      </select>

      <label for="tg_channel">Signal Channel / Chat</label>
      <input id="tg_channel" class="span2" type="text" placeholder="@my_signal_channel or -1001234567890">
    </div>

    <div id="telethonFields" class="grid" style="margin-top:10px;">
      <label for="tg_api_id">Telegram API ID</label>
      <input id="tg_api_id" class="span2" type="text" placeholder="From https://my.telegram.org">

      <label for="tg_api_hash">Telegram API Hash</label>
      <input id="tg_api_hash" class="span2" type="password" autocomplete="off" placeholder="32-char API hash">

      <label for="tg_session_name">Session Name</label>
      <input id="tg_session_name" class="span2" type="text" value="hl_telegram_session">

      <label>Telegram Sign-In</label>
      <div class="span2" style="display:flex;flex-direction:column;gap:8px;padding:10px;border:1px solid var(--border);border-radius:8px;background:#111a2c;">
        <div class="row">
          <span id="tgSessionBadge" class="hint" style="margin:0;">Session status: checking...</span>
        </div>
        <div class="row">
          <input id="tg_phone" type="text" style="flex:1;min-width:170px;" placeholder="Phone with country code (e.g. +15551234567)">
          <button type="button" id="tgSendCodeBtn" class="small">Send Login Code</button>
        </div>
        <div id="tgVerifyRow" class="row hidden">
          <input id="tg_code" type="text" style="width:140px;" placeholder="Telegram code">
          <input id="tg_2fa" type="password" style="flex:1;min-width:160px;" placeholder="2FA password (only if enabled)">
          <button type="button" id="tgVerifyBtn" class="primary small">Verify &amp; Sign In</button>
        </div>
      </div>
    </div>

    <div id="botApiFields" class="grid hidden" style="margin-top:10px;">
      <label for="tg_bot_token">Listener Bot Token</label>
      <input id="tg_bot_token" class="span2" type="password" autocomplete="off" placeholder="123456:ABC-DEF...">
    </div>
    <div class="hint">
      Make sure <b>Machine Code (clean format)</b> and <b>Show lot size</b> are enabled in your MT5 Telegram Publisher.
      Sign in once above (no terminal required) — or via <code>python login_telegram.py</code>.
    </div>
  </div>

  <div class="card">
    <div class="controls">
      <button id="startStopBtn" class="primary" type="button">Start Listening</button>
      <button id="testHlBtn" type="button">Test Hyperliquid</button>
      <button id="saveBtn" type="button">Save Config</button>
      <button id="clearTrackedBtn" type="button">Reset Tracked Tickets</button>
      <button id="clearLogBtn" type="button">Clear Log</button>
      <span id="toast" class="toast"></span>
    </div>
  </div>

  <div class="card">
    <h2>4. Signal Simulator / Dry-Run Tester</h2>
    <textarea id="simInput" rows="7" placeholder="Paste any Clean-Format KEY=VALUE signal here..."></textarea>
    <div class="controls" style="margin-top:8px;">
      <button id="loadSampleBtn" type="button" class="small">Load Sample Grid Signal</button>
      <button id="simRunBtn" type="button" class="primary small">Run Signal Now (uses current Dry-Run / Live mode)</button>
    </div>
  </div>

  <div class="card">
    <h2>Execution Log</h2>
    <div id="logBox" class="log-box"></div>
  </div>

  <div class="hint" style="text-align:center;margin-top:12px;">
    Open-source (MIT License) &bull; Not financial advice &bull; Automated leveraged trading carries substantial risk of loss.
    Software is provided &ldquo;AS IS&rdquo; without warranty. Always test in Dry-Run mode first.
  </div>
</div>

<script>
const $ = (id) => document.getElementById(id);
const CSRF_TOKEN = "__CSRF_TOKEN__";
let currentState = "stopped";
let logSeq = 0;
let configLoaded = false;

function showToast(msg, isErr = false) {
  const el = $("toast");
  el.textContent = msg;
  el.style.color = isErr ? "#f87171" : "#4ade80";
  clearTimeout(showToast._t);
  showToast._t = setTimeout(() => { el.textContent = ""; }, 5000);
}

async function postJson(url, body = {}) {
  const res = await fetch(url, {
    method: "POST",
    headers: { "Content-Type": "application/json", "X-CSRF-Token": CSRF_TOKEN },
    body: JSON.stringify(body),
  });
  return res.json();
}

function addRuleRow(rule = { mt5_symbol: "", hl_coin: "", contract_size: 1.0, leverage: "" }) {
  const tr = document.createElement("tr");
  tr.innerHTML = `
    <td><input type="text" class="r-mt5" placeholder="XAUUSD"></td>
    <td><input type="text" class="r-hl" placeholder="xyz:GOLD"></td>
    <td><input type="number" class="r-cs" step="0.01" min="0.0001"></td>
    <td><input type="number" class="r-lev" min="1" max="100" placeholder="default"></td>
    <td><button type="button" class="small r-del">✕</button></td>
  `;
  tr.querySelector(".r-mt5").value = rule.mt5_symbol || "";
  tr.querySelector(".r-hl").value = rule.hl_coin || "";
  tr.querySelector(".r-cs").value = rule.contract_size ?? 1.0;
  tr.querySelector(".r-lev").value = rule.leverage ?? "";
  tr.querySelector(".r-del").addEventListener("click", () => tr.remove());
  $("rulesBody").appendChild(tr);
}

function readRules() {
  const rows = [];
  for (const tr of $("rulesBody").querySelectorAll("tr")) {
    const mt5 = tr.querySelector(".r-mt5").value.trim().toUpperCase();
    const hl = tr.querySelector(".r-hl").value.trim();
    const cs = parseFloat(tr.querySelector(".r-cs").value) || 1.0;
    const levRaw = tr.querySelector(".r-lev").value.trim();
    if (mt5 && hl) {
      rows.push({ mt5_symbol: mt5, hl_coin: hl, contract_size: cs, leverage: levRaw ? parseInt(levRaw, 10) : null });
    }
  }
  return rows;
}

function syncModeUi() {
  const mode = $("telegram_mode").value;
  $("telethonFields").classList.toggle("hidden", mode !== "telethon");
  $("botApiFields").classList.toggle("hidden", mode !== "bot_api");

  const dry = $("dry_run").checked;
  const net = $("network").value.toUpperCase();
  const badge = $("modeBadge");
  badge.textContent = dry ? `DRY-RUN (${net})` : `LIVE EXECUTION (${net})`;
  badge.className = dry ? "pill dry" : "pill live";
  $("mNet").textContent = net;
  $("mMult").textContent = `${$("size_multiplier").value || "1.0"}x`;
}

function readFormConfig() {
  return {
    network: $("network").value,
    dry_run: $("dry_run").checked,
    account_address: $("account_address").value.trim(),
    api_private_key: $("api_private_key").value.trim(),
    default_leverage: parseInt($("default_leverage").value, 10) || 5,
    cross_margin: $("cross_margin").checked,
    slippage_pct: $("slippage_pct").value.trim(),
    size_multiplier: $("size_multiplier").value.trim(),
    scale_by_equity: $("scale_by_equity").checked,
    fallback_notional_usd: $("fallback_notional_usd").value.trim(),
    min_notional_usd: $("min_notional_usd").value.trim(),
    max_notional_usd: $("max_notional_usd").value.trim(),
    strict_symbol_whitelist: $("strict_symbol_whitelist").checked,
    open_if_limit_missed: $("open_if_limit_missed").checked,
    symbol_rules: readRules(),
    telegram_mode: $("telegram_mode").value,
    tg_api_id: $("tg_api_id").value.trim(),
    tg_api_hash: $("tg_api_hash").value.trim(),
    tg_channel: $("tg_channel").value.trim(),
    tg_session_name: $("tg_session_name").value.trim(),
    tg_bot_token: $("tg_bot_token").value.trim(),
  };
}

function applySecretPlaceholder(id, isSet, fromEnv, envName, fallback) {
  const el = $(id);
  el.value = "";
  if (fromEnv) el.placeholder = `Loaded from ${envName} env var`;
  else if (isSet) el.placeholder = "•••••••• (saved — leave blank to keep)";
  else el.placeholder = fallback;
}

function applyConfig(cfg) {
  $("network").value = cfg.network || "testnet";
  $("dry_run").checked = Boolean(cfg.dry_run);
  $("account_address").value = cfg.account_address || "";
  applySecretPlaceholder(
    "api_private_key", cfg.api_private_key_set, cfg.api_private_key_from_env,
    "HL_API_PRIVATE_KEY", "0x... (create a trade-only API Wallet in Hyperliquid Settings)"
  );
  $("default_leverage").value = cfg.default_leverage ?? 5;
  $("cross_margin").checked = Boolean(cfg.cross_margin);
  $("slippage_pct").value = cfg.slippage_pct ?? "0.5";
  $("size_multiplier").value = cfg.size_multiplier ?? "1.0";
  $("scale_by_equity").checked = Boolean(cfg.scale_by_equity);
  $("fallback_notional_usd").value = cfg.fallback_notional_usd ?? "0";
  $("min_notional_usd").value = cfg.min_notional_usd ?? "10.5";
  $("max_notional_usd").value = cfg.max_notional_usd ?? "5000";
  $("strict_symbol_whitelist").checked = Boolean(cfg.strict_symbol_whitelist);
  $("open_if_limit_missed").checked = Boolean(cfg.open_if_limit_missed);
  $("telegram_mode").value = cfg.telegram_mode || "telethon";
  $("tg_api_id").value = cfg.tg_api_id || "";
  applySecretPlaceholder(
    "tg_api_hash", cfg.tg_api_hash_set, cfg.tg_api_hash_from_env,
    "TG_API_HASH", "32-char API hash"
  );
  $("tg_channel").value = cfg.tg_channel || "";
  $("tg_session_name").value = cfg.tg_session_name || "hl_telegram_session";
  applySecretPlaceholder(
    "tg_bot_token", cfg.tg_bot_token_set, cfg.tg_bot_token_from_env,
    "TG_BOT_TOKEN", "123456:ABC-DEF..."
  );

  $("rulesBody").innerHTML = "";
  for (const r of (cfg.symbol_rules || [])) addRuleRow(r);
  syncModeUi();
}

function appendLogs(lines) {
  if (!lines || !lines.length) return;
  const box = $("logBox");
  const atBottom = box.scrollHeight - box.scrollTop - box.clientHeight < 40;
  const existing = box.textContent ? box.textContent.split("\n") : [];
  box.textContent = existing.concat(lines).slice(-1000).join("\n");
  if (atBottom) box.scrollTop = box.scrollHeight;
}

async function pollState() {
  try {
    const res = await fetch(`/api/state?since=${logSeq}`);
    const data = await res.json();
    currentState = data.state;

    const pill = $("statusPill");
    pill.textContent = data.status_text;
    pill.style.color = data.status_color;

    const btn = $("startStopBtn");
    if (currentState === "running") {
      btn.textContent = "Stop Listening";
      btn.className = "danger";
      btn.disabled = false;
    } else if (currentState === "stopping") {
      btn.textContent = "Stopping...";
      btn.className = "";
      btn.disabled = true;
    } else {
      btn.textContent = "Start Listening";
      btn.className = "primary";
      btn.disabled = false;
    }

    const st = data.stats || {};
    $("mTracked").textContent = st.tracked_tickets ?? 0;
    $("mSignals").textContent = st.signals_processed ?? 0;
    $("mOrders").textContent = st.orders_executed ?? 0;

    const sb = $("tgSessionBadge");
    if (data.tg_session_exists) {
      sb.textContent = "Session file found (ready to listen — only re-sign in if switching accounts)";
      sb.style.color = "#4ade80";
    } else {
      sb.textContent = "Not signed in yet — enter API ID, API Hash, and Phone below to sign in";
      sb.style.color = "#fbbf24";
    }

    if (!configLoaded && data.config) {
      applyConfig(data.config);
      configLoaded = true;
    }
    if (data.logs && data.logs.length) appendLogs(data.logs);
    if (typeof data.log_seq === "number") logSeq = data.log_seq;
  } catch (e) {
    $("statusPill").textContent = "Backend Offline";
    $("statusPill").style.color = "#ef4444";
  }
}

$("toggleKeyBtn").addEventListener("click", () => {
  const inp = $("api_private_key");
  const show = inp.type === "password";
  inp.type = show ? "text" : "password";
  $("toggleKeyBtn").textContent = show ? "Hide" : "Show";
});

$("addRuleBtn").addEventListener("click", () => addRuleRow());
for (const id of ["telegram_mode", "dry_run", "network", "size_multiplier"]) {
  $(id).addEventListener("change", syncModeUi);
}

$("saveBtn").addEventListener("click", async () => {
  const res = await postJson("/api/config", { ...readFormConfig(), persist: true });
  showToast(res.ok ? "Configuration saved." : (res.error || "Save failed"), !res.ok);
  syncModeUi();
});

$("startStopBtn").addEventListener("click", async () => {
  if (currentState === "running") {
    await postJson("/api/stop");
  } else {
    const cfg = readFormConfig();
    if (!cfg.dry_run && cfg.network === "mainnet") {
      if (!confirm("WARNING: Dry-Run is OFF and Mainnet is selected. Start LIVE trading on Hyperliquid Mainnet?")) {
        return;
      }
    }
    const res = await postJson("/api/start", cfg);
    showToast(res.ok ? "Telegram listener starting..." : (res.error || "Start failed"), !res.ok);
  }
  pollState();
});

$("testHlBtn").addEventListener("click", async () => {
  const btn = $("testHlBtn");
  btn.disabled = true;
  btn.textContent = "Testing...";
  try {
    const res = await postJson("/api/test-hl", readFormConfig());
    showToast(res.ok ? `Connected to HL ${res.network.toUpperCase()} (${res.assets_count} perps)` : (res.error || "Test failed"), !res.ok);
  } finally {
    btn.disabled = false;
    btn.textContent = "Test Hyperliquid";
    pollState();
  }
});

$("loadSampleBtn").addEventListener("click", () => {
  $("simInput").value = [
    "EVENT=GRID_LIMIT_NEW",
    "SYMBOL=BTCUSD",
    "ACTION=BUY_LIMIT",
    "COUNT=3",
    "ENTRY_START=95000.00",
    "ENTRY_END=94000.00",
    "STEP=500.00",
    "ENTRIES=95000.00,94500.00,94000.00",
    "SL=92500.00",
    "SLS=92500.00,92500.00,92500.00",
    "TP_START=97000.00",
    "TP_END=96000.00",
    "TPS=97000.00,96500.00,96000.00",
    "LOTS_TOTAL=0.03",
    "LOTS_EACH=0.01,0.01,0.01",
    "EQUITY=10000.00",
    "BALANCE=10000.00",
    "CURRENCY=USD",
    "TICKETS=501,502,503"
  ].join("\n");
});

$("simRunBtn").addEventListener("click", async () => {
  const text = $("simInput").value.trim();
  if (!text) return showToast("Paste a signal first.", true);
  const res = await postJson("/api/simulate", { text, config: readFormConfig() });
  showToast(res.ok ? `Processed ${res.event || "signal"}` : (res.error || "Failed"), !res.ok);
  pollState();
});

$("clearTrackedBtn").addEventListener("click", async () => {
  await postJson("/api/clear-tracked");
  showToast("Tracked ticket map cleared.");
  pollState();
});

$("clearLogBtn").addEventListener("click", async () => {
  await postJson("/api/clear-log");
  $("logBox").textContent = "";
});

$("tgSendCodeBtn").addEventListener("click", async () => {
  const phone = $("tg_phone").value.trim();
  if (!phone) return showToast("Enter phone number with country code (e.g. +1...)", true);
  const btn = $("tgSendCodeBtn");
  btn.disabled = true;
  btn.textContent = "Sending...";
  try {
    const res = await postJson("/api/tg-send-code", { phone, config: readFormConfig() });
    if (res.ok && res.already_authorized) {
      showToast(`Already signed in as ${res.user}`);
      $("tgVerifyRow").classList.add("hidden");
    } else if (res.ok) {
      showToast("Code sent! Check your Telegram app.");
      $("tgVerifyRow").classList.remove("hidden");
    } else {
      showToast(res.error || "Failed to send code", true);
    }
  } finally {
    btn.disabled = false;
    btn.textContent = "Send Login Code";
    pollState();
  }
});

$("tgVerifyBtn").addEventListener("click", async () => {
  const code = $("tg_code").value.trim();
  const password = $("tg_2fa").value;
  const btn = $("tgVerifyBtn");
  btn.disabled = true;
  btn.textContent = "Verifying...";
  try {
    const res = await postJson("/api/tg-verify-code", { code, password });
    if (res.ok) {
      showToast(`Signed in as ${res.user}!`);
      $("tg_code").value = "";
      $("tg_2fa").value = "";
      $("tgVerifyRow").classList.add("hidden");
    } else {
      showToast(res.error || "Verification failed", true);
    }
  } finally {
    btn.disabled = false;
    btn.textContent = "Verify & Sign In";
    pollState();
  }
});

pollState();
setInterval(pollState, 1000);
</script>
</body>
</html>
"""


def create_server(
    controller: ExecutorController,
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
) -> ThreadingHTTPServer:
    csrf_token = secrets.token_urlsafe(32)
    rendered_html = INDEX_HTML.replace("__CSRF_TOKEN__", csrf_token).encode("utf-8")

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def _is_allowed_host(self) -> bool:
            host_hdr = (self.headers.get("Host") or "").strip().lower()
            bound_port = self.server.server_address[1]
            allowed = {
                f"127.0.0.1:{bound_port}",
                f"localhost:{bound_port}",
                f"[::1]:{bound_port}",
                "127.0.0.1",
                "localhost",
            }
            return host_hdr in allowed

        def _is_valid_post_origin(self) -> bool:
            if not self._is_allowed_host():
                return False
            origin = (self.headers.get("Origin") or "").strip().lower()
            bound_port = self.server.server_address[1]
            if origin and origin not in (
                f"http://127.0.0.1:{bound_port}",
                f"http://localhost:{bound_port}",
            ):
                return False
            supplied = (self.headers.get("X-CSRF-Token") or "").strip()
            return secrets.compare_digest(supplied, csrf_token)

        def _send_security_headers(self) -> None:
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Content-Security-Policy", "default-src 'self' 'unsafe-inline'")
            self.send_header("Cache-Control", "no-store")

        def _send_json(self, payload: dict[str, Any], status: int = HTTPStatus.OK) -> None:
            raw = json.dumps(payload).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self._send_security_headers()
            self.end_headers()
            self.wfile.write(raw)

        def _read_json(self) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length", "0") or 0)
            if length <= 0:
                return {}
            body = self.rfile.read(min(length, 512 * 1024))
            return json.loads(body.decode("utf-8"))

        def do_GET(self) -> None:
            if not self._is_allowed_host():
                self._send_json({"ok": False, "error": "Forbidden host"}, HTTPStatus.FORBIDDEN)
                return
            parsed = urlparse(self.path)
            if parsed.path in ("/", "/index.html"):
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(rendered_html)))
                self._send_security_headers()
                self.end_headers()
                self.wfile.write(rendered_html)
                return

            if parsed.path == "/api/state":
                qs = parse_qs(parsed.query)
                try:
                    since = int(qs.get("since", ["0"])[0])
                except ValueError:
                    since = 0
                self._send_json(controller.get_snapshot(since_seq=since))
                return

            self._send_json({"ok": False, "error": "Not found"}, HTTPStatus.NOT_FOUND)

        def do_POST(self) -> None:
            if not self._is_valid_post_origin():
                self._send_json(
                    {"ok": False, "error": "Forbidden (invalid origin or CSRF token)"},
                    HTTPStatus.FORBIDDEN,
                )
                return
            parsed = urlparse(self.path)
            try:
                body = self._read_json()
                if parsed.path == "/api/config":
                    persist = bool(body.pop("persist", True))
                    self._send_json(controller.update_config(body, persist=persist))
                    return
                if parsed.path == "/api/start":
                    self._send_json(controller.start(body if body else None))
                    return
                if parsed.path == "/api/stop":
                    self._send_json(controller.stop())
                    return
                if parsed.path == "/api/test-hl":
                    self._send_json(controller.test_hyperliquid(body if body else None))
                    return
                if parsed.path == "/api/simulate":
                    self._send_json(
                        controller.simulate_signal(
                            str(body.get("text", "")),
                            body.get("config"),
                        )
                    )
                    return
                if parsed.path == "/api/clear-tracked":
                    self._send_json(controller.clear_tracked())
                    return
                if parsed.path == "/api/tg-send-code":
                    self._send_json(controller.tg_send_code(body))
                    return
                if parsed.path == "/api/tg-verify-code":
                    self._send_json(controller.tg_verify_code(body))
                    return
                if parsed.path == "/api/clear-log":
                    controller.clear_logs()
                    self._send_json({"ok": True})
                    return
                self._send_json({"ok": False, "error": "Not found"}, HTTPStatus.NOT_FOUND)
            except ValueError as exc:
                self._send_json({"ok": False, "error": str(exc)}, HTTPStatus.BAD_REQUEST)
            except Exception as exc:
                self._send_json(
                    {"ok": False, "error": f"Server error: {exc}"},
                    HTTPStatus.INTERNAL_SERVER_ERROR,
                )

    ThreadingHTTPServer.allow_reuse_address = True
    srv = ThreadingHTTPServer((host, port), Handler)
    srv.csrf_token = csrf_token  # type: ignore[attr-defined]
    return srv


def run_web_ui(
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
    auto_start: bool = False,
    open_browser: bool = True,
) -> None:
    if host not in ("127.0.0.1", "localhost", "::1"):
        raise ValueError(
            f"Refusing to bind trading Web UI to non-loopback host '{host}'. "
            "Use 127.0.0.1 or localhost only."
        )
    controller = ExecutorController()
    server = create_server(controller, host=host, port=port)
    url = f"http://{host}:{port}"
    print("=" * 60, flush=True)
    print("Telegram -> Hyperliquid Auto-Executor (Web UI)", flush=True)
    print(f"Open in your browser: {url}", flush=True)
    print("Press Ctrl+C to stop.", flush=True)
    print("=" * 60, flush=True)
    controller.add_log(f"Web UI ready at {url}")

    if open_browser:
        def _open() -> None:
            try:
                webbrowser.open(url)
            except Exception:
                pass
        threading.Timer(0.6, _open).start()

    if auto_start:
        res = controller.start()
        if not res.get("ok"):
            controller.add_log(f"Auto-start skipped: {res.get('error')}")

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down...", flush=True)
    finally:
        server.server_close()
        controller.shutdown()
