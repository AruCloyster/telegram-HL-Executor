from __future__ import annotations

import re
from typing import Optional

from models import ExecutorConfig, SignalLevel, SizedOrder, SymbolRule

_BROKER_SUFFIX_RE = re.compile(r"(\.PRO|\.RAW|\.ECN|\.R|\.M|_PRO|_RAW|M|C)$", re.IGNORECASE)
_QUOTE_SUFFIX_RE = re.compile(r"(USDT|USDC|USD)$", re.IGNORECASE)

# Friendly UI ticker aliases -> exact Hyperliquid HIP-3 API coin identifiers
HL_COIN_ALIASES: dict[str, str] = {
    "GOLD-USDC": "xyz:GOLD",
    "SILVER-USDC": "xyz:SILVER",
}


def normalize_hl_coin(coin: str) -> str:
    raw = coin.strip()
    return HL_COIN_ALIASES.get(raw.upper(), raw)


def extract_perp_dex(hl_coin: str) -> str:
    """Return HIP-3 perp dex namespace (e.g. 'xyz' for 'xyz:GOLD'), or '' for default HL dex."""
    if ":" in hl_coin:
        return hl_coin.split(":", 1)[0].strip()
    return ""


def collect_perp_dexs(cfg: ExecutorConfig) -> list[str]:
    """Return ordered unique list of perp_dexs needed for Info/Exchange init (always includes '')."""
    dexs: list[str] = [""]
    for rule in cfg.symbol_rules:
        dex = extract_perp_dex(normalize_hl_coin(rule.hl_coin))
        if dex and dex not in dexs:
            dexs.append(dex)
    return dexs


def round_hl_price(px: float, sz_decimals: int) -> float:
    """Round a price to Hyperliquid perp tick rules:
    - Whole integers are always valid (and forced for >= 100,000).
    - Otherwise max 5 significant figures AND max (6 - sz_decimals) decimal places.
    """
    if px <= 0.0:
        return 0.0
    if px >= 100_000.0:
        return float(round(px))
    max_dec = max(0, 6 - int(sz_decimals))
    sig5 = float(f"{px:.5g}")
    return round(sig5, max_dec)


def round_hl_size(sz: float, sz_decimals: int) -> float:
    if sz <= 0.0:
        return 0.0
    dec = max(0, int(sz_decimals))
    return round(float(sz), dec)


def resolve_symbol_rule(mt5_symbol: str, cfg: ExecutorConfig) -> Optional[SymbolRule]:
    """Map an MT5 broker symbol (e.g. XAUUSD, BTCUSD.pro) to a Hyperliquid coin + contract size."""
    raw = mt5_symbol.strip()
    upper = raw.upper()

    # 1. Exact case-insensitive match in configured rules
    for rule in cfg.symbol_rules:
        if rule.mt5_symbol.upper() == upper:
            norm = normalize_hl_coin(rule.hl_coin)
            return SymbolRule(rule.mt5_symbol, norm, rule.contract_size, rule.leverage)

    # 2. Strip common broker suffixes (.pro, .raw, .r, m, etc.) and retry rule table
    cleaned = _BROKER_SUFFIX_RE.sub("", upper)
    for rule in cfg.symbol_rules:
        if rule.mt5_symbol.upper() == cleaned:
            norm = normalize_hl_coin(rule.hl_coin)
            return SymbolRule(rule.mt5_symbol, norm, rule.contract_size, rule.leverage)

    if cfg.strict_symbol_whitelist:
        return None

    # 3. Fallback: strip USD/USDT/USDC quote suffix for direct crypto tickers (e.g. ARBUSD -> ARB)
    coin = _QUOTE_SUFFIX_RE.sub("", cleaned)
    if not coin:
        return None
    return SymbolRule(mt5_symbol=upper, hl_coin=coin, contract_size=1.0)


def compute_effective_multiplier(
    cfg: ExecutorConfig,
    hl_equity: Optional[float],
    signal_equity: Optional[float],
) -> float:
    """Compute final multiplier, optionally scaling by (HL Equity / Signal Equity)."""
    mult = max(0.0, float(cfg.size_multiplier))
    if (
        cfg.scale_by_equity
        and hl_equity is not None
        and hl_equity > 0.0
        and signal_equity is not None
        and signal_equity > 0.0
    ):
        mult *= hl_equity / signal_equity
    return mult


def translate_level_to_hl_order(
    mt5_symbol: str,
    is_buy: bool,
    is_limit: bool,
    level: SignalLevel,
    cfg: ExecutorConfig,
    sz_decimals: int,
    mid_px: Optional[float],
    hl_equity: Optional[float] = None,
    signal_equity: Optional[float] = None,
) -> tuple[Optional[SizedOrder], str]:
    """Translate an MT5 signal level (lots -> base size & USD notional) into a Hyperliquid SizedOrder.

    Returns (SizedOrder, "") on success, or (None, reason) if skipped/rejected by safety rules.
    """
    rule = resolve_symbol_rule(mt5_symbol, cfg)
    if rule is None:
        return None, f"Symbol '{mt5_symbol}' is not in the Hyperliquid symbol whitelist."

    ref_px = level.entry if level.entry > 0 else (mid_px or 0.0)
    if ref_px <= 0.0:
        return None, f"No valid reference price for {rule.hl_coin} (entry=0 and mid unavailable)."

    eff_mult = compute_effective_multiplier(cfg, hl_equity, signal_equity)

    if level.lots is not None and level.lots > 0.0:
        raw_base_sz = level.lots * rule.contract_size * eff_mult
    elif cfg.fallback_notional_usd > 0.0:
        raw_base_sz = (cfg.fallback_notional_usd * eff_mult) / ref_px
    else:
        return (
            None,
            f"Signal #{level.ticket} ({mt5_symbol}) has no LOTS. Enable 'Show lot size' in the "
            "MT5 publisher or set a Fallback Notional (USD).",
        )

    sz = round_hl_size(raw_base_sz, sz_decimals)
    entry_px = round_hl_price(ref_px, sz_decimals)
    sl_px = round_hl_price(level.sl, sz_decimals) if level.sl > 0 else 0.0
    tp_px = round_hl_price(level.tp, sz_decimals) if level.tp > 0 else 0.0

    notional_usd = sz * entry_px
    if sz <= 0.0 or notional_usd < cfg.min_notional_usd:
        return (
            None,
            f"Translated size {sz} {rule.hl_coin} (${notional_usd:.2f}) is below minimum "
            f"notional (${cfg.min_notional_usd:.2f}). Adjust size multiplier or contract size.",
        )

    if cfg.max_notional_usd > 0.0 and notional_usd > cfg.max_notional_usd:
        return (
            None,
            f"Safety cap blocked {rule.hl_coin} #{level.ticket}: notional ${notional_usd:,.2f} "
            f"exceeds max_notional_usd (${cfg.max_notional_usd:,.2f}).",
        )

    leverage = rule.leverage if rule.leverage is not None else cfg.default_leverage
    return (
        SizedOrder(
            mt5_ticket=level.ticket,
            mt5_symbol=mt5_symbol,
            hl_coin=rule.hl_coin,
            is_buy=is_buy,
            is_limit=is_limit,
            sz=sz,
            entry_px=entry_px,
            sl_px=sl_px,
            tp_px=tp_px,
            notional_usd=round(notional_usd, 2),
            effective_multiplier=eff_mult,
            contract_size=rule.contract_size,
            sz_decimals=sz_decimals,
            leverage=leverage,
        ),
        "",
    )
