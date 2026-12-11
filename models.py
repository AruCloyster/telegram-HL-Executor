from __future__ import annotations

from dataclasses import dataclass, field
import re
from typing import Any, Optional

_SAFE_SESSION_RE = re.compile(r"[^A-Za-z0-9_-]+")


def sanitize_session_name(raw: str) -> str:
    cleaned = _SAFE_SESSION_RE.sub("", str(raw or "").strip())[:64]
    return cleaned or "hl_telegram_session"


@dataclass(frozen=True)
class SymbolRule:
    mt5_symbol: str
    hl_coin: str
    contract_size: float = 1.0  # Base units per 1.00 MT5 lot (e.g. XAUUSD=100 oz, BTCUSD=1 BTC)
    leverage: Optional[int] = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "mt5_symbol": self.mt5_symbol,
            "hl_coin": self.hl_coin,
            "contract_size": self.contract_size,
            "leverage": self.leverage,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "SymbolRule":
        lev_raw = data.get("leverage")
        lev = int(lev_raw) if lev_raw not in (None, "", 0) else None
        return cls(
            mt5_symbol=str(data.get("mt5_symbol", "")).strip().upper(),
            hl_coin=str(data.get("hl_coin", "")).strip(),
            contract_size=max(1e-9, float(data.get("contract_size", 1.0))),
            leverage=lev,
        )


DEFAULT_SYMBOL_RULES: tuple[SymbolRule, ...] = (
    SymbolRule("XAUUSD", "xyz:GOLD", contract_size=100.0),
    SymbolRule("GOLD", "xyz:GOLD", contract_size=100.0),
    SymbolRule("XAGUSD", "xyz:SILVER", contract_size=5000.0),
    SymbolRule("BTCUSD", "BTC", contract_size=1.0),
    SymbolRule("BTCUSDT", "BTC", contract_size=1.0),
    SymbolRule("ETHUSD", "ETH", contract_size=1.0),
    SymbolRule("ETHUSDT", "ETH", contract_size=1.0),
    SymbolRule("SOLUSD", "SOL", contract_size=1.0),
    SymbolRule("SOLUSDT", "SOL", contract_size=1.0),
    SymbolRule("XRPUSD", "XRP", contract_size=1.0),
)


@dataclass(frozen=True)
class ExecutorConfig:
    # Hyperliquid connection & safety
    network: str = "testnet"  # "testnet" | "mainnet"
    dry_run: bool = True
    account_address: str = ""  # Main / Vault 0x... address
    api_private_key: str = ""  # Agent / API wallet private key (0x...)
    default_leverage: int = 5
    cross_margin: bool = True
    slippage_pct: float = 0.5  # Market & trigger-market slippage tolerance (%)

    # Sizing & risk
    size_multiplier: float = 1.0
    scale_by_equity: bool = False  # If True and signal has EQUITY: (HL_equity / signal_equity) * multiplier
    fallback_notional_usd: float = 0.0  # Used only when signal omits LOTS (0 = skip safely)
    min_notional_usd: float = 10.5  # Hyperliquid minimum order value is $10
    max_notional_usd: float = 5000.0  # Hard safety cap per order (0 = disabled)
    strict_symbol_whitelist: bool = False
    open_if_limit_missed: bool = False  # If True, LIMIT_FILLED opens market if LIMIT_NEW wasn't tracked
    symbol_rules: tuple[SymbolRule, ...] = DEFAULT_SYMBOL_RULES

    # Telegram reader
    telegram_mode: str = "telethon"  # "telethon" | "bot_api"
    tg_api_id: str = ""
    tg_api_hash: str = ""
    tg_channel: str = ""  # @username or numeric -100... chat/channel id
    tg_session_name: str = "hl_telegram_session"
    tg_bot_token: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "network": self.network,
            "dry_run": self.dry_run,
            "account_address": self.account_address,
            "api_private_key": self.api_private_key,
            "default_leverage": self.default_leverage,
            "cross_margin": self.cross_margin,
            "slippage_pct": str(self.slippage_pct),
            "size_multiplier": str(self.size_multiplier),
            "scale_by_equity": self.scale_by_equity,
            "fallback_notional_usd": str(self.fallback_notional_usd),
            "min_notional_usd": str(self.min_notional_usd),
            "max_notional_usd": str(self.max_notional_usd),
            "strict_symbol_whitelist": self.strict_symbol_whitelist,
            "open_if_limit_missed": self.open_if_limit_missed,
            "symbol_rules": [r.to_dict() for r in self.symbol_rules],
            "telegram_mode": self.telegram_mode,
            "tg_api_id": self.tg_api_id,
            "tg_api_hash": self.tg_api_hash,
            "tg_channel": self.tg_channel,
            "tg_session_name": self.tg_session_name,
            "tg_bot_token": self.tg_bot_token,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "ExecutorConfig":
        def _f(key: str, default: float) -> float:
            try:
                return float(data.get(key, default))
            except (TypeError, ValueError):
                return default

        def _i(key: str, default: int) -> int:
            try:
                return int(data.get(key, default))
            except (TypeError, ValueError):
                return default

        raw_rules = data.get("symbol_rules")
        if isinstance(raw_rules, list) and raw_rules:
            rules = tuple(
                SymbolRule.from_dict(r)
                for r in raw_rules
                if isinstance(r, dict) and str(r.get("mt5_symbol", "")).strip() and str(r.get("hl_coin", "")).strip()
            )
        else:
            rules = DEFAULT_SYMBOL_RULES

        network = str(data.get("network", "testnet")).strip().lower()
        if network not in ("testnet", "mainnet"):
            network = "testnet"

        tg_mode = str(data.get("telegram_mode", "telethon")).strip().lower()
        if tg_mode not in ("telethon", "bot_api"):
            tg_mode = "telethon"

        return cls(
            network=network,
            dry_run=bool(data.get("dry_run", True)),
            account_address=str(data.get("account_address", "")).strip(),
            api_private_key=str(data.get("api_private_key", "")).strip(),
            default_leverage=max(1, min(100, _i("default_leverage", 5))),
            cross_margin=bool(data.get("cross_margin", True)),
            slippage_pct=max(0.05, min(10.0, _f("slippage_pct", 0.5))),
            size_multiplier=max(0.0001, _f("size_multiplier", 1.0)),
            scale_by_equity=bool(data.get("scale_by_equity", False)),
            fallback_notional_usd=max(0.0, _f("fallback_notional_usd", 0.0)),
            min_notional_usd=max(1.0, _f("min_notional_usd", 10.5)),
            max_notional_usd=max(0.0, _f("max_notional_usd", 5000.0)),
            strict_symbol_whitelist=bool(data.get("strict_symbol_whitelist", False)),
            open_if_limit_missed=bool(data.get("open_if_limit_missed", False)),
            symbol_rules=rules,
            telegram_mode=tg_mode,
            tg_api_id=str(data.get("tg_api_id", "")).strip(),
            tg_api_hash=str(data.get("tg_api_hash", "")).strip(),
            tg_channel=str(data.get("tg_channel", "")).strip(),
            tg_session_name=sanitize_session_name(
                str(data.get("tg_session_name", "hl_telegram_session"))
            ),
            tg_bot_token=str(data.get("tg_bot_token", "")).strip(),
        )


@dataclass(frozen=True)
class SignalLevel:
    ticket: int
    entry: float
    sl: float
    tp: float
    lots: Optional[float]


@dataclass(frozen=True)
class ParsedSignal:
    event: str
    symbol: str
    action: str  # BUY | SELL | BUY_LIMIT | SELL_LIMIT
    is_buy: bool
    is_limit: bool
    levels: tuple[SignalLevel, ...]
    close_pct: Optional[float] = None
    add_pct: Optional[float] = None
    lots_delta: Optional[float] = None
    lots_remaining: Optional[float] = None
    close_reason: str = ""
    signal_equity: Optional[float] = None
    signal_balance: Optional[float] = None
    currency: str = ""
    raw_fields: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class SizedOrder:
    mt5_ticket: int
    mt5_symbol: str
    hl_coin: str
    is_buy: bool
    is_limit: bool
    sz: float
    entry_px: float
    sl_px: float
    tp_px: float
    notional_usd: float
    effective_multiplier: float
    contract_size: float
    sz_decimals: int
    leverage: int


@dataclass
class TrackedTicket:
    mt5_ticket: int
    hl_coin: str
    is_buy: bool
    sz: float
    entry_px: float
    sl_px: float = 0.0
    tp_px: float = 0.0
    is_limit: bool = False
    entry_oid: Optional[int] = None
    sl_oid: Optional[int] = None
    tp_oid: Optional[int] = None
    filled: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "mt5_ticket": self.mt5_ticket,
            "hl_coin": self.hl_coin,
            "is_buy": self.is_buy,
            "sz": self.sz,
            "entry_px": self.entry_px,
            "sl_px": self.sl_px,
            "tp_px": self.tp_px,
            "is_limit": self.is_limit,
            "entry_oid": self.entry_oid,
            "sl_oid": self.sl_oid,
            "tp_oid": self.tp_oid,
            "filled": self.filled,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "TrackedTicket":
        return cls(
            mt5_ticket=int(data["mt5_ticket"]),
            hl_coin=str(data["hl_coin"]),
            is_buy=bool(data["is_buy"]),
            sz=float(data["sz"]),
            entry_px=float(data["entry_px"]),
            sl_px=float(data.get("sl_px", 0.0)),
            tp_px=float(data.get("tp_px", 0.0)),
            is_limit=bool(data.get("is_limit", False)),
            entry_oid=int(data["entry_oid"]) if data.get("entry_oid") is not None else None,
            sl_oid=int(data["sl_oid"]) if data.get("sl_oid") is not None else None,
            tp_oid=int(data["tp_oid"]) if data.get("tp_oid") is not None else None,
            filled=bool(data.get("filled", False)),
        )
