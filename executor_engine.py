from __future__ import annotations

from collections import deque
from pathlib import Path
import threading
import time
from typing import Any, Callable, Optional

from config_store import load_tracked_state, save_tracked_state
from hl_client import HyperliquidClient
from models import ExecutorConfig, ParsedSignal, SignalLevel, TrackedTicket
from signal_parser import parse_machine_signal
from sizing import (
    compute_effective_multiplier,
    resolve_symbol_rule,
    round_hl_price,
    round_hl_size,
    translate_level_to_hl_order,
)


class ExecutionEngine:
    """Translates Clean-Format Telegram signals into Hyperliquid orders with full lifecycle tracking."""

    def __init__(
        self,
        hl_client: HyperliquidClient,
        log_fn: Callable[[str], None],
        state_path: Optional[Path] = None,
    ):
        self._hl = hl_client
        self._log = log_fn
        self._state_path = state_path
        self._lock = threading.Lock()
        self._cfg = ExecutorConfig()
        self._tracked: dict[int, TrackedTicket] = load_tracked_state(self._state_path)
        self._seen_msg_keys: deque[str] = deque(maxlen=500)
        self._signals_processed = 0
        self._orders_executed = 0
        # Brief settle window on live TP/SL closes so a simultaneous HL trigger fill registers first
        self._close_settle_delay_s: float = 1.5

    def configure(self, cfg: ExecutorConfig) -> None:
        with self._lock:
            self._cfg = cfg
        self._hl.configure(cfg)

    def get_stats(self) -> dict[str, Any]:
        with self._lock:
            return {
                "tracked_tickets": len(self._tracked),
                "signals_processed": self._signals_processed,
                "orders_executed": self._orders_executed,
                "tracked": [t.to_dict() for t in self._tracked.values()],
            }

    def clear_tracked(self) -> None:
        with self._lock:
            self._tracked.clear()
            save_tracked_state(self._tracked, self._state_path)
        self._log("Cleared local MT5 → HL ticket state.")

    def _prune_stale_filled_tickets(
        self, coin: str, live_szi: Optional[float], cfg: ExecutorConfig
    ) -> list[tuple[str, int]]:
        """Remove filled tracked tickets that are mathematically impossible given live HL szi.

        Hyperliquid is strictly one-way per coin:
        - live_szi == 0.0 -> NO filled tickets can still be open on this coin.
        - live_szi > 0.0  -> NO filled SHORT tickets can still be open on this coin.
        - live_szi < 0.0  -> NO filled LONG tickets can still be open on this coin.
        """
        if live_szi is None:
            return []
        stale_ids: list[int] = []
        stale_cancels: list[tuple[str, int]] = []
        for tk, t in list(self._tracked.items()):
            if t.hl_coin != coin or not t.filled:
                continue
            is_stale = (
                live_szi == 0.0
                or (live_szi > 0.0 and not t.is_buy)
                or (live_szi < 0.0 and t.is_buy)
            )
            if is_stale:
                stale_ids.append(tk)
                del self._tracked[tk]
                for oid in (t.sl_oid, t.tp_oid):
                    if oid is not None:
                        stale_cancels.append((coin, oid))
        if stale_ids:
            self._persist()
            self._log(
                f"{self._tag(cfg)} Pruned {len(stale_ids)} stale tracked ticket(s) on {coin} "
                f"{stale_ids} (live HL szi={live_szi})."
            )
        return stale_cancels

    def reconcile_with_live_hl(self) -> int:
        """Startup reconciliation: purge stale filled tickets in order_state.json that are dead on HL."""
        with self._lock:
            cfg = self._cfg
            if cfg.dry_run or not self._tracked:
                return 0
            coins = sorted({t.hl_coin for t in self._tracked.values() if t.filled})
            pruned_total = 0
            for coin in coins:
                live_szi = self._hl.get_signed_position_size(coin)
                before = len(self._tracked)
                stale_cancels = self._prune_stale_filled_tickets(coin, live_szi, cfg)
                pruned_total += before - len(self._tracked)
                if stale_cancels:
                    self._hl.cancel_orders(stale_cancels)
            return pruned_total

    def _flatten_opposite_position_before_flip(
        self, coin: str, new_is_buy: bool, sz_dec: int, cfg: ExecutorConfig
    ) -> None:
        """If MT5 opens a new direction BEFORE the delayed CLOSE for the old direction arrives,
        flatten the old opposite HL position first so one-way netting never corrupts the flip."""
        if cfg.dry_run:
            return
        live_szi = self._hl.get_signed_position_size(coin)
        stale_cancels = self._prune_stale_filled_tickets(coin, live_szi, cfg)
        if stale_cancels:
            self._hl.cancel_orders(stale_cancels)
        if live_szi is None:
            return
        has_opposite = (new_is_buy and live_szi < 0.0) or ((not new_is_buy) and live_szi > 0.0)
        if not has_opposite:
            return

        new_side = "BUY" if new_is_buy else "SELL"
        self._log(
            f"{self._tag(cfg)} Direction flip detected on {coin}: live HL is {live_szi} before "
            f"new {new_side} — flattening opposite position first."
        )
        close_res = self._hl.market_close(
            coin, sz=None, sz_decimals=sz_dec, expected_is_buy=(not new_is_buy)
        )
        if close_res.get("ok"):
            opp_cancels: list[tuple[str, int]] = []
            seen_oids: set[int] = set()
            for tk, t in list(self._tracked.items()):
                if t.hl_coin == coin and t.is_buy != new_is_buy and t.filled:
                    del self._tracked[tk]
                    for oid in (t.sl_oid, t.tp_oid):
                        if oid is not None and oid not in seen_oids:
                            opp_cancels.append((coin, oid))
                            seen_oids.add(oid)
            # Also cancel live closing triggers belonging to the old opposite position
            # (an old LONG had SELL triggers is_buy=False == new_is_buy; never touches new-side triggers!)
            if hasattr(self._hl, "get_open_triggers"):
                for trig in self._hl.get_open_triggers(coin):
                    oid = trig.get("oid")
                    if oid is not None and oid not in seen_oids and trig.get("is_buy") == new_is_buy:
                        opp_cancels.append((coin, int(oid)))
                        seen_oids.add(int(oid))
            if opp_cancels:
                self._hl.cancel_orders(opp_cancels)
            self._persist()
            self._log(
                f"{self._tag(cfg)} Flattened old opposite position on {coin} "
                f"(closed sz={close_res.get('closed_sz')}) and cancelled {len(opp_cancels)} old trigger(s)."
            )
        else:
            self._log(
                f"{self._tag(cfg)} WARNING: failed to flatten opposite position on {coin} before "
                f"{new_side} flip: {close_res.get('errors') or close_res}"
            )

    def process_raw_message(
        self, text: str, message_key: Optional[str] = None
    ) -> dict[str, Any]:
        """Parse and execute a Telegram message. Safe to call from listener threads or UI simulator."""
        with self._lock:
            if message_key is not None:
                if message_key in self._seen_msg_keys:
                    return {"ok": True, "ignored": True, "reason": "Duplicate message ID"}
                self._seen_msg_keys.append(message_key)

            signal = parse_machine_signal(text)
            if signal is None:
                return {"ok": True, "ignored": True, "reason": "Not a clean machine-code signal"}

            cfg = self._cfg
            self._signals_processed += 1
            return self._dispatch_signal(signal, cfg)

    def _persist(self) -> None:
        try:
            save_tracked_state(self._tracked, self._state_path)
        except Exception as exc:
            self._log(f"Warning: failed to save order_state.json: {exc}")

    def _tag(self, cfg: ExecutorConfig) -> str:
        mode = "DRY-RUN" if cfg.dry_run else cfg.network.upper()
        return f"[{mode}]"

    def _dispatch_signal(self, sig: ParsedSignal, cfg: ExecutorConfig) -> dict[str, Any]:
        ev = sig.event
        if ev in ("LIMIT_NEW", "GRID_LIMIT_NEW"):
            return self._handle_limit_new(sig, cfg)
        if ev in ("OPEN", "GRID_OPEN"):
            return self._handle_market_open(sig, cfg)
        if ev in ("LIMIT_FILLED", "GRID_LIMIT_FILLED"):
            return self._handle_limit_filled(sig, cfg)
        if ev in ("LIMIT_MODIFY", "GRID_LIMIT_MODIFY"):
            return self._handle_limit_modify(sig, cfg)
        if ev in ("LIMIT_CANCEL", "GRID_LIMIT_CANCEL"):
            return self._handle_limit_cancel(sig, cfg)
        if ev in ("MODIFY", "GRID_MODIFY"):
            return self._handle_position_modify(sig, cfg)
        if ev == "PARTIAL_CLOSE":
            return self._handle_partial_close(sig, cfg)
        if ev == "SCALE_IN":
            return self._handle_scale_in(sig, cfg)
        if ev in ("CLOSE", "GRID_CLOSE"):
            return self._handle_close(sig, cfg)
        return {"ok": True, "ignored": True, "reason": f"Unhandled event {ev}"}

    def _fetch_hl_equity_if_needed(self, sig: ParsedSignal, cfg: ExecutorConfig) -> Optional[float]:
        if cfg.scale_by_equity and sig.signal_equity and sig.signal_equity > 0:
            return self._hl.get_account_equity()
        return None

    def _handle_limit_new(self, sig: ParsedSignal, cfg: ExecutorConfig) -> dict[str, Any]:
        rule = resolve_symbol_rule(sig.symbol, cfg)
        if rule is None:
            msg = f"Skipped {sig.event} {sig.symbol}: not mapped/whitelisted."
            self._log(msg)
            return {"ok": False, "error": msg}

        sz_dec = self._hl.get_sz_decimals(rule.hl_coin)
        mid_px = self._hl.get_mid_price(rule.hl_coin)
        hl_eq = self._fetch_hl_equity_if_needed(sig, cfg)

        results: list[dict[str, Any]] = []
        for level in sig.levels:
            sized, err = translate_level_to_hl_order(
                sig.symbol,
                sig.is_buy,
                True,
                level,
                cfg,
                sz_dec,
                mid_px,
                hl_equity=hl_eq,
                signal_equity=sig.signal_equity,
            )
            if sized is None:
                self._log(f"{self._tag(cfg)} {err}")
                results.append({"ticket": level.ticket, "ok": False, "error": err})
                continue

            try:
                res = self._hl.place_limit_with_tpsl(
                    coin=sized.hl_coin,
                    is_buy=sized.is_buy,
                    sz=sized.sz,
                    entry_px=sized.entry_px,
                    sl_px=sized.sl_px,
                    tp_px=sized.tp_px,
                    sz_decimals=sized.sz_decimals,
                    leverage=sized.leverage,
                )
            except Exception as exc:
                self._log(f"{self._tag(cfg)} ERROR placing limit {sized.hl_coin} #{sized.mt5_ticket}: {exc}")
                results.append({"ticket": sized.mt5_ticket, "ok": False, "error": str(exc)})
                continue
            side = "BUY LIMIT" if sized.is_buy else "SELL LIMIT"
            if res.get("ok"):
                self._orders_executed += 1
                self._tracked[sized.mt5_ticket] = TrackedTicket(
                    mt5_ticket=sized.mt5_ticket,
                    hl_coin=sized.hl_coin,
                    is_buy=sized.is_buy,
                    sz=sized.sz,
                    entry_px=sized.entry_px,
                    sl_px=sized.sl_px,
                    tp_px=sized.tp_px,
                    is_limit=True,
                    entry_oid=res.get("entry_oid"),
                    sl_oid=res.get("sl_oid"),
                    tp_oid=res.get("tp_oid"),
                    filled=False,
                )
                self._log(
                    f"{self._tag(cfg)} {side} {sized.hl_coin} sz={sized.sz} "
                    f"(${sized.notional_usd:,.2f}) @ {sized.entry_px} "
                    f"SL={sized.sl_px or '-'} TP={sized.tp_px or '-'} "
                    f"[MT5 #{sized.mt5_ticket} -> HL oid={res.get('entry_oid')}]"
                )
            else:
                self._log(
                    f"{self._tag(cfg)} FAILED {side} {sized.hl_coin} #{sized.mt5_ticket}: "
                    f"{res.get('errors') or res}"
                )
            results.append(
                {
                    "ticket": sized.mt5_ticket,
                    "coin": sized.hl_coin,
                    "sz": sized.sz,
                    "notional_usd": sized.notional_usd,
                    "entry_px": sized.entry_px,
                    "sl_px": sized.sl_px,
                    "tp_px": sized.tp_px,
                    **res,
                }
            )

        self._persist()
        return {"ok": any(r.get("ok") for r in results), "event": sig.event, "results": results}

    def _handle_market_open(self, sig: ParsedSignal, cfg: ExecutorConfig) -> dict[str, Any]:
        rule = resolve_symbol_rule(sig.symbol, cfg)
        if rule is None:
            msg = f"Skipped {sig.event} {sig.symbol}: not mapped/whitelisted."
            self._log(msg)
            return {"ok": False, "error": msg}

        sz_dec = self._hl.get_sz_decimals(rule.hl_coin)
        mid_px = self._hl.get_mid_price(rule.hl_coin)
        hl_eq = self._fetch_hl_equity_if_needed(sig, cfg)

        # On one-way Hyperliquid, if MT5 flipped direction and OPEN arrived before the delayed
        # CLOSE for the previous side, flatten the old opposite position first so sizes never net.
        self._flatten_opposite_position_before_flip(rule.hl_coin, sig.is_buy, sz_dec, cfg)

        results: list[dict[str, Any]] = []
        for level in sig.levels:
            sized, err = translate_level_to_hl_order(
                sig.symbol,
                sig.is_buy,
                False,
                level,
                cfg,
                sz_dec,
                mid_px,
                hl_equity=hl_eq,
                signal_equity=sig.signal_equity,
            )
            if sized is None:
                self._log(f"{self._tag(cfg)} {err}")
                results.append({"ticket": level.ticket, "ok": False, "error": err})
                continue

            try:
                res = self._hl.place_market_with_tpsl(
                    coin=sized.hl_coin,
                    is_buy=sized.is_buy,
                    sz=sized.sz,
                    sl_px=sized.sl_px,
                    tp_px=sized.tp_px,
                    sz_decimals=sized.sz_decimals,
                    leverage=sized.leverage,
                )
            except Exception as exc:
                self._log(f"{self._tag(cfg)} ERROR placing market {sized.hl_coin} #{sized.mt5_ticket}: {exc}")
                results.append({"ticket": sized.mt5_ticket, "ok": False, "error": str(exc)})
                continue
            side = "BUY" if sized.is_buy else "SELL"
            if res.get("ok"):
                self._orders_executed += 1
                actual_sz = float(res.get("filled_sz") or sized.sz)
                self._tracked[sized.mt5_ticket] = TrackedTicket(
                    mt5_ticket=sized.mt5_ticket,
                    hl_coin=sized.hl_coin,
                    is_buy=sized.is_buy,
                    sz=actual_sz,
                    entry_px=sized.entry_px,
                    sl_px=sized.sl_px,
                    tp_px=sized.tp_px,
                    is_limit=False,
                    entry_oid=res.get("entry_oid"),
                    sl_oid=res.get("sl_oid"),
                    tp_oid=res.get("tp_oid"),
                    filled=True,
                )
                partial_note = (
                    f" (partial fill: {actual_sz} of {sized.sz})"
                    if actual_sz != sized.sz
                    else ""
                )
                self._log(
                    f"{self._tag(cfg)} MARKET {side} {sized.hl_coin} sz={actual_sz} "
                    f"(${round(actual_sz * sized.entry_px, 2):,.2f}){partial_note} "
                    f"SL={sized.sl_px or '-'} TP={sized.tp_px or '-'} "
                    f"[MT5 #{sized.mt5_ticket}]"
                )
            else:
                self._log(
                    f"{self._tag(cfg)} FAILED MARKET {side} {sized.hl_coin} #{sized.mt5_ticket}: "
                    f"{res.get('errors') or res}"
                )
            results.append(
                {
                    "ticket": sized.mt5_ticket,
                    "coin": sized.hl_coin,
                    "sz": sized.sz,
                    "notional_usd": sized.notional_usd,
                    "entry_px": sized.entry_px,
                    "sl_px": sized.sl_px,
                    "tp_px": sized.tp_px,
                    **res,
                }
            )

        self._persist()
        return {"ok": any(r.get("ok") for r in results), "event": sig.event, "results": results}

    def _handle_limit_filled(self, sig: ParsedSignal, cfg: ExecutorConfig) -> dict[str, Any]:
        untracked_levels: list[SignalLevel] = []
        marked = 0
        for level in sig.levels:
            tracked = self._tracked.get(level.ticket)
            if tracked is not None:
                tracked.filled = True
                marked += 1
                self._log(
                    f"{self._tag(cfg)} Limit MT5 #{level.ticket} ({tracked.hl_coin}) marked FILLED "
                    "(already placed on HL — no duplicate order sent)."
                )
            else:
                untracked_levels.append(level)

        if marked:
            self._persist()

        if untracked_levels and cfg.open_if_limit_missed:
            sub_sig = ParsedSignal(
                event="GRID_OPEN" if len(untracked_levels) > 1 else "OPEN",
                symbol=sig.symbol,
                action="BUY" if sig.is_buy else "SELL",
                is_buy=sig.is_buy,
                is_limit=False,
                levels=tuple(untracked_levels),
                signal_equity=sig.signal_equity,
                signal_balance=sig.signal_balance,
                currency=sig.currency,
                raw_fields=sig.raw_fields,
            )
            return self._handle_market_open(sub_sig, cfg)

        if untracked_levels:
            self._log(
                f"{self._tag(cfg)} Ignored {sig.event} for untracked ticket(s) "
                f"{[l.ticket for l in untracked_levels]} (enable 'Open if limit missed' to market-enter)."
            )
        return {"ok": True, "event": sig.event, "marked_filled": marked}

    def _handle_limit_modify(self, sig: ParsedSignal, cfg: ExecutorConfig) -> dict[str, Any]:
        cancels: list[tuple[str, int]] = []
        levels_to_replace: list[SignalLevel] = []

        for level in sig.levels:
            tracked = self._tracked.get(level.ticket)
            if tracked is not None:
                for oid in (tracked.entry_oid, tracked.sl_oid, tracked.tp_oid):
                    if oid is not None:
                        cancels.append((tracked.hl_coin, oid))
                # Preserve original translated size if the modify signal omits LOTS
                eff_lot = level.lots
                if eff_lot is None:
                    rule = resolve_symbol_rule(sig.symbol, cfg)
                    if rule and rule.contract_size > 0 and cfg.size_multiplier > 0:
                        eff_lot = tracked.sz / (rule.contract_size * cfg.size_multiplier)
                levels_to_replace.append(
                    SignalLevel(
                        ticket=level.ticket,
                        entry=level.entry,
                        sl=level.sl,
                        tp=level.tp,
                        lots=eff_lot,
                    )
                )
            else:
                levels_to_replace.append(level)

        if cancels:
            self._hl.cancel_orders(cancels)
            self._log(f"{self._tag(cfg)} Cancelled {len(cancels)} old HL order(s) for limit update.")

        replace_sig = ParsedSignal(
            event="GRID_LIMIT_NEW" if len(levels_to_replace) > 1 else "LIMIT_NEW",
            symbol=sig.symbol,
            action=sig.action,
            is_buy=sig.is_buy,
            is_limit=True,
            levels=tuple(levels_to_replace),
            signal_equity=sig.signal_equity,
            signal_balance=sig.signal_balance,
            currency=sig.currency,
            raw_fields=sig.raw_fields,
        )
        return self._handle_limit_new(replace_sig, cfg)

    def _match_child_triggers(
        self, coin: str, tickets: list[TrackedTicket]
    ) -> list[tuple[str, int]]:
        """Find live unowned trigger OIDs on HL matching closed/cancelled normalTpsl limit tickets."""
        if not hasattr(self._hl, "get_open_triggers"):
            return []
        need_lookup = [
            t
            for t in tickets
            if (t.sl_px > 0 and t.sl_oid is None) or (t.tp_px > 0 and t.tp_oid is None)
        ]
        if not need_lookup:
            return []
        other_owned_oids = {
            oid
            for t in self._tracked.values()
            if t.hl_coin == coin
            for oid in (t.entry_oid, t.sl_oid, t.tp_oid)
            if oid is not None
        }
        live = self._hl.get_open_triggers(coin)
        matched: list[tuple[str, int]] = []
        used_oids: set[int] = set()
        for ticket in need_lookup:
            closing_is_buy = not ticket.is_buy
            sz_tol = max(1e-6, ticket.sz * 0.05)
            targets = [p for p in (ticket.sl_px, ticket.tp_px) if p > 0]
            for trig in live:
                oid = trig["oid"]
                if oid in other_owned_oids or oid in used_oids:
                    continue
                if trig.get("is_buy") != closing_is_buy:
                    continue
                if abs(float(trig.get("sz", 0.0)) - ticket.sz) > sz_tol:
                    continue
                tpx = float(trig.get("trigger_px", 0.0))
                if any(abs(tpx - target) <= max(0.2, target * 0.001) for target in targets):
                    matched.append((coin, oid))
                    used_oids.add(oid)
        return matched

    def _handle_limit_cancel(self, sig: ParsedSignal, cfg: ExecutorConfig) -> dict[str, Any]:
        cancels: list[tuple[str, int]] = []
        removed: list[int] = []
        popped_limits: list[TrackedTicket] = []
        for level in sig.levels:
            tracked = self._tracked.pop(level.ticket, None)
            if tracked is not None:
                removed.append(level.ticket)
                popped_limits.append(tracked)
                for oid in (tracked.entry_oid, tracked.sl_oid, tracked.tp_oid):
                    if oid is not None:
                        cancels.append((tracked.hl_coin, oid))

        res = self._hl.cancel_orders(cancels)
        ghost_closed = 0
        failed_oids = set(res.get("failed_oids") or [])

        # Ghost-fill protection: if MT5 cancelled a limit order whose HL entry_oid could NOT be
        # cancelled (already filled on HL due to price/spread difference!), detect and close any
        # unwanted excess position on HL + clean up its activated child TP/SL triggers.
        if not cfg.dry_run and failed_oids:
            maybe_filled = [t for t in popped_limits if t.entry_oid in failed_oids]
            grouped: dict[tuple[str, bool], list[TrackedTicket]] = {}
            for t in maybe_filled:
                grouped.setdefault((t.hl_coin, t.is_buy), []).append(t)

            for (coin, is_buy), group in grouped.items():
                sz_dec = self._hl.get_sz_decimals(coin)
                live_szi = self._hl.get_signed_position_size(coin)
                if live_szi is None:
                    for t in group:
                        t.filled = True
                        self._tracked[t.mt5_ticket] = t
                    self._log(
                        f"{self._tag(cfg)} WARNING: HL cancel failed for MT5 limit(s) "
                        f"{[t.mt5_ticket for t in group]} ({coin}) and live position state was "
                        "unavailable — kept tracked in case HL filled it."
                    )
                    continue

                live_same_dir_sz = live_szi if is_buy else -live_szi
                expected_remaining_filled = round_hl_size(
                    sum(
                        t.sz
                        for t in self._tracked.values()
                        if t.hl_coin == coin and t.is_buy == is_buy and t.filled
                    ),
                    sz_dec,
                )
                excess_sz = round_hl_size(max(0.0, live_same_dir_sz - expected_remaining_filled), sz_dec)
                group_sz = round_hl_size(sum(t.sz for t in group), sz_dec)
                close_sz = min(excess_sz, group_sz)
                if close_sz > 0.0:
                    close_res = self._hl.market_close(
                        coin, sz=close_sz, sz_decimals=sz_dec, expected_is_buy=is_buy
                    )
                    if close_res.get("ok"):
                        ghost_closed += 1
                        self._orders_executed += 1
                        remaining_any = any(t.hl_coin == coin for t in self._tracked.values())
                        child_cancels = (
                            self._hl.get_open_trigger_oids(coin)
                            if not remaining_any
                            else self._match_child_triggers(coin, group)
                        )
                        if child_cancels:
                            self._hl.cancel_orders(child_cancels)
                        self._log(
                            f"{self._tag(cfg)} MT5 cancelled limit(s) {[t.mt5_ticket for t in group]}, "
                            f"but HL had already filled {close_sz} {coin} — auto-closed orphan position "
                            f"and cancelled {len(child_cancels)} child trigger(s)."
                        )
                    else:
                        for t in group:
                            t.filled = True
                            self._tracked[t.mt5_ticket] = t
                        self._log(
                            f"{self._tag(cfg)} FAILED to auto-close ghost-filled limit(s) "
                            f"{[t.mt5_ticket for t in group]} ({coin} sz={close_sz}): "
                            f"{close_res.get('errors') or close_res} (SL/TP triggers kept active!)"
                        )

        if removed:
            self._persist()
            if not ghost_closed:
                self._log(
                    f"{self._tag(cfg)} Cancelled {len(cancels)} HL order(s) for MT5 limit(s) {removed}."
                )
        else:
            self._log(f"{self._tag(cfg)} {sig.event}: no tracked HL orders matched.")
        return {
            "ok": bool(res.get("ok", True)) or ghost_closed > 0,
            "event": sig.event,
            "cancelled": len(cancels),
            "ghost_closed": ghost_closed,
        }

    def _handle_position_modify(self, sig: ParsedSignal, cfg: ExecutorConfig) -> dict[str, Any]:
        rule = resolve_symbol_rule(sig.symbol, cfg)
        if rule is None:
            return {"ok": False, "error": f"Symbol '{sig.symbol}' not mapped."}

        sz_dec = self._hl.get_sz_decimals(rule.hl_coin)
        cancels: list[tuple[str, int]] = []
        updated = 0

        for level in sig.levels:
            tracked = self._tracked.get(level.ticket)
            if tracked is None:
                continue
            for oid in (tracked.sl_oid, tracked.tp_oid):
                if oid is not None:
                    cancels.append((tracked.hl_coin, oid))
            tracked.sl_oid = None
            tracked.tp_oid = None

        modifying_tickets = {lvl.ticket for lvl in sig.levels}
        if not cancels:
            # Only clean up unowned live triggers (never cancel TP/SL owned by other tracked tickets)
            other_owned_oids = {
                oid
                for tk, t in self._tracked.items()
                if tk not in modifying_tickets and t.hl_coin == rule.hl_coin
                for oid in (t.entry_oid, t.sl_oid, t.tp_oid)
                if oid is not None
            }
            for coin_c, oid_c in self._hl.get_open_trigger_oids(rule.hl_coin):
                if oid_c not in other_owned_oids:
                    cancels.append((coin_c, oid_c))

        if cancels:
            self._hl.cancel_orders(cancels)

        results: list[dict[str, Any]] = []
        for level in sig.levels:
            tracked = self._tracked.get(level.ticket)
            pos_sz = tracked.sz if tracked is not None else self._hl.get_position_size(rule.hl_coin)
            if pos_sz <= 0:
                self._log(
                    f"{self._tag(cfg)} Skipping {sig.event} #{level.ticket} ({rule.hl_coin}): "
                    "no tracked or live HL position size."
                )
                continue

            sl_px = round_hl_price(level.sl, sz_dec) if level.sl > 0 else 0.0
            tp_px = round_hl_price(level.tp, sz_dec) if level.tp > 0 else 0.0
            res = self._hl.place_tpsl_triggers(
                coin=rule.hl_coin,
                position_is_buy=sig.is_buy,
                sz=pos_sz,
                sl_px=sl_px,
                tp_px=tp_px,
                sz_decimals=sz_dec,
            )
            if res.get("ok"):
                updated += 1
                if tracked is not None:
                    tracked.sl_px = sl_px
                    tracked.tp_px = tp_px
                    tracked.sl_oid = res.get("sl_oid")
                    tracked.tp_oid = res.get("tp_oid")
                self._log(
                    f"{self._tag(cfg)} Updated TP/SL on {rule.hl_coin} sz={pos_sz}: "
                    f"SL={sl_px or '-'} TP={tp_px or '-'} [MT5 #{level.ticket}]"
                )
            results.append({"ticket": level.ticket, **res})

        if updated or cancels:
            self._persist()
        return {"ok": True, "event": sig.event, "updated": updated, "results": results}

    def _handle_partial_close(self, sig: ParsedSignal, cfg: ExecutorConfig) -> dict[str, Any]:
        rule = resolve_symbol_rule(sig.symbol, cfg)
        if rule is None:
            return {"ok": False, "error": f"Symbol '{sig.symbol}' not mapped."}

        level = sig.levels[0]
        sz_dec = self._hl.get_sz_decimals(rule.hl_coin)
        tracked = self._tracked.get(level.ticket)

        close_sz = 0.0
        if sig.lots_delta is not None and sig.lots_delta > 0:
            hl_eq = self._fetch_hl_equity_if_needed(sig, cfg)
            mult = compute_effective_multiplier(cfg, hl_eq, sig.signal_equity)
            close_sz = round_hl_size(sig.lots_delta * rule.contract_size * mult, sz_dec)
        elif sig.close_pct is not None and sig.close_pct > 0:
            base_sz = tracked.sz if tracked is not None else self._hl.get_position_size(rule.hl_coin)
            close_sz = round_hl_size(base_sz * (sig.close_pct / 100.0), sz_dec)

        if close_sz <= 0:
            msg = f"Partial close #{level.ticket} ({rule.hl_coin}): computed close size is 0."
            self._log(f"{self._tag(cfg)} {msg}")
            return {"ok": False, "error": msg}

        res = self._hl.market_close(
            rule.hl_coin, sz=close_sz, sz_decimals=sz_dec, expected_is_buy=sig.is_buy
        )
        if res.get("skipped"):
            self._log(f"{self._tag(cfg)} {res.get('note')}")
            return {"ok": True, "event": sig.event, "skipped": True, **res}
        if res.get("ok"):
            self._orders_executed += 1
            if tracked is not None:
                tracked.sz = round_hl_size(max(0.0, tracked.sz - close_sz), sz_dec)
                if tracked.sz <= 0:
                    del self._tracked[level.ticket]
                self._persist()
            self._log(
                f"{self._tag(cfg)} PARTIAL CLOSE {rule.hl_coin} closed_sz={close_sz} [MT5 #{level.ticket}]"
            )
        return {"ok": bool(res.get("ok")), "event": sig.event, "closed_sz": close_sz, **res}

    def _handle_scale_in(self, sig: ParsedSignal, cfg: ExecutorConfig) -> dict[str, Any]:
        rule = resolve_symbol_rule(sig.symbol, cfg)
        if rule is None:
            return {"ok": False, "error": f"Symbol '{sig.symbol}' not mapped."}

        level = sig.levels[0]
        sz_dec = self._hl.get_sz_decimals(rule.hl_coin)
        tracked = self._tracked.get(level.ticket)

        add_lot = sig.lots_delta
        if add_lot is None and sig.add_pct is not None and tracked is not None and cfg.size_multiplier > 0:
            add_sz = round_hl_size(tracked.sz * (sig.add_pct / 100.0), sz_dec)
            add_lot = add_sz / (rule.contract_size * cfg.size_multiplier)

        sub_sig = ParsedSignal(
            event="OPEN",
            symbol=sig.symbol,
            action=sig.action,
            is_buy=sig.is_buy,
            is_limit=False,
            levels=(SignalLevel(level.ticket, level.entry, level.sl, level.tp, add_lot),),
            signal_equity=sig.signal_equity,
            signal_balance=sig.signal_balance,
            currency=sig.currency,
            raw_fields=sig.raw_fields,
        )
        return self._handle_market_open(sub_sig, cfg)

    def _handle_close(self, sig: ParsedSignal, cfg: ExecutorConfig) -> dict[str, Any]:
        rule = resolve_symbol_rule(sig.symbol, cfg)
        if rule is None:
            return {"ok": False, "error": f"Symbol '{sig.symbol}' not mapped."}

        sz_dec = self._hl.get_sz_decimals(rule.hl_coin)
        cancels: list[tuple[str, int]] = []
        total_tracked_sz = 0.0
        matched_tickets: list[int] = []
        popped_tracked: list[TrackedTicket] = []

        for level in sig.levels:
            tracked = self._tracked.pop(level.ticket, None)
            if tracked is not None:
                popped_tracked.append(tracked)
                matched_tickets.append(level.ticket)
                total_tracked_sz += tracked.sz
                for oid in (tracked.entry_oid, tracked.sl_oid, tracked.tp_oid):
                    if oid is not None:
                        cancels.append((tracked.hl_coin, oid))

        # Only count remaining filled same-direction tracked tickets for reconciliation
        remaining_same_dir_tickets = [
            t
            for t in self._tracked.values()
            if t.hl_coin == rule.hl_coin and t.is_buy == sig.is_buy and t.filled
        ]
        expected_remaining_sz = round_hl_size(
            sum(t.sz for t in remaining_same_dir_tickets), sz_dec
        )
        remaining_any_dir = any(t.hl_coin == rule.hl_coin for t in self._tracked.values())
        if not remaining_any_dir:
            live_triggers = self._hl.get_open_trigger_oids(rule.hl_coin)
            existing_set = set(cancels)
            for item in live_triggers:
                if item not in existing_set:
                    cancels.append(item)
        elif popped_tracked:
            # Also locate & clean up activated normalTpsl child triggers for closed filled limits
            # so they don't stay orphaned and reduce other still-open tickets early.
            child_triggers = self._match_child_triggers(rule.hl_coin, popped_tracked)
            existing_set = set(cancels)
            for item in child_triggers:
                if item not in existing_set:
                    cancels.append(item)

        # Safety: close the position FIRST, and ONLY cancel SL/TP triggers if the close succeeded
        # (or position is confirmed flat) — never leave an open position naked with no stop-loss!
        if not cfg.dry_run:
            # If MT5 closed via TP/SL and HL also had a resting TP/SL on that ticket, wait briefly
            # so a simultaneous HL trigger fill settles in clearinghouseState before checking size.
            reason = str(sig.raw_fields.get("REASON", "")).strip().upper()
            has_matching_hl_trigger = any(
                (reason == "TP" and t.tp_px > 0) or (reason == "SL" and t.sl_px > 0)
                for t in popped_tracked
            )
            if self._close_settle_delay_s > 0.0 and has_matching_hl_trigger:
                time.sleep(self._close_settle_delay_s)

            live_szi = self._hl.get_signed_position_size(rule.hl_coin)
            if live_szi is not None:
                stale_cancels = self._prune_stale_filled_tickets(rule.hl_coin, live_szi, cfg)
                if stale_cancels:
                    existing_set = set(cancels)
                    for item in stale_cancels:
                        if item not in existing_set:
                            cancels.append(item)
                    remaining_same_dir_tickets = [
                        t
                        for t in self._tracked.values()
                        if t.hl_coin == rule.hl_coin and t.is_buy == sig.is_buy and t.filled
                    ]
                    expected_remaining_sz = round_hl_size(
                        sum(t.sz for t in remaining_same_dir_tickets), sz_dec
                    )
            if live_szi is None:
                self._log(
                    f"{self._tag(cfg)} Warning: could not verify live HL position for {rule.hl_coin} "
                    "— sending reduce-only close directly (SL/TP kept until close confirms)."
                )
                close_sz = round_hl_size(total_tracked_sz, sz_dec) if total_tracked_sz > 0 else None
            else:
                live_same_dir_sz = live_szi if sig.is_buy else -live_szi
                if live_same_dir_sz <= 0.0:
                    if cancels:
                        self._hl.cancel_orders(cancels)
                    self._persist()
                    msg = (
                        f"Skipped {'BUY' if sig.is_buy else 'SELL'} close on {rule.hl_coin}: "
                        f"live HL position is already flat or opposite (szi={live_szi})."
                    )
                    self._log(f"{self._tag(cfg)} {msg}")
                    return {"ok": True, "event": sig.event, "coin": rule.hl_coin, "skipped": True, "note": msg}

                if expected_remaining_sz <= 0.0:
                    close_sz = None  # Close entire remaining HL position cleanly
                else:
                    needed_sz = round_hl_size(max(0.0, live_same_dir_sz - expected_remaining_sz), sz_dec)
                    if needed_sz <= 0.0:
                        if cancels:
                            self._hl.cancel_orders(cancels)
                        self._persist()
                        msg = (
                            f"Skipped CLOSE {rule.hl_coin} [MT5 tickets={matched_tickets or [l.ticket for l in sig.levels]}]: "
                            f"HL position already at {live_same_dir_sz} (<= expected remaining {expected_remaining_sz}, "
                            "likely already closed by HL TP/SL)."
                        )
                        self._log(f"{self._tag(cfg)} {msg}")
                        return {"ok": True, "event": sig.event, "coin": rule.hl_coin, "skipped": True, "note": msg}
                    close_sz = min(needed_sz, round_hl_size(total_tracked_sz, sz_dec)) if total_tracked_sz > 0 else needed_sz
                    # Hyperliquid rejects PARTIAL closes under $10 notional (full closes are always allowed).
                    # Never leave a closed MT5 ticket in _tracked as a zombie when only sub-$10 dust remains;
                    # drop it from _tracked so the next/final close sweeps the dust cleanly.
                    ref_px = self._hl.get_mid_price(rule.hl_coin) or (
                        popped_tracked[0].entry_px if popped_tracked else 0.0
                    )
                    if ref_px and (close_sz * ref_px) < 10.0:
                        if cancels:
                            self._hl.cancel_orders(cancels)
                        self._persist()
                        msg = (
                            f"Deferred sub-$10 partial close on {rule.hl_coin} "
                            f"(sz={close_sz}, ~${close_sz * ref_px:.2f} < $10 HL minimum) for "
                            f"MT5 tickets={matched_tickets or [l.ticket for l in sig.levels]} — "
                            "removed from tracker so remaining ticket(s) sweep dust on close."
                        )
                        self._log(f"{self._tag(cfg)} {msg}")
                        return {"ok": True, "event": sig.event, "coin": rule.hl_coin, "skipped": True, "note": msg}
        else:
            close_sz = (
                round_hl_size(total_tracked_sz, sz_dec)
                if (expected_remaining_sz > 0.0 and total_tracked_sz > 0)
                else None
            )

        res = self._hl.market_close(
            rule.hl_coin, sz=close_sz, sz_decimals=sz_dec, expected_is_buy=sig.is_buy
        )
        if res.get("skipped"):
            if cancels:
                self._hl.cancel_orders(cancels)
            self._persist()
            self._log(f"{self._tag(cfg)} {res.get('note')}")
            return {"ok": True, "event": sig.event, "coin": rule.hl_coin, "skipped": True, **res}
        if res.get("ok"):
            if cancels:
                self._hl.cancel_orders(cancels)
            self._orders_executed += 1
            self._persist()
            actual_closed = res.get("closed_sz", close_sz)
            sz_desc = f"sz={actual_closed}" if actual_closed is not None else "FULL position"
            self._log(
                f"{self._tag(cfg)} CLOSE {rule.hl_coin} ({sz_desc}) "
                f"[MT5 tickets={matched_tickets or [l.ticket for l in sig.levels]}]"
            )
        else:
            errors_list = [str(e) for e in (res.get("errors") or [])]
            is_min_notional_partial = (
                expected_remaining_sz > 0.0
                and any("minimum value" in e.lower() for e in errors_list)
            )
            if is_min_notional_partial:
                # Partial close rejected only because remaining dust < $10 HL floor:
                # do NOT restore closed MT5 ticket as a zombie (it will never close again on MT5).
                if cancels:
                    self._hl.cancel_orders(cancels)
                self._persist()
                msg = (
                    f"Deferred sub-$10 partial close on {rule.hl_coin} "
                    f"[MT5 tickets={matched_tickets or [l.ticket for l in sig.levels]}] "
                    f"({errors_list[0]}) — removed from tracker so remaining ticket(s) sweep dust."
                )
                self._log(f"{self._tag(cfg)} {msg}")
                return {"ok": True, "event": sig.event, "coin": rule.hl_coin, "skipped": True, "note": msg}
            # Keep SL/TP triggers alive & restore tracked tickets if close failed!
            for t in popped_tracked:
                self._tracked[t.mt5_ticket] = t
            self._log(
                f"{self._tag(cfg)} FAILED CLOSE {rule.hl_coin} "
                f"[MT5 tickets={matched_tickets or [l.ticket for l in sig.levels]}]: "
                f"{res.get('errors') or res} (SL/TP triggers kept active!)"
            )
        return {
            "ok": bool(res.get("ok")),
            "event": sig.event,
            "coin": rule.hl_coin,
            "close_sz": close_sz,
            **res,
        }
