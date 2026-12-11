from __future__ import annotations

from typing import Optional

from models import ParsedSignal, SignalLevel

KNOWN_EVENTS = frozenset(
    {
        "OPEN",
        "GRID_OPEN",
        "LIMIT_NEW",
        "GRID_LIMIT_NEW",
        "LIMIT_FILLED",
        "GRID_LIMIT_FILLED",
        "LIMIT_MODIFY",
        "GRID_LIMIT_MODIFY",
        "LIMIT_CANCEL",
        "GRID_LIMIT_CANCEL",
        "MODIFY",
        "GRID_MODIFY",
        "PARTIAL_CLOSE",
        "SCALE_IN",
        "CLOSE",
        "GRID_CLOSE",
    }
)


def _opt_float(raw: Optional[str]) -> Optional[float]:
    if raw is None:
        return None
    s = raw.strip()
    if not s or s.upper() in ("MARKET", "NONE", "NULL", "N/A"):
        return None
    try:
        return float(s)
    except ValueError:
        return None


def _csv_floats(raw: Optional[str]) -> list[float]:
    if not raw:
        return []
    out: list[float] = []
    for part in raw.split(","):
        val = _opt_float(part)
        out.append(val if val is not None else 0.0)
    return out


def _csv_ints(raw: Optional[str]) -> list[int]:
    if not raw:
        return []
    out: list[int] = []
    for part in raw.split(","):
        p = part.strip()
        if p:
            out.append(int(p))
    return out


def _expand_grid_series(
    explicit_csv: Optional[str],
    uniform_val: Optional[str],
    start_val: Optional[str],
    end_val: Optional[str],
    count: int,
) -> list[float]:
    if explicit_csv:
        vals = _csv_floats(explicit_csv)
        if len(vals) == count:
            return vals
    u = _opt_float(uniform_val)
    if u is not None:
        return [u] * count
    s = _opt_float(start_val)
    e = _opt_float(end_val)
    if s is not None and e is not None and count > 1:
        step = (e - s) / (count - 1)
        return [s + step * i for i in range(count)]
    if s is not None:
        return [s] * count
    return [0.0] * count


def parse_machine_signal(text: str) -> Optional[ParsedSignal]:
    """Parse Clean-Format KEY=VALUE Telegram text into a structured ParsedSignal.

    Returns None if the message is not a valid machine-code trade signal (e.g. chat chatter
    or human-formatted HTML messages).
    """
    if not text or "=" not in text or len(text) > 16384:
        return None

    fields: dict[str, str] = {}
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or "=" not in line:
            continue
        k, v = line.split("=", 1)
        key = k.strip().upper()
        if key:
            fields[key] = v.strip()

    event = fields.get("EVENT", "").upper()
    if event not in KNOWN_EVENTS:
        return None

    symbol = fields.get("SYMBOL", "").strip()
    action = fields.get("ACTION", "").upper()
    if not symbol or action not in ("BUY", "SELL", "BUY_LIMIT", "SELL_LIMIT"):
        return None

    is_buy = action.startswith("BUY")
    is_limit = action.endswith("_LIMIT")

    is_grid = event.startswith("GRID_")
    levels: list[SignalLevel] = []

    if is_grid:
        tickets = _csv_ints(fields.get("TICKETS"))
        count = int(fields["COUNT"]) if fields.get("COUNT", "").isdigit() else len(tickets)
        if count <= 0:
            return None
        if len(tickets) != count:
            tickets = list(range(1, count + 1))

        entries = _expand_grid_series(
            fields.get("ENTRIES"),
            fields.get("ENTRY"),
            fields.get("ENTRY_START"),
            fields.get("ENTRY_END"),
            count,
        )
        sls = _expand_grid_series(
            fields.get("SLS"),
            fields.get("SL"),
            fields.get("SL_START"),
            fields.get("SL_END"),
            count,
        )
        tps = _expand_grid_series(
            fields.get("TPS"),
            fields.get("TP"),
            fields.get("TP_START"),
            fields.get("TP_END"),
            count,
        )

        lots_list: list[Optional[float]]
        if fields.get("LOTS_EACH"):
            parsed_lots = _csv_floats(fields.get("LOTS_EACH"))
            lots_list = [v if v > 0 else None for v in parsed_lots]
            if len(lots_list) != count:
                lots_list = [None] * count
        elif _opt_float(fields.get("LOTS_TOTAL")) is not None:
            per = _opt_float(fields.get("LOTS_TOTAL")) / count  # type: ignore[operator]
            lots_list = [per] * count
        elif _opt_float(fields.get("LOTS")) is not None:
            lots_list = [_opt_float(fields.get("LOTS"))] * count
        else:
            lots_list = [None] * count

        for tk, entry, sl, tp, lot in zip(tickets, entries, sls, tps, lots_list):
            levels.append(SignalLevel(ticket=tk, entry=entry, sl=sl, tp=tp, lots=lot))
    else:
        ticket_raw = fields.get("TICKET", "0").strip()
        try:
            ticket = int(ticket_raw)
        except ValueError:
            ticket = 0
        entry = _opt_float(fields.get("ENTRY"))
        if entry is None:
            entry = _opt_float(fields.get("OPEN")) or 0.0
        sl = _opt_float(fields.get("SL")) or 0.0
        tp = _opt_float(fields.get("TP")) or 0.0
        lot = _opt_float(fields.get("LOTS"))
        levels.append(SignalLevel(ticket=ticket, entry=entry, sl=sl, tp=tp, lots=lot))

    return ParsedSignal(
        event=event,
        symbol=symbol,
        action=action,
        is_buy=is_buy,
        is_limit=is_limit,
        levels=tuple(levels),
        close_pct=_opt_float(fields.get("CLOSE_PCT")),
        add_pct=_opt_float(fields.get("ADD_PCT")),
        lots_delta=_opt_float(fields.get("LOTS_DELTA")),
        lots_remaining=_opt_float(fields.get("LOTS_REMAINING")),
        close_reason=fields.get("REASON", "").upper(),
        signal_equity=_opt_float(fields.get("EQUITY")),
        signal_balance=_opt_float(fields.get("BALANCE")),
        currency=fields.get("CURRENCY", "").upper(),
        raw_fields=fields,
    )
