from __future__ import annotations

import json
import os
import stat
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

PROJECT_ROOT = Path(__file__).resolve().parent.parent
PUBLISHER_ROOT = PROJECT_ROOT.parent / "mt5-telegram-publisher"
sys.path.insert(0, str(PROJECT_ROOT))

from config_store import load_config, save_config  # noqa: E402
from executor_engine import ExecutionEngine  # noqa: E402
from hl_client import (  # noqa: E402
    HyperliquidClient,
    extract_oid,
    extract_order_errors,
    extract_order_statuses,
)
from models import ExecutorConfig, SignalLevel, SymbolRule, sanitize_session_name  # noqa: E402
from signal_parser import parse_machine_signal  # noqa: E402
from sizing import (  # noqa: E402
    collect_perp_dexs,
    resolve_symbol_rule,
    round_hl_price,
    round_hl_size,
    translate_level_to_hl_order,
)
from web_app import ExecutorController, create_server, run_web_ui  # noqa: E402


class MockHLClient(HyperliquidClient):
    """Offline mock Hyperliquid client for deterministic unit & lifecycle tests."""

    def __init__(self, equity: float = 2000.0):
        super().__init__(log_fn=lambda _: None)
        self.mock_equity = equity
        self.mock_mids = {"BTC": 95000.0, "ETH": 3200.0, "xyz:GOLD": 2650.0, "SOL": 180.0}
        self.mock_decimals = {"BTC": 5, "ETH": 4, "xyz:GOLD": 3, "SOL": 2}
        self.calls: list[tuple[str, dict]] = []

    def get_sz_decimals(self, coin: str) -> int:
        return self.mock_decimals.get(coin, 3)

    def get_mid_price(self, coin: str):
        return self.mock_mids.get(coin)

    def get_account_equity(self):
        return self.mock_equity

    def place_limit_with_tpsl(self, **kwargs):
        res = super().place_limit_with_tpsl(**kwargs)
        self.calls.append(("limit", kwargs))
        return res

    def place_market_with_tpsl(self, **kwargs):
        res = super().place_market_with_tpsl(**kwargs)
        self.calls.append(("market", kwargs))
        return res

    def place_tpsl_triggers(self, **kwargs):
        res = super().place_tpsl_triggers(**kwargs)
        self.calls.append(("tpsl", kwargs))
        return res

    def cancel_orders(self, cancels):
        res = super().cancel_orders(cancels)
        self.calls.append(("cancel", {"cancels": list(cancels)}))
        return res

    def market_close(self, coin, sz, sz_decimals, expected_is_buy=None):
        res = super().market_close(coin, sz, sz_decimals, expected_is_buy=expected_is_buy)
        self.calls.append(("close", {"coin": coin, "sz": sz, "expected_is_buy": expected_is_buy}))
        return res


class TestHyperliquidRoundingAndSizing(unittest.TestCase):
    def test_hl_price_and_size_rounding(self):
        self.assertEqual(round_hl_price(105432.75, 5), 105433.0)  # >= 100k integer rule
        self.assertEqual(round_hl_price(95123.45, 5), 95123.0)    # 5 sig figs
        self.assertEqual(round_hl_price(2650.345, 3), 2650.3)     # 5 sig figs, <= 3 dec
        self.assertEqual(round_hl_price(0.00123456, 0), 0.001235) # max 6 dec
        self.assertEqual(round_hl_size(0.123456, 4), 0.1235)

    def test_lot_to_notional_and_multiplier_and_equity_scaling(self):
        cfg = ExecutorConfig(
            size_multiplier=0.1,
            scale_by_equity=False,
            min_notional_usd=10.5,
            max_notional_usd=10000.0,
        )
        # XAUUSD -> xyz:GOLD (GOLD-USDC HIP-3 perp, contract_size=100): 0.10 lots * 100 * 0.1 = 1.0 oz ($2,650 notional)
        lvl = SignalLevel(ticket=101, entry=2650.0, sl=2620.0, tp=2680.0, lots=0.10)
        sized, err = translate_level_to_hl_order("XAUUSD", True, True, lvl, cfg, sz_decimals=3, mid_px=2650.0)
        self.assertEqual(err, "")
        self.assertIsNotNone(sized)
        self.assertEqual(sized.hl_coin, "xyz:GOLD")
        self.assertEqual(sized.sz, 1.0)
        self.assertEqual(sized.notional_usd, 2650.0)
        self.assertIn("xyz", collect_perp_dexs(cfg))

        # Friendly UI alias GOLD-USDC also resolves to xyz:GOLD
        cfg_alias = ExecutorConfig(symbol_rules=(SymbolRule("XAUUSD", "GOLD-USDC", 100.0),))
        self.assertEqual(resolve_symbol_rule("XAUUSD", cfg_alias).hl_coin, "xyz:GOLD")
        self.assertEqual(collect_perp_dexs(cfg_alias), ["", "xyz"])

        # Broker suffix stripping: BTCUSD.pro -> BTC
        rule = resolve_symbol_rule("BTCUSD.pro", cfg)
        self.assertIsNotNone(rule)
        self.assertEqual(rule.hl_coin, "BTC")

        # Equity-ratio scaling: HL equity $2,000 / Signal equity $10,000 * 1.5x = 0.30x
        cfg_eq = ExecutorConfig(size_multiplier=1.5, scale_by_equity=True, max_notional_usd=50000.0)
        btc_lvl = SignalLevel(ticket=102, entry=95000.0, sl=92000.0, tp=99000.0, lots=0.50)
        sized_eq, err_eq = translate_level_to_hl_order(
            "BTCUSD", True, False, btc_lvl, cfg_eq, sz_decimals=5, mid_px=95000.0,
            hl_equity=2000.0, signal_equity=10000.0,
        )
        self.assertEqual(err_eq, "")
        self.assertAlmostEqual(sized_eq.sz, 0.15, places=5)  # 0.50 * 1.0 * 0.30 = 0.15 BTC
        self.assertEqual(sized_eq.notional_usd, 14250.0)

    def test_safety_caps_and_whitelist(self):
        cfg = ExecutorConfig(
            size_multiplier=1.0,
            min_notional_usd=10.5,
            max_notional_usd=1000.0,
            strict_symbol_whitelist=True,
        )
        # Exceeds max notional cap ($5000 > $1000)
        big = SignalLevel(ticket=1, entry=95000.0, sl=0.0, tp=0.0, lots=0.1)
        sized, err = translate_level_to_hl_order("BTCUSD", True, True, big, cfg, sz_decimals=5, mid_px=95000.0)
        self.assertIsNone(sized)
        self.assertIn("exceeds max_notional_usd", err)

        # Below min notional ($4.75 < $10.50)
        tiny = SignalLevel(ticket=2, entry=95000.0, sl=0.0, tp=0.0, lots=0.00005)
        sized2, err2 = translate_level_to_hl_order("BTCUSD", True, True, tiny, cfg, sz_decimals=5, mid_px=95000.0)
        self.assertIsNone(sized2)
        self.assertIn("below minimum notional", err2)

        # Unlisted symbol rejected in strict whitelist mode
        unlisted = SignalLevel(ticket=3, entry=10.0, sl=0.0, tp=0.0, lots=5.0)
        sized3, err3 = translate_level_to_hl_order("PEPEUSD", True, True, unlisted, cfg, sz_decimals=1, mid_px=10.0)
        self.assertIsNone(sized3)
        self.assertIn("whitelist", err3)


class TestSignalParserAndWireCompatibility(unittest.TestCase):
    def test_ignores_chatter_and_parses_grid(self):
        self.assertIsNone(parse_machine_signal("Hello traders! Good morning"))
        self.assertIsNone(parse_machine_signal("<b>NEW TRADE EXECUTION</b>\nPair: BTCUSD"))

        grid_text = "\n".join(
            [
                "EVENT=GRID_LIMIT_NEW",
                "SYMBOL=BTCUSD",
                "ACTION=BUY_LIMIT",
                "COUNT=3",
                "ENTRY_START=95000.00",
                "ENTRY_END=94000.00",
                "ENTRIES=95000.00,94500.00,94000.00",
                "SL=92500.00",
                "SLS=92500.00,92500.00,92500.00",
                "TP_START=97000.00",
                "TP_END=96000.00",
                "TPS=97000.00,96500.00,96000.00",
                "LOTS_TOTAL=0.06",
                "LOTS_EACH=0.02,0.02,0.02",
                "EQUITY=10000.00",
                "TICKETS=501,502,503",
            ]
        )
        sig = parse_machine_signal(grid_text)
        self.assertIsNotNone(sig)
        self.assertEqual(sig.event, "GRID_LIMIT_NEW")
        self.assertTrue(sig.is_buy and sig.is_limit)
        self.assertEqual(len(sig.levels), 3)
        self.assertEqual([l.ticket for l in sig.levels], [501, 502, 503])
        self.assertEqual([l.entry for l in sig.levels], [95000.0, 94500.0, 94000.0])
        self.assertEqual([l.tp for l in sig.levels], [97000.0, 96500.0, 96000.0])
        self.assertEqual(sig.signal_equity, 10000.0)

    def test_wire_compatibility_with_mt5_publisher_clean_format(self):
        if not PUBLISHER_ROOT.exists():
            self.skipTest("Publisher repo not present")
        import importlib.util

        def _load_mod(name: str, file_path: Path):
            spec = importlib.util.spec_from_file_location(name, file_path)
            mod = importlib.util.module_from_spec(spec)
            sys.modules[name] = mod
            spec.loader.exec_module(mod)
            return mod

        # Load publisher models/clustering in isolated module namespace to verify exact wire format
        orig_models = sys.modules.get("models")
        try:
            pub_models = _load_mod("models", PUBLISHER_ROOT / "models.py")
            pub_clust = _load_mod("_pub_clustering", PUBLISHER_ROOT / "clustering.py")
            cfg = pub_models.AppConfig(clean_format=True, include_lots=True, include_bankroll=True)
            bankroll = pub_models.AccountBankroll(balance=10000.0, equity=10500.0, currency="USD")
            orders = [
                pub_models.LimitOrderState(11, "BTCUSD", pub_models.ORDER_TYPE_BUY_LIMIT, 0.02, 95000.0, 92000.0, 98000.0, digits=2),
                pub_models.LimitOrderState(12, "BTCUSD", pub_models.ORDER_TYPE_BUY_LIMIT, 0.02, 94000.0, 92000.0, 97000.0, digits=2),
            ]
            wire_text, _ = pub_clust.format_limit_new_signal(orders, cfg, bankroll=bankroll)
        finally:
            if orig_models is not None:
                sys.modules["models"] = orig_models

        parsed = parse_machine_signal(wire_text)
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed.event, "GRID_LIMIT_NEW")
        self.assertEqual(len(parsed.levels), 2)
        self.assertEqual(parsed.signal_equity, 10500.0)
        self.assertEqual([l.lots for l in parsed.levels], [0.02, 0.02])


class TestExecutionEngineLifecycle(unittest.TestCase):
    def test_full_grid_limit_fill_modify_partial_close_cancel_close_and_persistence(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            state_path = Path(tmpdir) / "state.json"
            hl = MockHLClient(equity=10000.0)
            logs: list[str] = []
            engine = ExecutionEngine(hl, log_fn=logs.append, state_path=state_path)
            cfg = ExecutorConfig(
                network="testnet",
                dry_run=True,
                size_multiplier=2.0,
                max_notional_usd=50000.0,
            )
            engine.configure(cfg)

            # 1. Place 2-level BTC grid limit (0.01 lots each * 2.0x = 0.02 BTC each)
            grid_msg = "\n".join(
                [
                    "EVENT=GRID_LIMIT_NEW",
                    "SYMBOL=BTCUSD",
                    "ACTION=BUY_LIMIT",
                    "COUNT=2",
                    "ENTRIES=95000.00,94000.00",
                    "SL=92000.00",
                    "SLS=92000.00,92000.00",
                    "TP_START=98000.00",
                    "TP_END=97000.00",
                    "TPS=98000.00,97000.00",
                    "LOTS_EACH=0.01,0.01",
                    "TICKETS=501,502",
                ]
            )
            res = engine.process_raw_message(grid_msg, message_key="tg:1:100")
            self.assertTrue(res["ok"])
            self.assertEqual(len([c for c in hl.calls if c[0] == "limit"]), 2)
            self.assertEqual(hl.calls[0][1]["sz"], 0.02)

            # 2. Duplicate message key must be ignored
            dup = engine.process_raw_message(grid_msg, message_key="tg:1:100")
            self.assertTrue(dup.get("ignored"))
            self.assertEqual(len([c for c in hl.calls if c[0] == "limit"]), 2)

            # 3. Limit #501 FILLS -> must NOT send a duplicate market_open!
            fill_msg = "EVENT=LIMIT_FILLED\nSYMBOL=BTCUSD\nACTION=BUY\nENTRY=95000.00\nSL=92000.00\nTP=98000.00\nLOTS=0.01\nTICKET=501"
            fill_res = engine.process_raw_message(fill_msg, message_key="tg:1:101")
            self.assertTrue(fill_res["ok"])
            self.assertEqual(len([c for c in hl.calls if c[0] == "market"]), 0)
            self.assertEqual(fill_res["marked_filled"], 1)

            # 4. Limit #502 CANCELLED -> cancels its HL entry+SL+TP oids
            cancel_msg = "EVENT=LIMIT_CANCEL\nSYMBOL=BTCUSD\nACTION=BUY_LIMIT\nENTRY=94000.00\nTICKET=502"
            cancel_res = engine.process_raw_message(cancel_msg, message_key="tg:1:102")
            self.assertTrue(cancel_res["ok"])
            self.assertEqual(cancel_res["cancelled"], 3)

            # 5. Modify SL/TP on #501 -> cancels old triggers and places new ones
            mod_msg = "EVENT=MODIFY\nSYMBOL=BTCUSD\nACTION=BUY\nENTRY=95000.00\nSL=95000.00\nTP=99000.00\nTICKET=501"
            mod_res = engine.process_raw_message(mod_msg, message_key="tg:1:103")
            self.assertTrue(mod_res["ok"])
            self.assertEqual(mod_res["updated"], 1)

            # 6. Partial close 50% on #501 -> closes 0.01 BTC, leaving 0.01 BTC tracked
            pclose_msg = "EVENT=PARTIAL_CLOSE\nSYMBOL=BTCUSD\nACTION=BUY\nENTRY=95000.00\nSL=95000.00\nTP=99000.00\nCLOSE_PCT=50.00\nTICKET=501"
            pclose_res = engine.process_raw_message(pclose_msg, message_key="tg:1:104")
            self.assertTrue(pclose_res["ok"])
            self.assertAlmostEqual(pclose_res["closed_sz"], 0.01, places=5)

            # Verify state persisted to disk and reloads cleanly
            engine2 = ExecutionEngine(hl, log_fn=logs.append, state_path=state_path)
            engine2.configure(cfg)
            self.assertEqual(engine2.get_stats()["tracked_tickets"], 1)

            # 7. Full close on #501 -> closes full remaining HL position (sz=None)
            close_msg = "EVENT=CLOSE\nSYMBOL=BTCUSD\nACTION=BUY\nOPEN=95000.00\nCLOSE=99000.00\nREASON=TP\nTICKET=501"
            close_res = engine2.process_raw_message(close_msg, message_key="tg:1:105")
            self.assertTrue(close_res["ok"])
            self.assertIsNone(close_res["close_sz"])
            self.assertEqual(engine2.get_stats()["tracked_tickets"], 0)

    def test_hyperliquid_waiting_for_fill_string_statuses_do_not_crash_grid(self):
        # Regression test: real HL bulk_orders(..., grouping="normalTpsl") returns string statuses
        # ("waitingForFill" / "waitingForTrigger") for TP/SL children.
        self.assertIsNone(extract_oid("waitingForFill"))
        self.assertIsNone(extract_oid("waitingForTrigger"))
        self.assertEqual(extract_oid({"resting": {"oid": 424242}}), 424242)

        err_resp = {"status": "err", "response": "Order must have minimum value of $10."}
        self.assertEqual(
            extract_order_errors(err_resp, extract_order_statuses(err_resp)),
            ["Order must have minimum value of $10."],
        )

        class FakeLiveExchange:
            def __init__(self):
                self.next_oid = 1000
                self.bulk_calls = 0

            def update_leverage(self, leverage, coin, is_cross=True):
                return {"status": "ok"}

            def bulk_orders(self, orders, grouping="na"):
                self.bulk_calls += 1
                self.next_oid += 1
                statuses = [{"resting": {"oid": self.next_oid}}]
                for _ in orders[1:]:
                    statuses.append("waitingForFill")
                return {"status": "ok", "response": {"type": "order", "data": {"statuses": statuses}}}

        with tempfile.TemporaryDirectory() as tmpdir:
            hl = HyperliquidClient(log_fn=lambda _: None)
            fake_ex = FakeLiveExchange()
            cfg = ExecutorConfig(
                network="mainnet",
                dry_run=False,
                api_private_key="0x" + "11" * 32,
                size_multiplier=0.03,
                max_notional_usd=1000.0,
            )
            hl.configure(cfg)
            hl._exchange = fake_ex
            hl._meta_cache = {"xyz:GOLD": 4}
            hl._meta_ts = 1e12
            hl._mids_cache = {"xyz:GOLD": 3735.0}
            hl._mids_ts = 1e12

            engine = ExecutionEngine(hl, log_fn=lambda _: None, state_path=Path(tmpdir) / "state.json")
            engine.configure(cfg)

            grid_msg = "\n".join(
                [
                    "EVENT=GRID_LIMIT_NEW",
                    "SYMBOL=XAUUSD",
                    "ACTION=BUY_LIMIT",
                    "COUNT=3",
                    "ENTRIES=3729.9,3727.5,3725.0",
                    "SL=3712.7",
                    "SLS=3712.7,3712.7,3712.7",
                    "TP_START=3744.6",
                    "TP_END=3738.8",
                    "TPS=3744.6,3741.7,3738.8",
                    "LOTS_EACH=0.001,0.001,0.001",
                    "TICKETS=901,902,903",
                ]
            )
            res = engine.process_raw_message(grid_msg, message_key="tg:1:17")
            self.assertTrue(res["ok"])
            self.assertEqual(fake_ex.bulk_calls, 3)
            self.assertEqual(engine.get_stats()["tracked_tickets"], 3)
            self.assertEqual(engine.get_stats()["orders_executed"], 3)

    def test_market_open_uses_non_overwriting_tpsl_grouping_and_tracks_partial_fill_sz(self):
        class FakePartialMarketExchange:
            def __init__(self):
                self.tpsl_calls: list[tuple[str, list]] = []

            def update_leverage(self, leverage, coin, is_cross=True):
                return {"status": "ok"}

            def market_open(self, coin, is_buy, sz, px=None, slippage=0.005):
                # Simulate partial fill due to low remaining margin (0.0012 filled of 0.003)
                return {
                    "status": "ok",
                    "response": {
                        "type": "order",
                        "data": {"statuses": [{"filled": {"oid": 555, "totalSz": "0.0012", "avgPx": "3689.6"}}]},
                    },
                }

            def bulk_orders(self, orders, grouping="na"):
                self.tpsl_calls.append((grouping, orders))
                return {
                    "status": "ok",
                    "response": {
                        "type": "order",
                        "data": {"statuses": [{"resting": {"oid": 556}}, {"resting": {"oid": 557}}]},
                    },
                }

        with tempfile.TemporaryDirectory() as tmpdir:
            hl = HyperliquidClient(log_fn=lambda _: None)
            fake_ex = FakePartialMarketExchange()
            cfg = ExecutorConfig(
                network="mainnet",
                dry_run=False,
                api_private_key="0x" + "22" * 32,
                size_multiplier=0.03,
                max_notional_usd=1000.0,
            )
            hl.configure(cfg)
            hl._exchange = fake_ex
            hl._meta_cache = {"xyz:GOLD": 4}
            hl._meta_ts = 1e12
            hl._mids_cache = {"xyz:GOLD": 3689.6}
            hl._mids_ts = 1e12

            engine = ExecutionEngine(hl, log_fn=lambda _: None, state_path=Path(tmpdir) / "state.json")
            engine.configure(cfg)

            msg = "EVENT=OPEN\nSYMBOL=XAUUSD\nACTION=SELL\nENTRY=3689.6\nSL=3709.9\nTP=3673.5\nLOTS=0.001\nTICKET=888"
            res = engine.process_raw_message(msg, message_key="tg:1:888")
            self.assertTrue(res["ok"])
            self.assertEqual(len(fake_ex.tpsl_calls), 1)
            grouping, orders = fake_ex.tpsl_calls[0]
            self.assertEqual(grouping, "na")
            self.assertEqual(orders[0]["sz"], 0.0012)
            self.assertEqual(orders[1]["sz"], 0.0012)
            self.assertEqual(engine.get_stats()["tracked"][0]["sz"], 0.0012)

    def test_stale_short_close_does_not_close_newly_flipped_long(self):
        class FakeFlipExchange:
            def __init__(self):
                self.close_calls = 0

            def market_close(self, coin, sz=None, slippage=0.005):
                self.close_calls += 1
                return {"status": "ok"}

        with tempfile.TemporaryDirectory() as tmpdir:
            hl = HyperliquidClient(log_fn=lambda _: None)
            fake_ex = FakeFlipExchange()
            cfg = ExecutorConfig(
                network="mainnet",
                dry_run=False,
                api_private_key="0x" + "33" * 32,
            )
            hl.configure(cfg)
            hl._exchange = fake_ex
            hl._meta_cache = {"xyz:GOLD": 4}
            hl._meta_ts = 1e12
            # Live HL position is already LONG (+0.0104) after an EA flip
            hl.get_signed_position_size = lambda coin: 0.0104  # type: ignore[method-assign]

            engine = ExecutionEngine(hl, log_fn=lambda _: None, state_path=Path(tmpdir) / "state.json")
            engine.configure(cfg)

            stale_short_close = (
                "EVENT=GRID_CLOSE\nSYMBOL=XAUUSD\nACTION=SELL\nCOUNT=2\n"
                "ENTRY_START=3689.6\nENTRY_END=3689.6\nCLOSE=3710.0\nREASON=SL\nTICKETS=65986840,65986839"
            )
            res = engine.process_raw_message(stale_short_close, message_key="tg:1:999")
            self.assertTrue(res["ok"])
            self.assertTrue(res.get("skipped"))
            self.assertEqual(fake_ex.close_calls, 0)

    def test_close_skips_when_hl_tp_already_filled_to_prevent_double_close(self):
        from models import TrackedTicket

        class FakeReconcileExchange:
            def __init__(self):
                self.close_calls: list[dict] = []

            def market_close(self, coin, sz=None, slippage=0.005):
                self.close_calls.append({"coin": coin, "sz": sz})
                return {"status": "ok", "response": {"type": "order", "data": {"statuses": []}}}

        with tempfile.TemporaryDirectory() as tmpdir:
            hl = HyperliquidClient(log_fn=lambda _: None)
            fake_ex = FakeReconcileExchange()
            cfg = ExecutorConfig(network="mainnet", dry_run=False, api_private_key="0x" + "44" * 32)
            hl.configure(cfg)
            hl._exchange = fake_ex
            hl._meta_cache = {"xyz:GOLD": 4}
            hl._meta_ts = 1e12
            hl.get_open_trigger_oids = lambda coin: []  # type: ignore[method-assign]

            engine = ExecutionEngine(hl, log_fn=lambda _: None, state_path=Path(tmpdir) / "state.json")
            engine.configure(cfg)
            engine._tracked[1] = TrackedTicket(1, "xyz:GOLD", False, 0.003, 3663.8, filled=True)
            engine._tracked[2] = TrackedTicket(2, "xyz:GOLD", False, 0.006, 3660.0, filled=True)

            # HL TP already filled ticket #1 (0.003), so live HL SHORT is already -0.006
            hl.get_signed_position_size = lambda coin: -0.006  # type: ignore[method-assign]
            res1 = engine.process_raw_message(
                "EVENT=CLOSE\nSYMBOL=XAUUSD\nACTION=SELL\nOPEN=3663.8\nCLOSE=3661.8\nREASON=TP\nTICKET=1",
                message_key="tg:1:201",
            )
            self.assertTrue(res1["ok"])
            self.assertTrue(res1.get("skipped"))
            self.assertEqual(len(fake_ex.close_calls), 0)

            # Now ticket #2 closes manually while HL still holds -0.006 -> closes full remaining (0.006)
            res2 = engine.process_raw_message(
                "EVENT=CLOSE\nSYMBOL=XAUUSD\nACTION=SELL\nOPEN=3660.0\nCLOSE=3650.0\nREASON=MANUAL\nTICKET=2",
                message_key="tg:1:202",
            )
            self.assertTrue(res2["ok"])
            self.assertEqual(len(fake_ex.close_calls), 1)
            self.assertEqual(fake_ex.close_calls[0]["sz"], 0.006)

    def test_failed_close_keeps_sl_triggers_alive_and_direct_ioc_close_works(self):
        from models import TrackedTicket

        class FakeDirectCloseExchange:
            def __init__(self, fail_first: bool = True):
                self.fail_first = fail_first
                self.order_calls: list[dict] = []
                self.cancel_calls: list[list] = []

            def order(self, coin, is_buy, sz, limit_px, order_type, reduce_only=False):
                self.order_calls.append(
                    {
                        "coin": coin,
                        "is_buy": is_buy,
                        "sz": sz,
                        "limit_px": limit_px,
                        "order_type": order_type,
                        "reduce_only": reduce_only,
                    }
                )
                if self.fail_first:
                    self.fail_first = False
                    return {
                        "status": "ok",
                        "response": {
                            "type": "order",
                            "data": {"statuses": [{"error": "Order could not immediately match"}]},
                        },
                    }
                return {
                    "status": "ok",
                    "response": {
                        "type": "order",
                        "data": {"statuses": [{"filled": {"oid": 999, "totalSz": str(sz)}}]},
                    },
                }

            def bulk_cancel(self, req):
                self.cancel_calls.append(req)
                return {"status": "ok"}

        with tempfile.TemporaryDirectory() as tmpdir:
            hl = HyperliquidClient(log_fn=lambda _: None)
            fake_ex = FakeDirectCloseExchange(fail_first=True)
            cfg = ExecutorConfig(network="mainnet", dry_run=False, api_private_key="0x" + "66" * 32)
            hl.configure(cfg)
            hl._exchange = fake_ex
            hl._meta_cache = {"xyz:GOLD": 4}
            hl._meta_ts = 1e12
            hl._mids_cache = {"xyz:GOLD": 3684.4}
            hl._mids_ts = 1e12
            hl.get_signed_position_size = lambda coin: -0.015  # type: ignore[method-assign]
            hl.get_open_trigger_oids = lambda coin: []  # type: ignore[method-assign]

            engine = ExecutionEngine(hl, log_fn=lambda _: None, state_path=Path(tmpdir) / "state.json")
            engine.configure(cfg)
            engine._tracked[50] = TrackedTicket(
                50, "xyz:GOLD", False, 0.015, 3668.1, sl_oid=5001, tp_oid=5002, filled=True
            )

            # First close fails -> SL/TP triggers MUST NOT be cancelled and ticket stays tracked!
            r1 = engine.process_raw_message(
                "EVENT=CLOSE\nSYMBOL=XAUUSD\nACTION=SELL\nOPEN=3668.1\nCLOSE=3684.4\nREASON=SL\nTICKET=50",
                message_key="tg:1:501",
            )
            self.assertFalse(r1["ok"])
            self.assertEqual(len(fake_ex.cancel_calls), 0)
            self.assertEqual(engine.get_stats()["tracked_tickets"], 1)
            self.assertTrue(fake_ex.order_calls[0]["is_buy"])  # buying to close SHORT
            self.assertTrue(fake_ex.order_calls[0]["reduce_only"])
            self.assertEqual(fake_ex.order_calls[0]["sz"], 0.015)

            # Second close succeeds -> cancels SL/TP AFTER closing and clears tracker
            r2 = engine.process_raw_message(
                "EVENT=CLOSE\nSYMBOL=XAUUSD\nACTION=SELL\nOPEN=3668.1\nCLOSE=3684.4\nREASON=SL\nTICKET=50",
                message_key="tg:1:502",
            )
            self.assertTrue(r2["ok"])
            self.assertEqual(len(fake_ex.cancel_calls), 1)
            self.assertEqual(engine.get_stats()["tracked_tickets"], 0)

    def test_agent_wallet_address_auto_resolves_to_master_account(self):
        class FakeRoleInfo:
            def post(self, path, payload):
                if payload.get("type") == "userRole":
                    return {
                        "role": "agent",
                        "data": {"user": "0x" + "ab" * 20},
                    }
                return {}

        logs: list[str] = []
        hl = HyperliquidClient(log_fn=logs.append)
        cfg = ExecutorConfig(
            network="mainnet",
            dry_run=True,
            account_address="0x" + "11" * 20,
        )
        hl.configure(cfg)
        hl._info = FakeRoleInfo()
        resolved = hl.get_effective_address(cfg)
        self.assertEqual(resolved, "0x" + "ab" * 20)
        self.assertTrue(any("auto-resolved to main" in m for m in logs))

    def test_unified_account_equity_uses_spot_usdc_and_upnl(self):
        class FakeUnifiedInfo:
            def post(self, path, payload):
                t = payload.get("type")
                if t == "userRole":
                    return {"role": "user"}
                if t == "userAbstraction":
                    return "unifiedAccount"
                if t == "spotClearinghouseState":
                    return {"balances": [{"coin": "USDC", "total": "50.25", "hold": "5.0"}]}
                return {}

            def user_state(self, addr, dex=""):
                if dex == "xyz":
                    return {
                        "marginSummary": {"accountValue": "0.0"},
                        "assetPositions": [
                            {"position": {"coin": "xyz:GOLD", "szi": "0.01", "unrealizedPnl": "-0.25"}}
                        ],
                    }
                return {"marginSummary": {"accountValue": "0.0"}, "assetPositions": []}

            def open_orders(self, addr, dex=""):
                return []

        hl = HyperliquidClient(log_fn=lambda _: None)
        cfg = ExecutorConfig(network="mainnet", dry_run=True, account_address="0x" + "ab" * 20)
        hl.configure(cfg)
        hl._info = FakeUnifiedInfo()
        summary = hl.get_account_summary()
        self.assertAlmostEqual(summary["equity"], 50.0)
        self.assertEqual(hl.get_signed_position_size("xyz:GOLD"), 0.01)

    def test_unknown_live_state_never_cancels_sl_and_sends_reduce_only_close(self):
        from models import TrackedTicket

        class FakeFallbackCloseExchange:
            def __init__(self):
                self.order_calls: list[dict] = []
                self.cancel_calls: list[list] = []

            def order(self, coin, is_buy, sz, limit_px, order_type, reduce_only=False):
                self.order_calls.append(
                    {"coin": coin, "is_buy": is_buy, "sz": sz, "reduce_only": reduce_only}
                )
                return {
                    "status": "ok",
                    "response": {
                        "type": "order",
                        "data": {"statuses": [{"filled": {"oid": 1234, "totalSz": str(sz)}}]},
                    },
                }

            def bulk_cancel(self, req):
                self.cancel_calls.append(req)
                return {"status": "ok"}

        with tempfile.TemporaryDirectory() as tmpdir:
            hl = HyperliquidClient(log_fn=lambda _: None)
            fake_ex = FakeFallbackCloseExchange()
            cfg = ExecutorConfig(network="mainnet", dry_run=False, api_private_key="0x" + "77" * 32)
            hl.configure(cfg)
            hl._exchange = fake_ex
            hl._meta_cache = {"xyz:GOLD": 4}
            hl._meta_ts = 1e12
            hl._mids_cache = {"xyz:GOLD": 3690.0}
            hl._mids_ts = 1e12
            # Simulate failed/unknown live state lookup (returns None, NOT 0.0)
            hl.get_signed_position_size = lambda coin: None  # type: ignore[method-assign]
            hl.get_open_trigger_oids = lambda coin: []  # type: ignore[method-assign]

            engine = ExecutionEngine(hl, log_fn=lambda _: None, state_path=Path(tmpdir) / "state.json")
            engine.configure(cfg)
            engine._tracked[71] = TrackedTicket(
                71, "xyz:GOLD", True, 0.012, 3710.0, sl_oid=9001, tp_oid=9002, filled=True
            )

            res = engine.process_raw_message(
                "EVENT=CLOSE\nSYMBOL=XAUUSD\nACTION=BUY\nOPEN=3710.0\nCLOSE=3692.1\nREASON=SL\nTICKET=71",
                message_key="tg:1:711",
            )
            self.assertTrue(res["ok"])
            self.assertFalse(res.get("skipped", False))
            # Must send reduce-only SELL close for 0.012 and only cancel triggers after close succeeds
            self.assertEqual(len(fake_ex.order_calls), 1)
            self.assertFalse(fake_ex.order_calls[0]["is_buy"])
            self.assertTrue(fake_ex.order_calls[0]["reduce_only"])
            self.assertEqual(fake_ex.order_calls[0]["sz"], 0.012)
            self.assertEqual(len(fake_ex.cancel_calls), 1)

    def test_limit_cancel_auto_closes_ghost_fill_and_cancels_child_triggers(self):
        from models import TrackedTicket

        class FakeGhostFillExchange:
            def __init__(self):
                self.cancel_calls: list[list] = []
                self.order_calls: list[dict] = []

            def bulk_cancel(self, req):
                self.cancel_calls.append(req)
                # First cancel (entry_oid 636840080542) fails because HL already filled it;
                # second cancel (child TP/SL triggers) succeeds.
                if req and req[0]["oid"] == 636840080542:
                    return {
                        "status": "ok",
                        "response": {
                            "type": "cancel",
                            "data": {"statuses": [{"error": "Order was never placed, already canceled, or filled"}]},
                        },
                    }
                return {"status": "ok", "response": {"type": "cancel", "data": {"statuses": ["success"] * len(req)}}}

            def order(self, coin, is_buy, sz, limit_px, order_type, reduce_only=False):
                self.order_calls.append(
                    {"coin": coin, "is_buy": is_buy, "sz": sz, "reduce_only": reduce_only}
                )
                return {
                    "status": "ok",
                    "response": {
                        "type": "order",
                        "data": {"statuses": [{"filled": {"oid": 7777, "totalSz": str(sz)}}]},
                    },
                }

        with tempfile.TemporaryDirectory() as tmpdir:
            hl = HyperliquidClient(log_fn=lambda _: None)
            fake_ex = FakeGhostFillExchange()
            cfg = ExecutorConfig(network="mainnet", dry_run=False, api_private_key="0x" + "88" * 32)
            hl.configure(cfg)
            hl._exchange = fake_ex
            hl._meta_cache = {"xyz:GOLD": 4}
            hl._meta_ts = 1e12
            hl._mids_cache = {"xyz:GOLD": 3670.0}
            hl._mids_ts = 1e12
            hl.get_signed_position_size = lambda coin: -0.012  # type: ignore[method-assign]
            hl.get_open_trigger_oids = lambda coin: [("xyz:GOLD", 636840080543), ("xyz:GOLD", 636840080544)]  # type: ignore[method-assign]

            engine = ExecutionEngine(hl, log_fn=lambda _: None, state_path=Path(tmpdir) / "state.json")
            engine._close_settle_delay_s = 0.0
            engine.configure(cfg)
            engine._tracked[66311240] = TrackedTicket(
                66311240,
                "xyz:GOLD",
                False,
                0.012,
                3669.4,
                sl_px=3680.6,
                tp_px=3657.0,
                is_limit=True,
                entry_oid=636840080542,
                filled=False,
            )

            res = engine.process_raw_message(
                "EVENT=LIMIT_CANCEL\nSYMBOL=XAUUSD\nACTION=SELL_LIMIT\nENTRY=3669.4\nTICKET=66311240",
                message_key="tg:1:66311240",
            )
            self.assertTrue(res["ok"])
            self.assertEqual(res["ghost_closed"], 1)
            # Must close the ghost -0.012 short with a reduce-only BUY and cancel both child triggers
            self.assertEqual(len(fake_ex.order_calls), 1)
            self.assertTrue(fake_ex.order_calls[0]["is_buy"])
            self.assertTrue(fake_ex.order_calls[0]["reduce_only"])
            self.assertEqual(fake_ex.order_calls[0]["sz"], 0.012)
            self.assertEqual(len(fake_ex.cancel_calls), 2)
            self.assertEqual(
                {c["oid"] for c in fake_ex.cancel_calls[1]},
                {636840080543, 636840080544},
            )

    def test_close_filled_limit_cancels_only_its_own_child_triggers_when_other_tickets_open(self):
        from models import TrackedTicket

        class FakeChildTriggerExchange:
            def __init__(self):
                self.cancelled: list[dict] = []

            def bulk_cancel(self, req):
                self.cancelled.extend(req)
                return {"status": "ok", "response": {"type": "cancel", "data": {"statuses": ["success"] * len(req)}}}

            def order(self, coin, is_buy, sz, limit_px, order_type, reduce_only=False):
                return {
                    "status": "ok",
                    "response": {
                        "type": "order",
                        "data": {"statuses": [{"filled": {"oid": 8888, "totalSz": str(sz)}}]},
                    },
                }

        with tempfile.TemporaryDirectory() as tmpdir:
            hl = HyperliquidClient(log_fn=lambda _: None)
            fake_ex = FakeChildTriggerExchange()
            cfg = ExecutorConfig(network="mainnet", dry_run=False, api_private_key="0x" + "99" * 32)
            hl.configure(cfg)
            hl._exchange = fake_ex
            hl._meta_cache = {"xyz:GOLD": 4}
            hl._meta_ts = 1e12
            hl._mids_cache = {"xyz:GOLD": 3643.9}
            hl._mids_ts = 1e12
            hl.get_signed_position_size = lambda coin: 0.006  # type: ignore[method-assign]
            hl.get_open_triggers = lambda coin: [  # type: ignore[method-assign]
                {"coin": "xyz:GOLD", "oid": 2001, "trigger_px": 3618.0, "sz": 0.003, "is_buy": False},
                {"coin": "xyz:GOLD", "oid": 2002, "trigger_px": 3653.2, "sz": 0.003, "is_buy": False},
                {"coin": "xyz:GOLD", "oid": 3001, "trigger_px": 3618.0, "sz": 0.003, "is_buy": False},
                {"coin": "xyz:GOLD", "oid": 3002, "trigger_px": 3643.9, "sz": 0.003, "is_buy": False},
            ]

            engine = ExecutionEngine(hl, log_fn=lambda _: None, state_path=Path(tmpdir) / "state.json")
            engine._close_settle_delay_s = 0.0
            engine.configure(cfg)
            engine._tracked[66298774] = TrackedTicket(
                66298774, "xyz:GOLD", True, 0.003, 3645.0, sl_px=3618.0, tp_px=3653.2, sl_oid=2001, tp_oid=2002, filled=True
            )
            engine._tracked[66298778] = TrackedTicket(
                66298778, "xyz:GOLD", True, 0.003, 3640.2, sl_px=3618.0, tp_px=3643.9, is_limit=True, entry_oid=1001, filled=True
            )

            res = engine.process_raw_message(
                "EVENT=CLOSE\nSYMBOL=XAUUSD\nACTION=BUY\nOPEN=3640.2\nCLOSE=3643.9\nREASON=TP\nTICKET=66298778",
                message_key="tg:1:66298778",
            )
            self.assertTrue(res["ok"])
            # Cancels limit #66298778's entry_oid + matched child triggers (3001, 3002), NOT 2001/2002!
            cancelled_oids = {c["oid"] for c in fake_ex.cancelled}
            self.assertIn(3001, cancelled_oids)
            self.assertIn(3002, cancelled_oids)
            self.assertNotIn(2001, cancelled_oids)
            self.assertNotIn(2002, cancelled_oids)

    def test_sub_10_dollar_partial_close_does_not_leave_zombie_ticket_on_final_close(self):
        from models import TrackedTicket

        class FakeDustSweepExchange:
            def __init__(self):
                self.order_calls: list[dict] = []
                self.cancel_calls: list[list] = []

            def order(self, coin, is_buy, sz, limit_px, order_type, reduce_only=False):
                self.order_calls.append({"coin": coin, "is_buy": is_buy, "sz": sz, "reduce_only": reduce_only})
                return {
                    "status": "ok",
                    "response": {
                        "type": "order",
                        "data": {"statuses": [{"filled": {"oid": 9090, "totalSz": str(sz)}}]},
                    },
                }

            def bulk_cancel(self, req):
                self.cancel_calls.append(req)
                return {"status": "ok", "response": {"type": "cancel", "data": {"statuses": ["success"] * len(req)}}}

        with tempfile.TemporaryDirectory() as tmpdir:
            hl = HyperliquidClient(log_fn=lambda _: None)
            fake_ex = FakeDustSweepExchange()
            cfg = ExecutorConfig(network="mainnet", dry_run=False, api_private_key="0x" + "aa" * 32)
            hl.configure(cfg)
            hl._exchange = fake_ex
            hl._meta_cache = {"xyz:GOLD": 4}
            hl._meta_ts = 1e12
            hl._mids_cache = {"xyz:GOLD": 3650.0}
            hl._mids_ts = 1e12
            hl.get_open_trigger_oids = lambda coin: []  # type: ignore[method-assign]

            live_pos = [-0.0102]
            hl.get_signed_position_size = lambda coin: live_pos[0]  # type: ignore[method-assign]

            engine = ExecutionEngine(hl, log_fn=lambda _: None, state_path=Path(tmpdir) / "state.json")
            engine._close_settle_delay_s = 0.0
            engine.configure(cfg)
            engine._tracked[66591806] = TrackedTicket(
                66591806, "xyz:GOLD", False, 0.003, 3650.8, sl_oid=101, tp_oid=102, filled=True
            )
            engine._tracked[66591825] = TrackedTicket(
                66591825, "xyz:GOLD", False, 0.003, 3650.8, sl_oid=201, tp_oid=202, filled=True
            )
            engine._tracked[66591832] = TrackedTicket(
                66591832, "xyz:GOLD", False, 0.006, 3650.8, sl_oid=301, tp_oid=302, filled=True
            )

            # 1. Ticket #66591806 closes -> needed_sz = 0.0102 - 0.009 = 0.0012 (~$4.38 < $10 HL min).
            # Must NOT send a doomed <$10 order and MUST remove #66591806 from _tracked (no zombie!).
            r1 = engine.process_raw_message(
                "EVENT=CLOSE\nSYMBOL=XAUUSD\nACTION=SELL\nOPEN=3650.8\nCLOSE=3640.5\nREASON=TP\nTICKET=66591806",
                message_key="tg:1:806",
            )
            self.assertTrue(r1["ok"])
            self.assertTrue(r1.get("skipped"))
            self.assertEqual(len(fake_ex.order_calls), 0)
            self.assertNotIn(66591806, engine._tracked)

            # 2. HL TP fills #66591825 (0.003), leaving live -0.0072 -> needed_sz = 0.0012 (<$10), deferred too.
            live_pos[0] = -0.0072
            r2 = engine.process_raw_message(
                "EVENT=CLOSE\nSYMBOL=XAUUSD\nACTION=SELL\nOPEN=3650.8\nCLOSE=3635.0\nREASON=TP\nTICKET=66591825",
                message_key="tg:1:825",
            )
            self.assertTrue(r2["ok"])
            self.assertNotIn(66591825, engine._tracked)

            # 3. Last ticket #66591832 closes -> expected_remaining = 0 -> closes FULL 0.0072 (ZERO leftover!).
            r3 = engine.process_raw_message(
                "EVENT=CLOSE\nSYMBOL=XAUUSD\nACTION=SELL\nOPEN=3650.8\nCLOSE=3627.1\nREASON=TP\nTICKET=66591832",
                message_key="tg:1:832",
            )
            self.assertTrue(r3["ok"])
            self.assertEqual(len(fake_ex.order_calls), 1)
            self.assertEqual(fake_ex.order_calls[0]["sz"], 0.0072)
            self.assertTrue(fake_ex.order_calls[0]["is_buy"])
            self.assertTrue(fake_ex.order_calls[0]["reduce_only"])
            self.assertEqual(engine.get_stats()["tracked_tickets"], 0)

    def test_direction_flip_flattens_opposite_position_before_opening_new_side(self):
        from models import TrackedTicket

        class FakeFlipFlattenExchange:
            def __init__(self, live_pos: list[float]):
                self.live_pos = live_pos
                self.actions: list[tuple] = []
                self.cancelled_oids: list[int] = []

            def update_leverage(self, lev, coin, is_cross=True):
                return {"status": "ok"}

            def order(self, coin, is_buy, sz, limit_px, order_type, reduce_only=False):
                self.actions.append(("close" if reduce_only else "order", is_buy, sz))
                self.live_pos[0] = round(self.live_pos[0] + (sz if is_buy else -sz), 6)
                return {
                    "status": "ok",
                    "response": {"type": "order", "data": {"statuses": [{"filled": {"oid": 500, "totalSz": str(sz)}}]}},
                }

            def market_open(self, coin, is_buy, sz, px=None, slippage=0.005):
                self.actions.append(("market_open", is_buy, sz))
                self.live_pos[0] = round(self.live_pos[0] + (sz if is_buy else -sz), 6)
                return {
                    "status": "ok",
                    "response": {"type": "order", "data": {"statuses": [{"filled": {"oid": 600, "totalSz": str(sz)}}]}},
                }

            def bulk_orders(self, orders, grouping="na"):
                return {
                    "status": "ok",
                    "response": {
                        "type": "order",
                        "data": {"statuses": [{"resting": {"oid": 700 + i}} for i in range(len(orders))]},
                    },
                }

            def bulk_cancel(self, req):
                self.cancelled_oids.extend(int(c["oid"]) for c in req)
                return {"status": "ok", "response": {"type": "cancel", "data": {"statuses": ["success"] * len(req)}}}

        with tempfile.TemporaryDirectory() as tmpdir:
            live_pos = [0.018]  # Still +0.018 LONG when MT5 flips SHORT!
            hl = HyperliquidClient(log_fn=lambda _: None)
            fake_ex = FakeFlipFlattenExchange(live_pos)
            cfg = ExecutorConfig(
                network="mainnet",
                dry_run=False,
                size_multiplier=0.003,
                api_private_key="0x" + "bb" * 32,
            )
            hl.configure(cfg)
            hl._exchange = fake_ex
            hl._meta_cache = {"xyz:GOLD": 4}
            hl._meta_ts = 1e12
            hl._mids_cache = {"xyz:GOLD": 3603.0}
            hl._mids_ts = 1e12
            hl.get_signed_position_size = lambda coin: live_pos[0]  # type: ignore[method-assign]
            hl.get_open_triggers = lambda coin: [  # type: ignore[method-assign]
                # Old LONG closing trigger (SELL -> is_buy=False) MUST be cancelled
                {"coin": "xyz:GOLD", "oid": 1111, "trigger_px": 3602.8, "sz": 0.018, "is_buy": False},
                # New SHORT closing trigger (BUY -> is_buy=True) MUST NOT be cancelled
                {"coin": "xyz:GOLD", "oid": 2222, "trigger_px": 3625.9, "sz": 0.003, "is_buy": True},
            ]

            engine = ExecutionEngine(hl, log_fn=lambda _: None, state_path=Path(tmpdir) / "state.json")
            engine._close_settle_delay_s = 0.0
            engine.configure(cfg)
            engine._tracked[67036843] = TrackedTicket(
                67036843, "xyz:GOLD", True, 0.018, 3630.0, sl_oid=1111, filled=True
            )

            # MT5 flips SHORT: GRID_OPEN SELL arrives 4s BEFORE delayed GRID_CLOSE BUY!
            flip_open = (
                "EVENT=GRID_OPEN\nSYMBOL=XAUUSD\nACTION=SELL\nCOUNT=2\n"
                "ENTRIES=3603.2,3603.2\nSL=3625.2\nTPS=3592.7,3579.4\n"
                "LOTS_EACH=0.01,0.02\nTICKETS=67046220,67046222"
            )
            r_open = engine.process_raw_message(flip_open, message_key="tg:1:flip_open")
            self.assertTrue(r_open["ok"])
            # First action MUST be flatten close of +0.018 LONG, then market opens for -0.003 and -0.006!
            self.assertEqual(fake_ex.actions[0], ("close", False, 0.018))
            self.assertEqual(fake_ex.actions[1], ("market_open", False, 0.003))
            self.assertEqual(fake_ex.actions[2], ("market_open", False, 0.006))
            self.assertAlmostEqual(live_pos[0], -0.009)
            self.assertIn(1111, fake_ex.cancelled_oids)
            self.assertNotIn(2222, fake_ex.cancelled_oids)
            self.assertNotIn(67036843, engine._tracked)

            # 4 seconds later, delayed GRID_CLOSE BUY arrives -> must skip cleanly and keep -0.009 SHORT!
            delayed_close = (
                "EVENT=GRID_CLOSE\nSYMBOL=XAUUSD\nACTION=BUY\nCOUNT=1\n"
                "ENTRY_START=3630.0\nENTRY_END=3630.0\nCLOSE=3602.8\nREASON=SL\nTICKETS=67036843"
            )
            r_close = engine.process_raw_message(delayed_close, message_key="tg:1:flip_close")
            self.assertTrue(r_close["ok"])
            self.assertTrue(r_close.get("skipped"))
            self.assertAlmostEqual(live_pos[0], -0.009)

    def test_stale_zombie_tickets_pruned_when_hl_is_flat_or_opposite(self):
        from models import TrackedTicket

        with tempfile.TemporaryDirectory() as tmpdir:
            hl = HyperliquidClient(log_fn=lambda _: None)
            cfg = ExecutorConfig(network="mainnet", dry_run=False, api_private_key="0x" + "cc" * 32)
            hl.configure(cfg)
            cancelled: list = []
            hl.cancel_orders = lambda c: (cancelled.extend(c), {"ok": True})[1]  # type: ignore[method-assign]

            engine = ExecutionEngine(hl, log_fn=lambda _: None, state_path=Path(tmpdir) / "state.json")
            engine.configure(cfg)
            engine._tracked[66591806] = TrackedTicket(66591806, "xyz:GOLD", False, 0.003, 3650.8, sl_oid=10, filled=True)
            engine._tracked[66741688] = TrackedTicket(66741688, "xyz:GOLD", True, 0.003, 3590.3, sl_oid=20, filled=True)
            engine._tracked[66741689] = TrackedTicket(66741689, "xyz:GOLD", True, 0.006, 3590.3, sl_oid=30, filled=True)

            # When HL is SHORT (-0.003), only impossible LONG zombies are pruned
            hl.get_signed_position_size = lambda coin: -0.003  # type: ignore[method-assign]
            pruned1 = engine.reconcile_with_live_hl()
            self.assertEqual(pruned1, 2)
            self.assertIn(66591806, engine._tracked)
            self.assertNotIn(66741688, engine._tracked)
            self.assertNotIn(66741689, engine._tracked)

            # When HL is flat (0.0), remaining SHORT zombie is pruned too
            hl.get_signed_position_size = lambda coin: 0.0  # type: ignore[method-assign]
            pruned2 = engine.reconcile_with_live_hl()
            self.assertEqual(pruned2, 1)
            self.assertEqual(engine.get_stats()["tracked_tickets"], 0)

    def test_modify_filled_limit_does_not_cancel_other_tickets_triggers(self):
        from models import TrackedTicket

        class FakeTriggerExchange:
            def __init__(self):
                self.cancelled: list[dict] = []

            def bulk_cancel(self, req):
                self.cancelled.extend(req)
                return {"status": "ok"}

            def bulk_orders(self, orders, grouping="na"):
                return {
                    "status": "ok",
                    "response": {
                        "type": "order",
                        "data": {"statuses": [{"resting": {"oid": 801}}, {"resting": {"oid": 802}}]},
                    },
                }

        with tempfile.TemporaryDirectory() as tmpdir:
            hl = HyperliquidClient(log_fn=lambda _: None)
            fake_ex = FakeTriggerExchange()
            cfg = ExecutorConfig(network="mainnet", dry_run=False, api_private_key="0x" + "55" * 32)
            hl.configure(cfg)
            hl._exchange = fake_ex
            hl._meta_cache = {"xyz:GOLD": 4}
            hl._meta_ts = 1e12
            # 701 & 702 belong to ticket #10; 703 is unowned child trigger from filled limit #11
            hl.get_open_trigger_oids = lambda coin: [("xyz:GOLD", 701), ("xyz:GOLD", 702), ("xyz:GOLD", 703)]  # type: ignore[method-assign]

            engine = ExecutionEngine(hl, log_fn=lambda _: None, state_path=Path(tmpdir) / "state.json")
            engine.configure(cfg)
            engine._tracked[10] = TrackedTicket(
                10, "xyz:GOLD", False, 0.006, 3660.0, sl_oid=701, tp_oid=702, filled=True
            )
            engine._tracked[11] = TrackedTicket(
                11, "xyz:GOLD", False, 0.003, 3663.8, sl_oid=None, tp_oid=None, filled=True
            )

            res = engine.process_raw_message(
                "EVENT=MODIFY\nSYMBOL=XAUUSD\nACTION=SELL\nENTRY=3663.8\nSL=3680.0\nTP=3655.0\nTICKET=11",
                message_key="tg:1:301",
            )
            self.assertTrue(res["ok"])
            self.assertEqual([c["oid"] for c in fake_ex.cancelled], [703])


class TestWebUIAndConfig(unittest.TestCase):
    def test_config_roundtrip(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            p = Path(tmpdir) / "cfg.json"
            orig = ExecutorConfig(
                network="mainnet",
                dry_run=True,
                account_address="0x1234",
                size_multiplier=0.25,
                scale_by_equity=True,
                max_notional_usd=2500.0,
                symbol_rules=(SymbolRule("XAUUSD", "xyz:GOLD", 100.0, 10),),
            )
            save_config(orig, p)
            if os.name == "posix":
                self.assertEqual(stat.S_IMODE(p.stat().st_mode), 0o600)
            loaded = load_config(p)
            self.assertEqual(loaded, orig)

            # Env secret must override loaded value and never be written to disk
            os.environ["HL_API_PRIVATE_KEY"] = "0xENV_SECRET_KEY"
            try:
                cfg_env = load_config(p)
                self.assertEqual(cfg_env.api_private_key, "0xENV_SECRET_KEY")
                save_config(cfg_env, p)
                disk_text = p.read_text(encoding="utf-8")
                self.assertNotIn("0xENV_SECRET_KEY", disk_text)
            finally:
                os.environ.pop("HL_API_PRIVATE_KEY", None)

    def test_web_ui_simulate_and_security_controls(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            hl = MockHLClient(equity=10000.0)
            ctrl = ExecutorController(
                hl_client=hl,
                config_path=Path(tmpdir) / "cfg.json",
                state_path=Path(tmpdir) / "state.json",
            )
            server = create_server(ctrl, host="127.0.0.1", port=0)
            port = server.server_address[1]
            t = threading.Thread(target=server.serve_forever, daemon=True)
            t.start()

            def post_json(path: str, payload: dict, token: str | None = None, origin: str | None = None) -> dict:
                headers = {
                    "Content-Type": "application/json",
                    "X-CSRF-Token": server.csrf_token if token is None else token,
                }
                if origin is not None:
                    headers["Origin"] = origin
                req = Request(
                    f"http://127.0.0.1:{port}{path}",
                    data=json.dumps(payload).encode(),
                    headers=headers,
                    method="POST",
                )
                with urlopen(req, timeout=3) as r:
                    return json.loads(r.read().decode("utf-8"))

            try:
                with urlopen(f"http://127.0.0.1:{port}/", timeout=3) as r:
                    self.assertEqual(r.headers.get("X-Frame-Options"), "DENY")
                    self.assertIn("Telegram → Hyperliquid Auto-Executor", r.read().decode("utf-8"))

                # Reject missing/bad CSRF token and cross-origin POST
                with self.assertRaises(HTTPError) as cm:
                    post_json("/api/config", {"size_multiplier": "2.0"}, token="")
                self.assertEqual(cm.exception.code, 403)
                with self.assertRaises(HTTPError) as cm2:
                    post_json("/api/config", {"size_multiplier": "2.0"}, origin="https://attacker.site")
                self.assertEqual(cm2.exception.code, 403)

                # Save secret key and verify NEITHER POST /api/config NOR GET /api/state echoes it
                save_res = post_json(
                    "/api/config",
                    {"api_private_key": "0xSUPERSECRET", "tg_api_hash": "HASHSECRET", "persist": True},
                )
                self.assertTrue(save_res["ok"])
                self.assertEqual(save_res["config"]["api_private_key"], "")
                self.assertTrue(save_res["config"]["api_private_key_set"])
                self.assertEqual(save_res["config"]["tg_api_hash"], "")

                # Session name path traversal must be stripped
                self.assertEqual(sanitize_session_name("../../etc/passwd"), "etcpasswd")
                self.assertEqual(sanitize_session_name("../.."), "hl_telegram_session")

                # Refuses binding to non-loopback host
                with self.assertRaises(ValueError):
                    run_web_ui(host="0.0.0.0", port=0, open_browser=False)
                with urlopen(f"http://127.0.0.1:{port}/api/state", timeout=3) as r:
                    snap = json.loads(r.read().decode("utf-8"))
                self.assertEqual(snap["config"]["api_private_key"], "")
                self.assertTrue(snap["config"]["api_private_key_set"])
                self.assertEqual(snap["config"]["tg_api_hash"], "")
                self.assertTrue(snap["config"]["tg_api_hash_set"])
                self.assertIn("tg_session_exists", snap)

                # Verify Telegram web-auth endpoints validate cleanly & reject bad input
                bad_auth = post_json("/api/tg-send-code", {"phone": "", "config": {"tg_api_id": ""}})
                self.assertFalse(bad_auth["ok"])

                # Updating another field with blank secret preserves stored secret
                post_json("/api/config", {"api_private_key": "", "size_multiplier": "0.5", "persist": False})
                self.assertEqual(ctrl._config.api_private_key, "0xSUPERSECRET")

                sample = (
                    "EVENT=LIMIT_NEW\nSYMBOL=ETHUSD\nACTION=BUY_LIMIT\n"
                    "ENTRY=3200.00\nSL=3100.00\nTP=3400.00\nLOTS=0.50\nTICKET=77"
                )
                out = post_json(
                    "/api/simulate",
                    {"text": sample, "config": {"size_multiplier": "0.5", "dry_run": True}},
                )
                self.assertTrue(out["ok"])
                self.assertEqual(out["results"][0]["coin"], "ETH")
                self.assertEqual(out["results"][0]["sz"], 0.25)
                self.assertEqual(out["results"][0]["notional_usd"], 800.0)
            finally:
                server.shutdown()
                server.server_close()
                ctrl.shutdown()


if __name__ == "__main__":
    unittest.main(verbosity=2)
