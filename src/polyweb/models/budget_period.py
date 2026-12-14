"""UTC calendar windows shared by provider and pool budgets."""

from collections.abc import Mapping
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from typing import Any, Literal

BudgetPeriod = Literal["day", "week", "month"]
PERIOD_SECONDS: dict[BudgetPeriod, int] = {"day": 86400, "week": 604800, "month": 2592000}


def window_start(now: datetime, period_seconds: int | None) -> str:
    """Return the UTC calendar day, Monday week, or month start as an ISO date."""
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("budget time must be timezone-aware")
    date = now.astimezone(UTC).date()
    if period_seconds == 86400:
        pass
    elif period_seconds == 604800:
        date -= timedelta(days=date.weekday())
    elif period_seconds in (2592000, None):
        date = date.replace(day=1)
    else:
        raise ValueError("invalid budget window")
    return date.isoformat()


def window_bounds(now: datetime, period: BudgetPeriod) -> tuple[str, str]:
    """Return inclusive ISO date bounds using the shared calendar start."""
    start = window_start(now, PERIOD_SECONDS[period])
    date = datetime.fromisoformat(start).date()
    if period == "month":
        end = (date + timedelta(days=32)).replace(day=1) - timedelta(days=1)
    else:
        end = date + timedelta(days=0 if period == "day" else 6)
    return start, end.isoformat()


def budget_denial_detail(
    cap: Decimal | None = None, rem: Decimal | None = None, win: str | None = None, rst: Any = None
) -> dict[str, str]:
    out: dict[str, str] = {}
    for k, v in (("cap_usd", cap), ("remaining_usd", rem)):
        if isinstance(v, Decimal) and v.is_finite() and (k != "cap_usd" or v >= 0):
            s = format(max(Decimal("0"), v), "f")
            out[k] = (s.rstrip("0").rstrip(".") if "." in s else s) or "0"
    if isinstance(win, str) and (w := win.strip()):
        out["window"] = w
    if isinstance(rst, datetime):
        dt = rst if rst.tzinfo else rst.replace(tzinfo=UTC)
        out["reset_at"] = dt.astimezone(UTC).isoformat()
    elif isinstance(rst, str) and (r := rst.strip()):
        out["reset_at"] = r
    return out


def pool_window_params(pool_id: Any, now: datetime) -> dict[str, str]:
    d, w, m = window_start(now, 86400), window_start(now, 604800), window_start(now, 2592000)
    return {"pool": str(pool_id), "day": d, "week": w, "month": m}


def pool_budget_detail(row: Any, now: datetime) -> dict[str, str]:
    if row is None or row[0] is None:
        return {}
    lim, ws, spent = int(row[0]), None if row[1] is None else int(row[1]), int(row[2] or 0)
    p: BudgetPeriod = "day" if ws == 86400 else ("week" if ws == 604800 else "month")
    end = date.fromisoformat(window_bounds(now, p)[1]) + timedelta(days=1)
    rem, rst = Decimal(max(0, lim - spent)) / 1_000_000, datetime.combine(end, time.min, tzinfo=UTC)
    return budget_denial_detail(Decimal(lim) / 1_000_000, rem, p, rst)


def extract_budget_context(src: Mapping[str, Any] | None) -> dict[str, str]:
    if not isinstance(src, Mapping):
        return {}
    d, out = src.get("detail"), dict[str, str]()
    cands = (src, src.get("details"), d.get("details") if isinstance(d, Mapping) else None)
    for m in cands:
        if isinstance(m, Mapping):
            for k in ("cap_usd", "remaining_usd", "window", "reset_at"):
                v = m.get(k)
                if k not in out and isinstance(v, str) and 0 < len(c := v.strip()) <= 64:
                    out[k] = c
    return out


def format_budget_summary(ctx: Mapping[str, str] | None) -> str:
    pairs = (("cap_usd", "cap=$"), ("remaining_usd", "remaining=$"), ("window", "window="))
    parts = [f"{p}{ctx[k]}" for k, p in (*pairs, ("reset_at", "resets=")) if ctx and ctx.get(k)]
    return f" ({', '.join(parts)})" if parts else ""
