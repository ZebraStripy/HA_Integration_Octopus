"""Pure data helpers for the Octopus Kraken integration.

Nothing in here imports Home Assistant, so it can be unit tested on its own.
It turns raw REST / GraphQL JSON into small typed objects and answers
questions like "what is the rate right now?" or "is a Power Up window active?".
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

_MIN_DT = datetime.min.replace(tzinfo=timezone.utc)


def parse_dt(value: str | None) -> datetime | None:
    """Parse an ISO-8601 timestamp (handles 'Z' and +01:00 offsets)."""
    if not value:
        return None
    return datetime.fromisoformat(value)


# --------------------------------------------------------------------------
# Account / meter discovery (REST /accounts/{account}/)
# --------------------------------------------------------------------------
@dataclass(frozen=True)
class MeterInfo:
    """The import electricity meter point we report on."""

    mpan: str
    serials: tuple[str, ...]  # newest-first guess; consumption tries each
    tariff_code: str  # e.g. E-1R-AGILE-24-10-01-A
    product_code: str  # e.g. AGILE-24-10-01


def product_from_tariff(tariff_code: str) -> str:
    """E-1R-AGILE-24-10-01-A -> AGILE-24-10-01 (drop register prefix + region)."""
    parts = tariff_code.split("-")
    return "-".join(parts[2:-1])


def _active_agreement(agreements: list[dict[str, Any]], now: datetime) -> dict | None:
    for agreement in agreements:
        start = parse_dt(agreement.get("valid_from")) or _MIN_DT
        end = parse_dt(agreement.get("valid_to"))
        if start <= now and (end is None or now < end):
            return agreement
    return None


def parse_meter_info(account: dict[str, Any], now: datetime) -> MeterInfo:
    """Pick the first import meter point with a currently active agreement."""
    for prop in account.get("properties", []):
        if prop.get("moved_out_at"):  # a previous address
            continue
        for point in prop.get("electricity_meter_points", []):
            if point.get("is_export"):
                continue
            agreement = _active_agreement(point.get("agreements", []), now)
            if not agreement:
                continue
            serials = tuple(
                m["serial_number"]
                for m in reversed(point.get("meters", []))
                if m.get("serial_number")
            )
            tariff = agreement["tariff_code"]
            return MeterInfo(point["mpan"], serials, tariff, product_from_tariff(tariff))
    raise ValueError("No active import electricity agreement found on this account")


# --------------------------------------------------------------------------
# Unit rates (REST .../standard-unit-rates/)
# --------------------------------------------------------------------------
@dataclass(frozen=True)
class RatePeriod:
    """One period with a single unit rate. end=None means open-ended."""

    start: datetime
    end: datetime | None
    value_inc_vat: float  # pence per kWh
    value_exc_vat: float


def parse_rates(results: list[dict[str, Any]]) -> list[RatePeriod]:
    periods: list[RatePeriod] = []
    for row in results:
        # Some products list both payment methods; keep the direct-debit rate.
        if row.get("payment_method") == "NON_DIRECT_DEBIT":
            continue
        periods.append(
            RatePeriod(
                start=parse_dt(row.get("valid_from")) or _MIN_DT,
                end=parse_dt(row.get("valid_to")),
                value_inc_vat=float(row["value_inc_vat"]),
                value_exc_vat=float(row["value_exc_vat"]),
            )
        )
    periods.sort(key=lambda p: p.start)
    return periods


def clip_periods(periods: list[RatePeriod], start: datetime, end: datetime) -> list[RatePeriod]:
    """Return the parts of each period that fall inside [start, end)."""
    clipped: list[RatePeriod] = []
    for p in periods:
        s = max(p.start, start)
        e = min(p.end or end, end)
        if s < e:
            clipped.append(RatePeriod(s, e, p.value_inc_vat, p.value_exc_vat))
    return clipped


def summarise_rates(clipped: list[RatePeriod]) -> dict[str, Any] | None:
    """Time-weighted average plus min/max for already-clipped periods."""
    if not clipped:
        return None
    seconds = [(p.end - p.start).total_seconds() for p in clipped]  # type: ignore[operator]
    total = sum(seconds)
    avg_inc = sum(p.value_inc_vat * s for p, s in zip(clipped, seconds)) / total
    avg_exc = sum(p.value_exc_vat * s for p, s in zip(clipped, seconds)) / total
    return {
        "average_inc_vat": round(avg_inc, 4),
        "average_exc_vat": round(avg_exc, 4),
        "min_inc_vat": min(p.value_inc_vat for p in clipped),
        "max_inc_vat": max(p.value_inc_vat for p in clipped),
        "period_count": len(clipped),
    }


def rate_at(periods: list[RatePeriod], now: datetime) -> RatePeriod | None:
    found = None
    for p in periods:
        if p.start <= now and (p.end is None or now < p.end):
            found = p
    return found


def next_rate_change(periods: list[RatePeriod], now: datetime) -> datetime | None:
    edges = [p.start for p in periods if p.start > now]
    edges += [p.end for p in periods if p.end is not None and p.end > now]
    return min(edges) if edges else None


# --------------------------------------------------------------------------
# Consumption (REST .../consumption/)
# --------------------------------------------------------------------------
@dataclass(frozen=True)
class ConsumptionInterval:
    start: datetime
    end: datetime
    kwh: float


def parse_consumption(results: list[dict[str, Any]]) -> list[ConsumptionInterval]:
    out = [
        ConsumptionInterval(
            parse_dt(r["interval_start"]), parse_dt(r["interval_end"]), float(r["consumption"])
        )
        for r in results
    ]
    out.sort(key=lambda i: i.start)
    return out


def sum_between(
    intervals: list[ConsumptionInterval], start: datetime, end: datetime
) -> tuple[float, int] | None:
    """(total kWh, interval count) for intervals starting in [start, end), or None."""
    chosen = [i for i in intervals if start <= i.start < end]
    if not chosen:
        return None
    return round(sum(i.kwh for i in chosen), 3), len(chosen)


# --------------------------------------------------------------------------
# Flexibility campaign events: Power Up / Power Down windows (GraphQL)
# --------------------------------------------------------------------------
@dataclass(frozen=True)
class FlexEvent:
    code: str
    name: str
    start: datetime
    end: datetime
    joined: bool  # isEventParticipant


def parse_events(edges: list[dict[str, Any]] | None) -> list[FlexEvent]:
    events: list[FlexEvent] = []
    for edge in edges or []:
        node = (edge or {}).get("node") or {}
        start, end = parse_dt(node.get("startAt")), parse_dt(node.get("endAt"))
        if start is None or end is None:
            continue
        events.append(
            FlexEvent(
                code=node.get("code") or "",
                name=node.get("name") or "",
                start=start,
                end=end,
                joined=bool(node.get("isEventParticipant")),
            )
        )
    events.sort(key=lambda e: e.start)
    return events


def active_event(events: list[FlexEvent], now: datetime, joined_only: bool = False) -> FlexEvent | None:
    for e in events:
        if e.start <= now < e.end and (e.joined or not joined_only):
            return e
    return None


def upcoming_events(events: list[FlexEvent], now: datetime, limit: int = 10) -> list[FlexEvent]:
    """Events that are in progress or still to come, soonest first."""
    return [e for e in events if e.end > now][:limit]


def next_joined_event(events: list[FlexEvent], now: datetime) -> FlexEvent | None:
    for e in events:
        if e.end > now and e.joined:
            return e
    return None
