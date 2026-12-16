from __future__ import annotations

import itertools
import threading
import time
from typing import Any, Callable, Optional

from models import ExecutorConfig
from sizing import collect_perp_dexs, extract_perp_dex, round_hl_price, round_hl_size

MAINNET_API_URL = "https://api.hyperliquid.xyz"
TESTNET_API_URL = "https://api.hyperliquid-testnet.xyz"

FALLBACK_SZ_DECIMALS: dict[str, int] = {
    "BTC": 5,
    "ETH": 4,
    "SOL": 2,
    "xyz:GOLD": 3,
    "xyz:SILVER": 2,
    "XRP": 0,
    "DOGE": 0,
    "ARB": 1,
    "AVAX": 2,
    "LINK": 1,
    "BNB": 3,
}


def extract_order_statuses(resp: Any) -> list[Any]:
    """Extract raw status entries (dicts or strings like 'waitingForFill') from HL order responses."""
    if not isinstance(resp, dict):
        return []
    inner = resp.get("response")
    if isinstance(inner, dict):
        data = inner.get("data")
        if isinstance(data, dict) and isinstance(data.get("statuses"), list):
            return data["statuses"]
    return []


def extract_order_errors(resp: Any, statuses: list[Any]) -> list[str]:
    """Collect both per-order status errors and top-level Hyperliquid error strings."""
    errors = [str(s["error"]) for s in statuses if isinstance(s, dict) and "error" in s]
    if isinstance(resp, dict) and resp.get("status") != "ok":
        top_err = resp.get("response")
        if isinstance(top_err, str) and top_err:
            errors.append(top_err)
        elif not errors:
            errors.append(f"Hyperliquid error response: {resp}")
    elif not isinstance(resp, dict):
        errors.append(f"Unexpected Hyperliquid response: {resp}")
    return errors


def extract_oid(status_entry: Any) -> Optional[int]:
    """Extract numeric oid from a Hyperliquid status entry (safely ignores string statuses)."""
    if not isinstance(status_entry, dict):
        return None
    for key in ("resting", "filled"):
        sub = status_entry.get(key)
        if isinstance(sub, dict) and sub.get("oid") is not None:
            try:
                return int(sub["oid"])
            except (TypeError, ValueError):
                return None
    return None


def extract_filled_sz(status_entry: Any) -> Optional[float]:
    if not isinstance(status_entry, dict):
        return None
    filled = status_entry.get("filled")
    if isinstance(filled, dict) and filled.get("totalSz") is not None:
        try:
            return float(filled["totalSz"])
        except (TypeError, ValueError):
            return None
    return None


class HyperliquidClient:
    """Wrapper over hyperliquid-python-sdk with Dry-Run simulation, caching, and trigger builders."""

    def __init__(self, log_fn: Callable[[str], None]):
        self._log = log_fn
        self._lock = threading.Lock()
        self._cfg = ExecutorConfig()
        self._info: Any = None
        self._exchange: Any = None
        self._wallet_address: str = ""
        self._resolved_account_address: str = ""
        self._resolved_role_checked_for: tuple[str, str] = ("", "")
        self._address_is_unresolved_agent: bool = False
        self._user_abstraction_cache: dict[tuple[str, str], str] = {}
        self._connected_key: tuple[str, str, str, bool, tuple[str, ...]] = ("", "", "", True, ("",))

        self._meta_cache: dict[str, int] = {}  # coin -> szDecimals
        self._meta_ts: float = 0.0
        self._mids_cache: dict[str, float] = {}
        self._mids_ts: float = 0.0
        self._leverage_applied: set[tuple[str, int, bool]] = set()
        self._dry_oid_counter = itertools.count(900_000_001)

    def configure(self, cfg: ExecutorConfig) -> None:
        with self._lock:
            self._cfg = cfg
            dexs = tuple(collect_perp_dexs(cfg))
            key = (cfg.network, cfg.account_address, cfg.api_private_key, cfg.dry_run, dexs)
            if key != self._connected_key:
                self._info = None
                self._exchange = None
                self._wallet_address = ""
                self._resolved_account_address = ""
                self._resolved_role_checked_for = ("", "")
                self._address_is_unresolved_agent = False
                self._user_abstraction_cache.clear()
                self._meta_cache.clear()
                self._mids_cache.clear()
                self._leverage_applied.clear()
                self._connected_key = key

    def _base_url(self, cfg: ExecutorConfig) -> str:
        return MAINNET_API_URL if cfg.network == "mainnet" else TESTNET_API_URL

    def _ensure_info(self, cfg: ExecutorConfig) -> Any:
        if self._info is not None:
            return self._info
        try:
            from hyperliquid.info import Info  # type: ignore

            dexs = collect_perp_dexs(cfg)
            try:
                self._info = Info(self._base_url(cfg), skip_ws=True, perp_dexs=dexs)
            except TypeError:
                self._info = Info(self._base_url(cfg), skip_ws=True)
            return self._info
        except Exception as exc:
            self._log(f"Hyperliquid Info unavailable ({exc}); using fallback metadata.")
            return None

    def _ensure_exchange(self, cfg: ExecutorConfig) -> Any:
        if cfg.dry_run:
            return None
        if self._exchange is not None:
            return self._exchange
        if not cfg.api_private_key:
            raise RuntimeError("Hyperliquid API / Agent Wallet Private Key is required for live execution.")
        try:
            import eth_account  # type: ignore
            from hyperliquid.exchange import Exchange  # type: ignore
        except ImportError as exc:
            raise RuntimeError(
                "hyperliquid-python-sdk and eth-account are required. Run: pip install -r requirements.txt"
            ) from exc

        wallet = self._load_wallet(cfg)
        self._wallet_address = wallet.address
        acct_addr = self.get_effective_address(cfg) or wallet.address
        dexs = collect_perp_dexs(cfg)
        try:
            self._exchange = Exchange(
                wallet,
                self._base_url(cfg),
                account_address=acct_addr,
                perp_dexs=dexs,
            )
        except TypeError:
            self._exchange = Exchange(
                wallet,
                self._base_url(cfg),
                account_address=acct_addr,
            )
        return self._exchange

    def _load_wallet(self, cfg: ExecutorConfig) -> Any:
        import eth_account  # type: ignore

        try:
            return eth_account.Account.from_key(cfg.api_private_key)
        except Exception as exc:
            raise RuntimeError(
                "Invalid Hyperliquid API / Agent private key format (expected 64-character hex string)."
            ) from exc

    def _resolve_agent_to_master(self, cfg: ExecutorConfig, raw_addr: str) -> str:
        """If raw_addr is an API/Agent wallet address, auto-resolve to its master HL account."""
        cache_key = (cfg.network, raw_addr.lower())
        if self._resolved_role_checked_for == cache_key and self._resolved_account_address:
            return self._resolved_account_address

        info = self._ensure_info(cfg)
        if info is None or not hasattr(info, "post"):
            return raw_addr
        try:
            role_resp = info.post("/info", {"type": "userRole", "user": raw_addr})
            self._resolved_role_checked_for = cache_key
            if isinstance(role_resp, dict) and role_resp.get("role") == "agent":
                master = str((role_resp.get("data") or {}).get("user") or "").strip()
                if master.startswith("0x") and len(master) == 42:
                    self._resolved_account_address = master
                    self._address_is_unresolved_agent = False
                    self._log(
                        f"Detected API/Agent wallet in Account Address — auto-resolved to main "
                        f"Hyperliquid account {master[:6]}...{master[-4:]}."
                    )
                    return master
                self._address_is_unresolved_agent = True
                self._log(
                    "WARNING: Account Address is an API/Agent wallet (not your main Hyperliquid "
                    "wallet)! Paste your MAIN wallet address from top-right of app.hyperliquid.xyz "
                    "into 'Main Wallet / Sub-Account Address' so balances and closes work."
                )
            else:
                self._address_is_unresolved_agent = False
            self._resolved_account_address = raw_addr
        except Exception as exc:
            self._log(f"Warning: could not check Hyperliquid userRole ({exc})")
            if self._wallet_address and raw_addr.lower() == self._wallet_address.lower():
                self._address_is_unresolved_agent = True
            return raw_addr
        return self._resolved_account_address

    def _get_user_abstraction(self, cfg: ExecutorConfig, info: Any, addr: str) -> str:
        """Detect Hyperliquid Unified Account / Portfolio Margin mode (cached per session)."""
        cache_key = (cfg.network, addr.lower())
        if cache_key in self._user_abstraction_cache:
            return self._user_abstraction_cache[cache_key]
        if not hasattr(info, "post"):
            return "default"
        try:
            resp = info.post("/info", {"type": "userAbstraction", "user": addr})
            mode = str(resp).strip() if isinstance(resp, str) else "default"
            self._user_abstraction_cache[cache_key] = mode
            return mode
        except Exception:
            return "default"

    def get_effective_address(self, cfg: ExecutorConfig) -> str:
        raw_addr = cfg.account_address
        if not raw_addr:
            if self._wallet_address:
                raw_addr = self._wallet_address
            elif cfg.api_private_key:
                try:
                    self._wallet_address = self._load_wallet(cfg).address
                    raw_addr = self._wallet_address
                except Exception:
                    return ""
        if not raw_addr:
            return ""
        return self._resolve_agent_to_master(cfg, raw_addr)

    def get_sz_decimals(self, coin: str) -> int:
        now = time.monotonic()
        if (now - self._meta_ts) > 300.0 or coin not in self._meta_cache:
            info = self._ensure_info(self._cfg)
            if info is not None:
                dexs = list(collect_perp_dexs(self._cfg))
                coin_dex = extract_perp_dex(coin)
                if coin_dex and coin_dex not in dexs:
                    dexs.append(coin_dex)
                loaded: dict[str, int] = dict(self._meta_cache)
                for dex in dexs:
                    try:
                        meta = info.meta(dex=dex) if dex else info.meta()
                        universe = meta.get("universe", []) if isinstance(meta, dict) else []
                        for asset in universe:
                            if "name" in asset and "szDecimals" in asset:
                                name = str(asset["name"])
                                loaded[name] = int(asset["szDecimals"])
                                if dex and ":" not in name:
                                    loaded[f"{dex}:{name}"] = int(asset["szDecimals"])
                    except Exception as exc:
                        self._log(f"Warning: could not fetch HL meta(dex='{dex}') ({exc})")
                self._meta_cache = loaded
                self._meta_ts = now
        if coin in self._meta_cache:
            return self._meta_cache[coin]
        return FALLBACK_SZ_DECIMALS.get(coin, FALLBACK_SZ_DECIMALS.get(coin.upper(), 3))

    def get_mid_price(self, coin: str) -> Optional[float]:
        now = time.monotonic()
        if (now - self._mids_ts) > 5.0 or coin not in self._mids_cache:
            info = self._ensure_info(self._cfg)
            if info is not None:
                dexs = list(collect_perp_dexs(self._cfg))
                coin_dex = extract_perp_dex(coin)
                if coin_dex and coin_dex not in dexs:
                    dexs.append(coin_dex)
                mids: dict[str, float] = dict(self._mids_cache)
                for dex in dexs:
                    try:
                        raw_mids = info.all_mids(dex=dex) if dex else info.all_mids()
                        if isinstance(raw_mids, dict):
                            for k, v in raw_mids.items():
                                mids[str(k)] = float(v)
                    except Exception as exc:
                        self._log(f"Warning: could not fetch HL all_mids(dex='{dex}') ({exc})")
                self._mids_cache = mids
                self._mids_ts = now
        return self._mids_cache.get(coin)

    def get_account_summary(self) -> dict[str, Any]:
        cfg = self._cfg
        addr = self.get_effective_address(cfg)
        if not addr or self._address_is_unresolved_agent:
            return {"equity": None, "positions": {}, "open_orders": 0, "dex_ok": {}}
        info = self._ensure_info(cfg)
        if info is None:
            return {"equity": None, "positions": {}, "open_orders": 0, "dex_ok": {}}
        try:
            perp_equity: Optional[float] = None
            total_upnl = 0.0
            positions: dict[str, float] = {}
            open_orders = 0
            dex_ok: dict[str, bool] = {}
            for dex in collect_perp_dexs(cfg):
                try:
                    state = info.user_state(addr, dex=dex) if dex else info.user_state(addr)
                    if not isinstance(state, dict):
                        raise RuntimeError(f"Unexpected user_state response: {type(state).__name__}")
                    margin = state.get("marginSummary", {})
                    if "accountValue" in margin:
                        val = float(margin["accountValue"])
                        perp_equity = val if perp_equity is None else (perp_equity + val)
                    for item in state.get("assetPositions", []):
                        pos = item.get("position", {})
                        c = pos.get("coin")
                        szi = float(pos.get("szi", 0.0))
                        if pos.get("unrealizedPnl") is not None:
                            try:
                                total_upnl += float(pos["unrealizedPnl"])
                            except (TypeError, ValueError):
                                pass
                        if c and szi != 0.0:
                            c_str = str(c)
                            positions[c_str] = szi
                            if dex and ":" not in c_str:
                                positions[f"{dex}:{c_str}"] = szi
                    oo = info.open_orders(addr, dex=dex) if dex else info.open_orders(addr)
                    open_orders += len(oo or [])
                    dex_ok[dex] = True
                except Exception as dex_exc:
                    dex_ok[dex] = False
                    if not dex:
                        raise
                    self._log(f"Warning: could not read HL state for dex='{dex}': {dex_exc}")

            # Unified Account / Portfolio Margin stores USDC collateral in spotClearinghouseState
            equity = perp_equity
            mode = self._get_user_abstraction(cfg, info, addr)
            if mode in ("unifiedAccount", "portfolioMargin") or (perp_equity is not None and perp_equity == 0.0):
                if hasattr(info, "post"):
                    try:
                        spot_state = info.post("/info", {"type": "spotClearinghouseState", "user": addr})
                        if isinstance(spot_state, dict):
                            spot_usdc = 0.0
                            for bal in spot_state.get("balances", []):
                                if isinstance(bal, dict) and str(bal.get("coin", "")).upper() == "USDC":
                                    spot_usdc += float(bal.get("total", 0.0))
                            if mode in ("unifiedAccount", "portfolioMargin"):
                                equity = round(spot_usdc + total_upnl, 6)
                            elif spot_usdc > 0.0 and (equity is None or equity == 0.0):
                                equity = round(spot_usdc + total_upnl, 6)
                    except Exception:
                        pass

            return {
                "equity": equity,
                "positions": positions,
                "open_orders": open_orders,
                "dex_ok": dex_ok,
            }
        except Exception as exc:
            self._log(f"Warning: could not read HL account state ({exc})")
            return {"equity": None, "positions": {}, "open_orders": 0, "dex_ok": {}}

    def get_account_equity(self) -> Optional[float]:
        return self.get_account_summary().get("equity")

    def get_position_size(self, coin: str) -> float:
        positions = self.get_account_summary().get("positions", {})
        return abs(float(positions.get(coin, 0.0)))

    def get_signed_position_size(self, coin: str) -> Optional[float]:
        """Return signed HL position size (>0 LONG, <0 SHORT, 0.0 confirmed flat), or None if unknown."""
        summary = self.get_account_summary()
        dex = extract_perp_dex(coin)
        dex_ok = summary.get("dex_ok") or {}
        if not dex_ok.get(dex, False):
            return None
        positions = summary.get("positions", {})
        return float(positions.get(coin, 0.0))

    def get_open_triggers(self, coin: str) -> list[dict[str, Any]]:
        """Fetch live reduce-only trigger orders (oid, trigger_px, sz, is_buy) for a coin."""
        cfg = self._cfg
        if cfg.dry_run:
            return []
        addr = self.get_effective_address(cfg)
        info = self._ensure_info(cfg)
        if not addr or info is None:
            return []
        dex = extract_perp_dex(coin)
        try:
            orders = info.frontend_open_orders(addr, dex=dex) if dex else info.frontend_open_orders(addr)
        except Exception:
            return []
        out: list[dict[str, Any]] = []
        for o in orders or []:
            if not isinstance(o, dict):
                continue
            if o.get("coin") == coin and o.get("reduceOnly") and o.get("isTrigger") and o.get("oid") is not None:
                try:
                    out.append(
                        {
                            "coin": coin,
                            "oid": int(o["oid"]),
                            "trigger_px": float(o.get("triggerPx") or 0.0),
                            "sz": float(o.get("sz") or o.get("origSz") or 0.0),
                            "is_buy": str(o.get("side", "")).upper() == "B",
                        }
                    )
                except (TypeError, ValueError):
                    continue
        return out

    def get_open_trigger_oids(self, coin: str) -> list[tuple[str, int]]:
        """Fetch live reduce-only trigger order OIDs for a coin (e.g. activated normalTpsl children)."""
        return [(t["coin"], t["oid"]) for t in self.get_open_triggers(coin)]

    def test_connection(self, cfg: ExecutorConfig) -> dict[str, Any]:
        self.configure(cfg)
        info = self._ensure_info(cfg)
        if info is None:
            return {"ok": False, "error": "hyperliquid-python-sdk not installed or unreachable."}
        try:
            meta = info.meta()
            universe = meta.get("universe", []) if isinstance(meta, dict) else []
            summary = self.get_account_summary()
            return {
                "ok": True,
                "network": cfg.network,
                "assets_count": len(universe),
                "equity": summary["equity"],
                "open_positions": len(summary["positions"]),
                "open_orders": summary["open_orders"],
                "dry_run": cfg.dry_run,
            }
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def ensure_leverage(self, coin: str, leverage: int) -> None:
        cfg = self._cfg
        key = (coin, leverage, cfg.cross_margin)
        if key in self._leverage_applied:
            return
        if cfg.dry_run:
            self._leverage_applied.add(key)
            return
        exchange = self._ensure_exchange(cfg)
        try:
            exchange.update_leverage(leverage, coin, is_cross=cfg.cross_margin)
            self._leverage_applied.add(key)
        except Exception as exc:
            self._log(f"Warning: update_leverage({coin}, {leverage}x) failed: {exc}")

    def _build_trigger_order(
        self,
        coin: str,
        closing_is_buy: bool,
        sz: float,
        trigger_px: float,
        tpsl: str,  # "tp" | "sl"
        sz_decimals: int,
    ) -> dict[str, Any]:
        slip = self._cfg.slippage_pct / 100.0
        tpx = round_hl_price(trigger_px, sz_decimals)
        # Worst-acceptable execution boundary for market trigger
        raw_lpx = tpx * (1.0 + slip) if closing_is_buy else tpx * (1.0 - slip)
        lpx = round_hl_price(raw_lpx, sz_decimals)
        return {
            "coin": coin,
            "is_buy": closing_is_buy,
            "sz": round_hl_size(sz, sz_decimals),
            "limit_px": lpx,
            "order_type": {
                "trigger": {
                    "isMarket": True,
                    "triggerPx": tpx,
                    "tpsl": tpsl,
                }
            },
            "reduce_only": True,
        }

    def place_limit_with_tpsl(
        self,
        coin: str,
        is_buy: bool,
        sz: float,
        entry_px: float,
        sl_px: float,
        tp_px: float,
        sz_decimals: int,
        leverage: int,
    ) -> dict[str, Any]:
        self.ensure_leverage(coin, leverage)
        orders: list[dict[str, Any]] = [
            {
                "coin": coin,
                "is_buy": is_buy,
                "sz": round_hl_size(sz, sz_decimals),
                "limit_px": round_hl_price(entry_px, sz_decimals),
                "order_type": {"limit": {"tif": "Gtc"}},
                "reduce_only": False,
            }
        ]
        tp_idx: Optional[int] = None
        sl_idx: Optional[int] = None
        if tp_px > 0:
            tp_idx = len(orders)
            orders.append(
                self._build_trigger_order(coin, not is_buy, sz, tp_px, "tp", sz_decimals)
            )
        if sl_px > 0:
            sl_idx = len(orders)
            orders.append(
                self._build_trigger_order(coin, not is_buy, sz, sl_px, "sl", sz_decimals)
            )

        grouping = "normalTpsl" if len(orders) > 1 else "na"

        if self._cfg.dry_run:
            entry_oid = next(self._dry_oid_counter)
            tp_oid = next(self._dry_oid_counter) if tp_idx is not None else None
            sl_oid = next(self._dry_oid_counter) if sl_idx is not None else None
            return {
                "ok": True,
                "dry_run": True,
                "entry_oid": entry_oid,
                "tp_oid": tp_oid,
                "sl_oid": sl_oid,
                "payload": {"grouping": grouping, "orders": orders},
            }

        exchange = self._ensure_exchange(self._cfg)
        resp = exchange.bulk_orders(orders, grouping=grouping)
        statuses = extract_order_statuses(resp)
        errors = extract_order_errors(resp, statuses)
        entry_oid = extract_oid(statuses[0]) if len(statuses) > 0 else None
        tp_oid = extract_oid(statuses[tp_idx]) if (tp_idx is not None and len(statuses) > tp_idx) else None
        sl_oid = extract_oid(statuses[sl_idx]) if (sl_idx is not None and len(statuses) > sl_idx) else None
        return {
            "ok": not errors,
            "dry_run": False,
            "entry_oid": entry_oid,
            "tp_oid": tp_oid,
            "sl_oid": sl_oid,
            "errors": errors,
            "raw": resp,
        }

    def place_market_with_tpsl(
        self,
        coin: str,
        is_buy: bool,
        sz: float,
        sl_px: float,
        tp_px: float,
        sz_decimals: int,
        leverage: int,
    ) -> dict[str, Any]:
        self.ensure_leverage(coin, leverage)
        slip = self._cfg.slippage_pct / 100.0
        rounded_sz = round_hl_size(sz, sz_decimals)

        if self._cfg.dry_run:
            entry_oid = next(self._dry_oid_counter)
            tp_oid = next(self._dry_oid_counter) if tp_px > 0 else None
            sl_oid = next(self._dry_oid_counter) if sl_px > 0 else None
            triggers = []
            if tp_px > 0:
                triggers.append(self._build_trigger_order(coin, not is_buy, rounded_sz, tp_px, "tp", sz_decimals))
            if sl_px > 0:
                triggers.append(self._build_trigger_order(coin, not is_buy, rounded_sz, sl_px, "sl", sz_decimals))
            return {
                "ok": True,
                "dry_run": True,
                "entry_oid": entry_oid,
                "tp_oid": tp_oid,
                "sl_oid": sl_oid,
                "payload": {
                    "market_open": {"coin": coin, "is_buy": is_buy, "sz": rounded_sz, "slippage": slip},
                    "triggers": triggers,
                },
            }

        exchange = self._ensure_exchange(self._cfg)
        open_resp = exchange.market_open(coin, is_buy, rounded_sz, px=None, slippage=slip)
        open_statuses = extract_order_statuses(open_resp)
        errors = extract_order_errors(open_resp, open_statuses)
        entry_oid = extract_oid(open_statuses[0]) if open_statuses else None
        actual_sz = extract_filled_sz(open_statuses[0]) if open_statuses else None
        filled_sz = actual_sz if (actual_sz is not None and actual_sz > 0) else rounded_sz

        if errors:
            return {"ok": False, "dry_run": False, "errors": errors, "raw": open_resp}

        tp_oid: Optional[int] = None
        sl_oid: Optional[int] = None
        if tp_px > 0 or sl_px > 0:
            tp_res = self.place_tpsl_triggers(coin, is_buy, filled_sz, sl_px, tp_px, sz_decimals)
            tp_oid = tp_res.get("tp_oid")
            sl_oid = tp_res.get("sl_oid")
            errors.extend(tp_res.get("errors", []))

        return {
            "ok": not errors,
            "dry_run": False,
            "entry_oid": entry_oid,
            "filled_sz": filled_sz,
            "tp_oid": tp_oid,
            "sl_oid": sl_oid,
            "errors": errors,
            "raw": open_resp,
        }

    def place_tpsl_triggers(
        self,
        coin: str,
        position_is_buy: bool,
        sz: float,
        sl_px: float,
        tp_px: float,
        sz_decimals: int,
    ) -> dict[str, Any]:
        orders: list[dict[str, Any]] = []
        tp_idx: Optional[int] = None
        sl_idx: Optional[int] = None
        if tp_px > 0:
            tp_idx = len(orders)
            orders.append(
                self._build_trigger_order(coin, not position_is_buy, sz, tp_px, "tp", sz_decimals)
            )
        if sl_px > 0:
            sl_idx = len(orders)
            orders.append(
                self._build_trigger_order(coin, not position_is_buy, sz, sl_px, "sl", sz_decimals)
            )
        if not orders:
            return {"ok": True, "dry_run": self._cfg.dry_run, "tp_oid": None, "sl_oid": None}

        if self._cfg.dry_run:
            return {
                "ok": True,
                "dry_run": True,
                "tp_oid": next(self._dry_oid_counter) if tp_idx is not None else None,
                "sl_oid": next(self._dry_oid_counter) if sl_idx is not None else None,
                "payload": {"grouping": "na", "orders": orders},
            }

        exchange = self._ensure_exchange(self._cfg)
        # Use grouping="na" (independent reduce-only triggers) so multi-ticket/grid TPs & SLs
        # on the same Hyperliquid coin coexist instead of overwriting a single positionTpsl slot.
        resp = exchange.bulk_orders(orders, grouping="na")
        statuses = extract_order_statuses(resp)
        errors = extract_order_errors(resp, statuses)
        tp_oid = extract_oid(statuses[tp_idx]) if (tp_idx is not None and len(statuses) > tp_idx) else None
        sl_oid = extract_oid(statuses[sl_idx]) if (sl_idx is not None and len(statuses) > sl_idx) else None
        return {"ok": not errors, "dry_run": False, "tp_oid": tp_oid, "sl_oid": sl_oid, "errors": errors}

    def cancel_orders(self, cancels: list[tuple[str, int]]) -> dict[str, Any]:
        valid = [(coin, int(oid)) for coin, oid in cancels if oid is not None]
        if not valid:
            return {"ok": True, "cancelled": 0, "failed_oids": []}
        if self._cfg.dry_run:
            return {"ok": True, "dry_run": True, "cancelled": len(valid), "oids": valid, "failed_oids": []}
        exchange = self._ensure_exchange(self._cfg)
        req = [{"coin": c, "oid": o} for c, o in valid]
        resp = exchange.bulk_cancel(req)
        ok = isinstance(resp, dict) and resp.get("status") == "ok"
        statuses = extract_order_statuses(resp)
        failed_oids: list[int] = []
        for idx, (_, oid) in enumerate(valid):
            if idx < len(statuses) and isinstance(statuses[idx], dict) and "error" in statuses[idx]:
                failed_oids.append(oid)
        if not ok and not failed_oids:
            failed_oids = [oid for _, oid in valid]
        return {
            "ok": ok and not failed_oids,
            "dry_run": False,
            "cancelled": len(valid) - len(failed_oids),
            "failed_oids": failed_oids,
            "raw": resp,
        }

    def market_close(
        self,
        coin: str,
        sz: Optional[float],
        sz_decimals: int,
        expected_is_buy: Optional[bool] = None,
    ) -> dict[str, Any]:
        # Use at least 2% slippage buffer on market closes so fast SL spikes always fill IoC
        slip = max(self._cfg.slippage_pct / 100.0, 0.02)
        close_sz = round_hl_size(sz, sz_decimals) if (sz is not None and sz > 0) else None
        if self._cfg.dry_run:
            return {
                "ok": True,
                "dry_run": True,
                "payload": {
                    "market_close": {
                        "coin": coin,
                        "sz": close_sz,
                        "slippage": slip,
                        "expected_is_buy": expected_is_buy,
                    }
                },
            }

        # Check live position direction & size first (prevents flip races and determines full size)
        szi = self.get_signed_position_size(coin)
        if szi is not None:
            if expected_is_buy is not None:
                if expected_is_buy and szi <= 0.0:
                    return {
                        "ok": True,
                        "dry_run": False,
                        "skipped": True,
                        "note": f"Skipped BUY close on {coin}: live HL position is already flat or short (szi={szi}).",
                    }
                if (not expected_is_buy) and szi >= 0.0:
                    return {
                        "ok": True,
                        "dry_run": False,
                        "skipped": True,
                        "note": f"Skipped SELL close on {coin}: live HL position is already flat or long (szi={szi}).",
                    }

            live_abs = round_hl_size(abs(szi), sz_decimals)
            target_sz = min(close_sz, live_abs) if (close_sz is not None and live_abs > 0) else (close_sz or live_abs)
            if target_sz <= 0.0:
                return {
                    "ok": True,
                    "dry_run": False,
                    "skipped": True,
                    "note": f"No open HL position on {coin} to close (szi={szi}).",
                }
            closing_is_buy = (not expected_is_buy) if expected_is_buy is not None else (szi < 0.0)
        else:
            # Live state query failed/uncertain: NEVER falsely assume flat — fall back to a
            # server-enforced reduce_only IoC close so we never cancel SLs on an open position.
            if expected_is_buy is None or close_sz is None or close_sz <= 0.0:
                return {
                    "ok": False,
                    "dry_run": False,
                    "errors": [
                        f"Cannot close {coin}: live HL position state unavailable and close size/direction unknown."
                    ],
                }
            target_sz = close_sz
            closing_is_buy = not expected_is_buy

        exchange = self._ensure_exchange(self._cfg)
        # Prefer direct reduce_only IoC order so HIP-3 coin matching in SDK market_close never returns None
        mid = self.get_mid_price(coin)
        if mid is not None and mid > 0.0 and hasattr(exchange, "order"):
            raw_px = mid * (1.0 + slip) if closing_is_buy else mid * (1.0 - slip)
            limit_px = round_hl_price(raw_px, sz_decimals)
            resp = exchange.order(
                coin,
                closing_is_buy,
                target_sz,
                limit_px,
                order_type={"limit": {"tif": "Ioc"}},
                reduce_only=True,
            )
        else:
            resp = exchange.market_close(coin, sz=target_sz, slippage=slip)

        if resp is None:
            return {
                "ok": False,
                "dry_run": False,
                "errors": [f"Hyperliquid market_close returned None for {coin} (position lookup mismatch)."],
            }
        statuses = extract_order_statuses(resp)
        errors = extract_order_errors(resp, statuses)
        if errors and all("reduce only" in e.lower() for e in errors):
            return {
                "ok": True,
                "dry_run": False,
                "skipped": True,
                "note": f"Skipped close on {coin}: Hyperliquid confirmed position is already flat (reduce-only).",
            }
        return {"ok": not errors, "dry_run": False, "closed_sz": target_sz, "errors": errors, "raw": resp}
