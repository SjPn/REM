from __future__ import annotations

import math
import re
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, Form, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from app.db import get_db
from app.db.models import DealHypothesis, Listing, Property, PropertyEvent, WatchFilter
from app.domain.fingerprint import phone_digits
from app.domain.listing_stats import is_excluded_from_stats, set_stats_exclusion
from app.domain.market_history import ensure_today_snapshot, series_for_charts
from app.domain.market_stats import (
    KYIV_DISTRICTS,
    compute_all_market_stats,
    count_active_inventory,
    district_label_ru,
    normalize_district,
    pick_rent_market_slice,
    rough_yield_by_district,
    to_usd,
)
from app.domain.deals_preview import deal_bucket_counts, recent_deal_hypotheses
from app.domain.pricing import effective_listing_psm_usd, sanitize_price_per_sqm
from app.domain.selection_stats import selection_price_stats
from app.domain.ttl_cache import cache_clear
from app.domain.search import listing_text_search_filter, search_relevance_tier
from app.domain.seller_stress import compute_seller_stress
from app.domain.signals import (
    OPEX_UNKNOWN,
    OPEX_WITH,
    OPEX_WITHOUT,
    activity_summary,
    below_market_hint,
    MarketHint,
    classify_seller,
    listing_ids_for_new_objects,
    listing_ids_for_price_drops,
    listing_ids_for_vanished,
    listing_psm_usd,
    resolve_listing_opex,
)
from app.domain.listing_urls import listing_portal_url
from app.domain.enums import EventType

templates = Jinja2Templates(directory=str(Path(__file__).resolve().parent / "templates"))
router = APIRouter()

_SORT_VALUES = frozenset(
    {
        "newest",
        "oldest",
        "price_asc",
        "price_desc",
        "area_asc",
        "area_desc",
        "psm_asc",
        "psm_desc",
        "dom_asc",
        "dom_desc",
    }
)


def _days_on_market(first_seen_at: datetime | None) -> int | None:
    if first_seen_at is None:
        return None
    fs = first_seen_at
    if fs.tzinfo is None:
        fs = fs.replace(tzinfo=timezone.utc)
    return max(0, (datetime.now(timezone.utc) - fs).days)


def _parse_optional_float(value: float | str | None) -> float | None:
    """Accept missing / empty form fields (browsers send price_min=)."""
    if value is None:
        return None
    if isinstance(value, str):
        value = value.strip()
        if not value:
            return None
    try:
        v = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(v) or v < 0:
        return None
    return v


def _empty_as_none(value: str | None) -> str | None:
    if value is None:
        return None
    value = value.strip()
    return value or None


def _parse_optional_choice(value: str | None, allowed: set[str]) -> str | None:
    value = _empty_as_none(value)
    if value is None or value not in allowed:
        return None
    return value


def _listing_price_usd(lst: Listing) -> float | None:
    if lst.price is None:
        return None
    try:
        return to_usd(float(lst.price), lst.currency)
    except (TypeError, ValueError):
        return None


def _sql_order(sort: str, *, period: str | None):
    if sort == "price_asc":
        return Listing.price.asc()
    if sort == "price_desc":
        return Listing.price.desc()
    if sort == "area_asc":
        return Listing.area_sqm.asc()
    if sort == "area_desc":
        return Listing.area_sqm.desc()
    if sort == "psm_asc":
        return Listing.price_per_sqm.asc()
    if sort == "psm_desc":
        return Listing.price_per_sqm.desc()
    if sort == "oldest":
        return Listing.first_seen_at.asc()
    # newest
    if period:
        return Listing.first_seen_at.desc()
    return Listing.last_seen_at.desc()


def _sort_listings_in_memory(
    rows: list[Listing], sort: str, *, q: str | None = None
) -> list[Listing]:
    """Stable-ish sorts; USD for price/psm so UAH and USD don't mix wrongly.

    When ``q`` has a street + house number, full matches (street+N) rank above
    other hits on the same street; the chosen sort stays within each tier.
    """
    reverse = sort.endswith("_desc") or sort == "newest"

    def key_price(x: Listing):
        v = _listing_price_usd(x)
        return (v is None, v if v is not None else 0.0)

    def key_area(x: Listing):
        v = float(x.area_sqm) if x.area_sqm is not None else None
        return (v is None, v if v is not None else 0.0)

    def key_psm(x: Listing):
        v = listing_psm_usd(
            x.price, x.currency, x.area_sqm, deal_type=x.deal_type, price_per_sqm=x.price_per_sqm
        )
        return (v is None, v if v is not None else 0.0)

    def key_seen(x: Listing):
        ts = x.first_seen_at if sort in ("newest", "oldest") else x.last_seen_at
        return ts or datetime.min.replace(tzinfo=timezone.utc)

    def key_dom(x: Listing):
        d = _days_on_market(x.first_seen_at)
        return (d is None, d if d is not None else 0)

    if sort in ("price_asc", "price_desc"):
        rows = sorted(rows, key=key_price, reverse=reverse)
    elif sort in ("area_asc", "area_desc"):
        rows = sorted(rows, key=key_area, reverse=reverse)
    elif sort in ("psm_asc", "psm_desc"):
        rows = sorted(rows, key=key_psm, reverse=reverse)
    elif sort in ("dom_asc", "dom_desc"):
        rows = sorted(rows, key=key_dom, reverse=reverse)
    elif sort == "oldest":
        rows = sorted(rows, key=key_seen, reverse=False)
    elif sort == "newest":
        rows = sorted(rows, key=key_seen, reverse=True)
    if (q or "").strip():
        # Stable: keep previous order inside the same relevance tier.
        rows = sorted(
            rows, key=lambda x: search_relevance_tier(x, q), reverse=True
        )
    return rows


def _apply_range_filters(
    rows: list[Listing],
    *,
    price_min: float | None,
    price_max: float | None,
    area_min: float | None,
    area_max: float | None,
    deal_type: str | None = None,
) -> list[Listing]:
    """Price box is the monthly total for sale and $/м²·мес for rent."""
    rent = (deal_type or "").lower() == "rent"
    out: list[Listing] = []
    for x in rows:
        if area_min is not None:
            if x.area_sqm is None or float(x.area_sqm) < area_min:
                continue
        if area_max is not None:
            if x.area_sqm is None or float(x.area_sqm) > area_max:
                continue
        if price_min is not None or price_max is not None:
            if rent or (x.deal_type or "").lower() == "rent":
                usd = effective_listing_psm_usd(
                    x.price,
                    x.currency,
                    x.area_sqm,
                    deal_type=x.deal_type or "rent",
                    price_per_sqm=x.price_per_sqm,
                )
            else:
                usd = _listing_price_usd(x)
            if usd is None:
                continue
            if price_min is not None and usd < price_min:
                continue
            if price_max is not None and usd > price_max:
                continue
        out.append(x)
    return out


def _fmt_price(price: float | None, currency: str | None) -> str:
    if price is None:
        return "—"
    try:
        if not math.isfinite(float(price)) or float(price) <= 0:
            return "—"
    except (TypeError, ValueError):
        return "—"
    cur = (currency or "").upper() or ""
    value = float(price)
    if value >= 1000:
        return f"{value:,.0f} {cur}".replace(",", " ")
    return f"{value:g} {cur}".strip()


def _fmt_psm(value: float | None, deal_type: str = "sale") -> str:
    if value is None:
        return "—"
    suffix = "/м²" if deal_type == "sale" else "/м²·мес"
    if value >= 100:
        return f"{value:,.0f} $".replace(",", " ") + suffix
    return f"{value:.1f} $".replace(",", " ") + suffix


def _listing_psm_value(
    price: float | None,
    area_sqm: float | None,
    price_per_sqm: float | None = None,
    deal_type: str | None = None,
    currency: str | None = None,
) -> float | None:
    native = sanitize_price_per_sqm(
        price=price,
        currency=currency,
        area_sqm=area_sqm,
        deal_type=deal_type,
        price_per_sqm=price_per_sqm,
    )
    if native is None:
        return None
    cur = (currency or "USD").upper()
    if cur == "USD":
        return native
    usd = to_usd(native, currency)
    return usd if usd is not None else native


def _fmt_listing_psm(
    price: float | None,
    currency: str | None,
    area_sqm: float | None,
    deal_type: str | None = None,
    price_per_sqm: float | None = None,
) -> str:
    usd = effective_listing_psm_usd(
        price,
        currency,
        area_sqm,
        deal_type=deal_type,
        price_per_sqm=price_per_sqm,
    )
    if usd is None:
        return ""
    suffix = "/м²·мес" if (deal_type or "").lower() == "rent" else "/м²"
    if usd >= 100:
        num = f"{usd:,.0f}".replace(",", " ")
    else:
        num = f"{usd:.1f}"
    return f"{num} ${suffix}".strip()


_DEAL_TYPE_UA = {"sale": "Продажа", "rent": "Аренда"}
_BUCKET_UA = {
    "likely_deal": "Похоже на сделку",
    "ambiguous": "Неясно",
    "likely_withdrawn": "Скорее просто сняли",
}
_STATUS_UA = {
    "active": "В сети",
    "vanished": "Снято",
    "sold": "Продано",
    "rented": "Сдано",
    "sold_marked": "Продано (с сайта)",
    "rented_marked": "Сдано (с сайта)",
    "relisted": "Снова в сети",
}
_EVENT_UA = {
    "appeared": "Появилось",
    "price_changed": "Цена изменилась",
    "status_changed": "Статус изменился",
    "vanished": "Снято с сайта",
    "relisted": "Снова выставили",
    "content_changed": "Текст обновили",
}
_SELLER_UA = {"owner": "Собственник", "agency": "Агентство", "unknown": "Неизвестно"}
_OPEX_RU = {
    OPEX_WITH: "С OPEX",
    OPEX_WITHOUT: "Без OPEX",
    OPEX_UNKNOWN: "OPEX не указан",
}


def _ua_deal_type(value: str | None) -> str:
    if not value:
        return ""
    return _DEAL_TYPE_UA.get(value, value)


def _ua_bucket(value: str | None) -> str:
    if not value:
        return ""
    return _BUCKET_UA.get(value, value)


def _ua_status(value: str | None) -> str:
    if not value:
        return ""
    return _STATUS_UA.get(value, value)


def _ua_event(value: str | None) -> str:
    if not value:
        return ""
    return _EVENT_UA.get(value, value)


def _ua_seller(value: str | None) -> str:
    if not value:
        return ""
    return _SELLER_UA.get(value, value)


def _ua_opex(value: str | None) -> str:
    if not value:
        return ""
    return _OPEX_RU.get(value, value)


templates.env.globals["fmt_price"] = _fmt_price
templates.env.globals["fmt_psm"] = _fmt_psm
templates.env.globals["fmt_listing_psm"] = _fmt_listing_psm
templates.env.globals["ua_deal_type"] = _ua_deal_type
templates.env.globals["ua_bucket"] = _ua_bucket
templates.env.globals["ua_status"] = _ua_status
templates.env.globals["ua_event"] = _ua_event
templates.env.globals["ua_seller"] = _ua_seller
templates.env.globals["ua_opex"] = _ua_opex
templates.env.globals["district_ru"] = district_label_ru


def _period_since(period: str | None) -> datetime | None:
    if period == "24h":
        return datetime.now(timezone.utc) - timedelta(hours=24)
    if period == "7d":
        return datetime.now(timezone.utc) - timedelta(days=7)
    return None


def _phone_freq(db: Session) -> Counter[str]:
    """Legacy listing-count map (kept for callers that only need frequency)."""
    intel = _phone_intel(db)
    return Counter({d: int(v["listings"]) for d, v in intel.items()})


def _phone_intel(db: Session) -> dict[str, dict]:
    """Per phone digits: listing count, unique properties, sources per property."""
    from app.domain.ttl_cache import cache_get

    def _build() -> dict[str, dict]:
        out: dict[str, dict] = {}
        rows = db.execute(
            select(Listing.phone, Listing.property_id, Listing.source).where(
                Listing.phone.is_not(None)
            )
        ).all()
        for phone, pid, source in rows:
            digits = phone_digits(phone)
            if not digits:
                continue
            slot = out.setdefault(
                digits,
                {"listings": 0, "properties": set(), "prop_sources": {}},
            )
            slot["listings"] += 1
            if pid is not None:
                ipid = int(pid)
                slot["properties"].add(ipid)
                srcs = slot["prop_sources"].setdefault(ipid, set())
                if source:
                    srcs.add(str(source))
        # freeze sets for cache safety
        frozen: dict[str, dict] = {}
        for d, slot in out.items():
            frozen[d] = {
                "listings": int(slot["listings"]),
                "properties": frozenset(slot["properties"]),
                "prop_sources": {
                    pid: frozenset(srcs) for pid, srcs in slot["prop_sources"].items()
                },
            }
        return frozen

    return cache_get("phone_intel", 120.0, _build)


def _fmt_phone(phone: str | None) -> str:
    if not phone:
        return ""
    digits = re.sub(r"\D+", "", phone)
    if len(digits) >= 12 and digits.startswith("380"):
        local = digits[-9:]
        return f"+380 {local[:2]} {local[2:5]} {local[5:7]} {local[7:9]}"
    if len(digits) == 10 and digits.startswith("0"):
        return f"+38 {digits[:3]} {digits[3:6]} {digits[6:8]} {digits[8:10]}"
    if len(digits) == 9:
        return f"+380 {digits[:2]} {digits[2:5]} {digits[5:7]} {digits[7:9]}"
    return phone.strip()


def _tel_href(phone: str | None) -> str | None:
    digits = phone_digits(phone)
    if not digits:
        return None
    # UA display digits are last 10; dial with country code.
    if len(digits) == 10 and digits.startswith("0"):
        return f"tel:+38{digits}"
    if digits.startswith("380"):
        return f"tel:+{digits}"
    return f"tel:+{digits}"


templates.env.globals["listing_portal_url"] = listing_portal_url
templates.env.globals["tel_href"] = _tel_href

# SQLite default SQLITE_MAX_VARIABLE_NUMBER ≈ 999; keep headroom.
_SQL_IN_CHUNK = 400


def _chunks(items: list, size: int = _SQL_IN_CHUNK):
    for i in range(0, len(items), size):
        yield items[i : i + size]


def _in_chunks(column, ids: list[int]):
    """SQLite-safe IN / OR-of-IN for large id lists."""
    uniq = list({int(i) for i in ids if i is not None})
    if not uniq:
        return column == -1
    parts = [column.in_(chunk) for chunk in _chunks(uniq)]
    if len(parts) == 1:
        return parts[0]
    return or_(*parts)


def _portal_counts(db: Session, property_ids: list[int]) -> dict[int, int]:
    """Distinct active portals per property (not raw listing count)."""
    if not property_ids:
        return {}
    uniq = list({int(p) for p in property_ids if p is not None})
    out: dict[int, int] = {}
    for chunk in _chunks(uniq):
        rows = db.execute(
            select(Listing.property_id, func.count(func.distinct(Listing.source)))
            .where(
                Listing.property_id.in_(chunk),
                Listing.status.in_(["active", "relisted"]),
            )
            .group_by(Listing.property_id)
        ).all()
        out.update({int(pid): int(n) for pid, n in rows if pid is not None})
    return out


def _dedupe_listings_by_property(listings: list) -> list:
    """One card per property; prefer active/relisted over vanished."""
    best_by_pid: dict[int, object] = {}

    def rank(lst) -> tuple:
        status_rank = {"active": 0, "relisted": 1, "vanished": 2}.get(
            lst.status or "", 3
        )
        seen = lst.last_seen_at or lst.first_seen_at
        ts = seen.timestamp() if seen is not None else 0.0
        return (status_rank, -ts, -(lst.id or 0))

    for lst in listings:
        pid = int(lst.property_id) if lst.property_id is not None else -int(lst.id)
        cur = best_by_pid.get(pid)
        if cur is None or rank(lst) < rank(cur):
            best_by_pid[pid] = lst

    seen_pids: set[int] = set()
    out = []
    for lst in listings:
        pid = int(lst.property_id) if lst.property_id is not None else -int(lst.id)
        if pid in seen_pids:
            continue
        out.append(best_by_pid[pid])
        seen_pids.add(pid)
    return out


def _one_per_property_id_subquery(filters):
    return (
        select(func.max(Listing.id).label("listing_id"))
        .where(*filters)
        .group_by(func.coalesce(Listing.property_id, -Listing.id))
    )


def _portal_spreads(db: Session, property_ids: list[int]) -> dict[int, dict]:
    """For multi-portal properties: count, sources, USD price min/max and spread %."""
    if not property_ids:
        return {}
    uniq = list({int(p) for p in property_ids if p is not None})
    peers: list[tuple] = []
    for chunk in _chunks(uniq):
        peers.extend(
            db.execute(
                select(
                    Listing.property_id,
                    Listing.source,
                    Listing.price,
                    Listing.currency,
                ).where(
                    Listing.property_id.in_(chunk),
                    Listing.status.in_(["active", "relisted"]),
                    Listing.price.is_not(None),
                )
            ).all()
        )
    by_pid: dict[int, list] = {}
    for pid, source, price, currency in peers:
        if pid is None:
            continue
        by_pid.setdefault(int(pid), []).append((source, price, currency))

    out: dict[int, dict] = {}
    for pid, items in by_pid.items():
        if len(items) < 2:
            continue
        usd_vals: list[float] = []
        sources: list[str] = []
        for source, price, currency in items:
            usd = to_usd(float(price), currency) if price is not None else None
            if usd is not None and math.isfinite(usd) and usd > 0:
                usd_vals.append(usd)
            if source and source not in sources:
                sources.append(source)
        if len(usd_vals) < 2:
            out[pid] = {
                "count": len(items),
                "sources": sources,
                "spread_pct": None,
            }
            continue
        lo, hi = min(usd_vals), max(usd_vals)
        spread = round((hi - lo) / lo * 100.0, 1) if lo > 0 else None
        out[pid] = {
            "count": len(items),
            "sources": sources,
            "price_min_usd": round(lo, 0),
            "price_max_usd": round(hi, 0),
            "spread_pct": spread,
        }
    return out


def _recent_price_drop_map(
    db: Session,
    listing_ids: list[int],
    *,
    since: datetime,
) -> dict[int, dict]:
    if not listing_ids:
        return {}
    uniq = list({int(i) for i in listing_ids if i is not None})
    events: list[PropertyEvent] = []
    for chunk in _chunks(uniq):
        events.extend(
            db.scalars(
                select(PropertyEvent)
                .where(
                    PropertyEvent.event_type == EventType.PRICE_CHANGED.value,
                    PropertyEvent.listing_id.in_(chunk),
                    PropertyEvent.occurred_at >= since,
                )
                .order_by(PropertyEvent.occurred_at.desc())
            ).all()
        )
    out: dict[int, dict] = {}
    for ev in events:
        if ev.listing_id is None or int(ev.listing_id) in out:
            continue
        payload = ev.payload or {}
        try:
            old_p = float(payload["old_price"])
            new_p = float(payload["new_price"])
        except (KeyError, TypeError, ValueError):
            continue
        if new_p >= old_p:
            continue
        delta_pct = round((old_p - new_p) / old_p * 100.0, 1) if old_p > 0 else None
        out[int(ev.listing_id)] = {
            "old_price": old_p,
            "new_price": new_p,
            "delta_pct": delta_pct,
            "currency": payload.get("currency"),
            "occurred_at": ev.occurred_at,
        }

    # Price drop may be recorded on a vanished sibling after portal republish.
    missing_ids = [i for i in uniq if i not in out]
    if missing_ids:
        owned = db.execute(
            select(Listing.id, Listing.property_id).where(
                Listing.id.in_(missing_ids),
                Listing.property_id.is_not(None),
            )
        ).all()
        pids = list({int(pid) for _lid, pid in owned if pid is not None})
        listing_pid: dict[int, int] = {}
        for chunk in _chunks(pids):
            for lid, pid in db.execute(
                select(Listing.id, Listing.property_id).where(Listing.property_id.in_(chunk))
            ):
                if lid is None or pid is None:
                    continue
                listing_pid[int(lid)] = int(pid)
        prop_events: list[tuple[PropertyEvent, int]] = []
        sib_ids = list(listing_pid)
        for chunk in _chunks(sib_ids):
            found = db.scalars(
                select(PropertyEvent)
                .where(
                    PropertyEvent.listing_id.in_(chunk),
                    PropertyEvent.event_type == EventType.PRICE_CHANGED.value,
                    PropertyEvent.occurred_at >= since,
                )
                .order_by(PropertyEvent.occurred_at.desc())
            ).all()
            for ev in found:
                if ev.listing_id is None:
                    continue
                pid = listing_pid.get(int(ev.listing_id))
                if pid is None:
                    continue
                prop_events.append((ev, pid))
        prop_events.sort(
            key=lambda item: item[0].occurred_at or datetime.min.replace(tzinfo=timezone.utc),
            reverse=True,
        )
        best_by_pid: dict[int, dict] = {}
        for ev, pid in prop_events:
            if pid in best_by_pid:
                continue
            payload = ev.payload or {}
            try:
                old_p = float(payload["old_price"])
                new_p = float(payload["new_price"])
            except (KeyError, TypeError, ValueError):
                continue
            if new_p >= old_p:
                continue
            delta_pct = round((old_p - new_p) / old_p * 100.0, 1) if old_p > 0 else None
            best_by_pid[pid] = {
                "old_price": old_p,
                "new_price": new_p,
                "delta_pct": delta_pct,
                "currency": payload.get("currency"),
                "occurred_at": ev.occurred_at,
            }
        for lid, pid in owned:
            if lid is None or pid is None:
                continue
            drop = best_by_pid.get(int(pid))
            if drop is not None:
                out[int(lid)] = drop
    return out


def _annotate_listings(
    db: Session,
    listings: list[Listing],
    market: dict,
) -> dict[int, dict]:
    sale_med = {d.district: d.median_psm for d in market["sale"].districts}
    rent_net_med = {
        d.district: d.median_psm for d in market["rent_without_opex"].districts
    }
    rent_gross_med = {
        d.district: d.median_psm for d in market["rent_with_opex"].districts
    }
    rent_all_med = {d.district: d.median_psm for d in market["rent"].districts}
    phones = _phone_intel(db)
    pids = [x.property_id for x in listings if x.property_id is not None]
    portals = _portal_counts(db, pids)
    spreads = _portal_spreads(db, pids)
    price_drops = _recent_price_drop_map(
        db,
        [x.id for x in listings if x.id is not None],
        since=datetime.now(timezone.utc) - timedelta(hours=24),
    )
    out: dict[int, dict] = {}
    for x in listings:
        opex = resolve_listing_opex(x) if x.deal_type == "rent" else None
        if x.deal_type == "sale":
            med_map = sale_med
            city_med = market["sale"].city_median_psm
        elif opex == OPEX_WITHOUT and market["rent_without_opex"].city_count:
            med_map = rent_net_med
            city_med = market["rent_without_opex"].city_median_psm
        elif opex == OPEX_WITH and market["rent_with_opex"].city_count:
            med_map = rent_gross_med
            city_med = market["rent_with_opex"].city_median_psm
        else:
            med_map = rent_all_med
            city_med = market["rent"].city_median_psm
        hint = below_market_hint(
            price=x.price,
            currency=x.currency,
            area=x.area_sqm,
            deal_type=x.deal_type,
            district=x.district,
            address=x.address_raw,
            title=x.title,
            city=x.city,
            median_by_district=med_map,
            city_median=city_med,
            price_per_sqm=x.price_per_sqm,
        )
        if is_excluded_from_stats(x):
            hint = MarketHint(False, None, hint.ref_median_psm, hint.district)
        digits = phone_digits(x.phone)
        intel = phones.get(digits) if digits else None
        listing_n = int(intel["listings"]) if intel else 1
        prop_n = len(intel["properties"]) if intel else 1
        sources_on_prop = 1
        if intel and x.property_id is not None:
            sources_on_prop = len(intel["prop_sources"].get(int(x.property_id), ())) or 1
        extra = x.raw_extra or {}
        portal_seller = extra.get("seller_type") or extra.get("seller") or extra.get(
            "advertiser_type"
        )
        seller = classify_seller(
            agency=x.agency,
            phone=x.phone,
            title=x.title,
            description=x.description,
            phone_listing_count=listing_n,
            phone_property_count=prop_n,
            phone_sources_on_property=sources_on_prop,
            portal_seller_type=str(portal_seller) if portal_seller else None,
        )
        spread = spreads.get(x.property_id) if x.property_id else None
        drop = price_drops.get(x.id)
        out[x.id] = {
            "below_market": hint.below_market,
            "discount_pct": hint.discount_pct,
            "seller": seller,
            "phone_display": _fmt_phone(x.phone),
            "phone_tel": _tel_href(x.phone),
            "phone_property_count": prop_n,
            "portals": portals.get(x.property_id, 1) if x.property_id else 1,
            "portal_spread_pct": spread.get("spread_pct") if spread else None,
            "portal_sources": spread.get("sources") if spread else None,
            "cap_rate_pct": extra.get("cap_rate_pct"),
            "noi": extra.get("noi"),
            "opex": opex,
            "price_suspicious": bool(extra.get("price_suspicious")),
            "excluded_from_stats": is_excluded_from_stats(x),
            "dom_days": _days_on_market(x.first_seen_at),
            "price_drop_old": drop.get("old_price") if drop else None,
            "price_drop_new": drop.get("new_price") if drop else None,
            "price_drop_delta_pct": drop.get("delta_pct") if drop else None,
            "price_drop_currency": (drop.get("currency") if drop else None) or x.currency,
        }
    return out


def _mode_district_rows(
    market: dict,
    inventory: dict,
    stress_map: dict,
    *,
    mode: str,
    opex: str | None = None,
) -> list[dict]:
    """Rows for one deal mode: inventory + $/m² sample + seller pressure."""
    if mode == "sale":
        slice_ = market["sale"]
    else:
        slice_ = pick_rent_market_slice(market, opex)
    by_price = {d.district: d for d in slice_.districts}
    inv_by = {d["district"]: d for d in inventory["districts"]}
    rows = []
    names = set(by_price) | set(inv_by) | set(stress_map)
    for name in KYIV_DISTRICTS:
        if name not in names:
            continue
        price = by_price.get(name)
        inv = inv_by.get(name, {})
        st = stress_map.get(name)
        active_count = inv.get(mode, 0)
        rows.append(
            {
                "district": name,
                "active": active_count,
                "avg_psm": price.avg_psm if price else None,
                "median_psm": price.median_psm if price else None,
                "sample_n": price.count if price else 0,
                "stress": st.score if st else None,
                "stress_detail": st.detail if st else "",
            }
        )
    rows.sort(key=lambda x: (-x["active"], x["median_psm"] is None, -(x["median_psm"] or 0)))
    return rows


def _district_rows(market: dict, *, with_median: bool = False) -> list[dict]:
    sale_by = {d.district: d for d in market["sale"].districts}
    # Compare table uses net rent when available enough, else mixed
    rent_slice = pick_rent_market_slice(market)
    rent_by = {d.district: d for d in rent_slice.districts}
    rows = []
    for name in KYIV_DISTRICTS:
        s = sale_by.get(name)
        r = rent_by.get(name)
        if not s and not r:
            continue
        row = {
            "district": name,
            "sale_avg": s.avg_psm if s else None,
            "sale_n": s.count if s else 0,
            "rent_avg": r.avg_psm if r else None,
            "rent_n": r.count if r else 0,
        }
        if with_median:
            row["sale_median"] = s.median_psm if s else None
            row["rent_median"] = r.median_psm if r else None
        rows.append(row)
    rows.sort(key=lambda x: (x["sale_avg"] is None, -(x["sale_avg"] or 0), -(x["rent_avg"] or 0)))
    return rows


@router.get("/", response_class=HTMLResponse)
def dashboard(
    request: Request,
    db: Session = Depends(get_db),
    source: str | None = None,
    deal_type: str = Query("sale", pattern="^(sale|rent)$"),
    segment: str | None = None,
    q: str | None = None,
    period: str | None = None,
    district: str | None = None,
    activity: str | None = Query(None),
    stats_excluded: int = Query(0, ge=0, le=1),
    seller: str | None = Query(None),
    opex: str | None = Query(None),
    below_market: int = Query(0, ge=0, le=1),
    sort: str = Query("newest"),
    # str: HTML forms send empty strings (price_min=), not omit the key.
    price_min: str | None = Query(None),
    price_max: str | None = Query(None),
    area_min: str | None = Query(None),
    area_max: str | None = Query(None),
    page: int = Query(1, ge=1),
    per_page: int = Query(50, ge=10, le=100),
):
    if sort not in _SORT_VALUES:
        sort = "newest"
    source = _empty_as_none(source)
    segment = _empty_as_none(segment)
    q = _empty_as_none(q)
    period = _empty_as_none(period)
    activity = _parse_optional_choice(
        activity, {"new", "vanished", "price_drop", "sold"}
    )
    seller = _parse_optional_choice(seller, {"owner", "agency", "unknown"})
    opex = _parse_optional_choice(opex, {"with", "without", "unknown"})
    if district:
        district = normalize_district(district) or (
            district if district in KYIV_DISTRICTS else None
        )
        if district not in KYIV_DISTRICTS:
            district = None
    price_min = _parse_optional_float(price_min)
    price_max = _parse_optional_float(price_max)
    area_min = _parse_optional_float(area_min)
    area_max = _parse_optional_float(area_max)
    if price_min is not None and price_max is not None and price_min > price_max:
        price_min, price_max = price_max, price_min
    if area_min is not None and area_max is not None and area_min > area_max:
        area_min, area_max = area_max, area_min

    activity_filter = activity
    activity_stats = activity_summary(db, hours=24, deal_type=deal_type)
    watches = db.scalars(select(WatchFilter).order_by(WatchFilter.created_at.desc()).limit(20)).all()
    inventory = count_active_inventory(db)
    last_update_q = select(func.max(Listing.last_seen_at)).where(Listing.deal_type == deal_type)
    if source:
        last_update_q = last_update_q.where(Listing.source == source)
    last_updated_at = db.scalar(last_update_q)
    source_updated_rows = db.execute(
        select(Listing.source, func.max(Listing.last_seen_at))
        .where(Listing.deal_type == deal_type)
        .group_by(Listing.source)
        .order_by(func.max(Listing.last_seen_at).desc())
    ).all()
    source_updated = [
        {"source": s, "at": at} for s, at in source_updated_rows if s and at
    ]
    stats_excluded_n = (
        db.scalar(
            select(func.count())
            .select_from(Listing)
            .where(
                Listing.status.in_(["active", "relisted"]),
                Listing.deal_type == deal_type,
                Listing.exclude_from_stats.is_(True),
            )
        )
        or 0
    )
    stats_excluded_filter = bool(stats_excluded)

    activity_since = datetime.now(timezone.utc) - timedelta(hours=24)
    activity_ids: list[int] | None = None
    if activity_filter == "new":
        activity_ids = listing_ids_for_new_objects(
            db, since=activity_since, deal_type=deal_type, confident=True
        )
    elif activity_filter == "vanished":
        activity_ids = listing_ids_for_vanished(
            db, since=activity_since, deal_type=deal_type
        )
    elif activity_filter == "price_drop":
        activity_ids = listing_ids_for_price_drops(
            db, since=activity_since, deal_type=deal_type
        )

    if activity_filter == "new":
        filters = [
            Listing.deal_type == deal_type,
            Listing.status.in_(["active", "relisted"]),
            Listing.price.is_not(None),
        ]
        if activity_ids is not None:
            if activity_ids:
                filters.append(_in_chunks(Listing.id, activity_ids))
            else:
                filters.append(Listing.id == -1)
    elif activity_filter == "vanished":
        filters = [
            Listing.deal_type == deal_type,
            Listing.status == "vanished",
        ]
        if activity_ids is not None:
            if activity_ids:
                filters.append(_in_chunks(Listing.id, activity_ids))
            else:
                filters.append(Listing.id == -1)  # empty result
    elif activity_filter == "price_drop":
        filters = [
            Listing.deal_type == deal_type,
            Listing.status.in_(["active", "relisted", "vanished"]),
        ]
        if activity_ids is not None:
            if activity_ids:
                filters.append(_in_chunks(Listing.id, activity_ids))
            else:
                filters.append(Listing.id == -1)
    elif activity_filter == "sold":
        marked = (
            ["sold_marked"]
            if deal_type == "sale"
            else ["rented_marked"]
        )
        filters = [
            Listing.deal_type == deal_type,
            Listing.status.in_(marked),
            Listing.updated_at >= activity_since,
        ]
    else:
        filters = [
            Listing.status.in_(["active", "relisted"]),
            Listing.price.is_not(None),
            Listing.deal_type == deal_type,
        ]
    if stats_excluded_filter:
        filters.append(Listing.exclude_from_stats.is_(True))
    if source:
        filters.append(Listing.source == source)
    if segment:
        filters.append(Listing.property_type == segment)
    if district and district in KYIV_DISTRICTS:
        ru = district_label_ru(district)
        filters.append(
            or_(
                Listing.district == district,
                Listing.district.ilike(f"%{district}%"),
                Listing.district.ilike(f"%{ru}%") if ru else Listing.district == district,
            )
        )
    since = _period_since(period)
    if since is not None and activity_filter is None:
        filters.append(Listing.first_seen_at >= since)
    if q:
        search_clause = listing_text_search_filter(q)
        if search_clause is not None:
            filters.append(search_clause)
    # Area can be narrowed in SQL; price ranges use USD in Python (mixed currencies).
    if area_min is not None:
        filters.append(Listing.area_sqm >= area_min)
    if area_max is not None:
        filters.append(Listing.area_sqm <= area_max)

    market = compute_all_market_stats(db)
    opex_mode = opex if deal_type == "rent" else None
    stress_map = {s.district: s for s in compute_seller_stress(db, deal_type=deal_type)}
    mode_rows = _mode_district_rows(
        market, inventory, stress_map, mode=deal_type, opex=opex_mode
    )
    if deal_type == "rent":
        market_slice = pick_rent_market_slice(market, opex_mode)
        rent_slice_label = {
            None: (
                "без OPEX"
                if (market["rent_without_opex"].city_count or 0) >= 15
                else "все объявления (OPEX смешан)"
            ),
            "without": "без OPEX",
            "with": "с OPEX",
            "unknown": "OPEX не указан",
        }.get(opex_mode, "аренда")
    else:
        market_slice = market["sale"]
        rent_slice_label = ""

    needs_memory = bool(
        below_market
        or opex_mode
        or seller
        or activity_filter == "new"
        or price_min is not None
        or price_max is not None
        or activity_ids is not None
        or sort in ("price_asc", "price_desc", "psm_asc", "psm_desc", "dom_asc", "dom_desc")
        or bool((q or "").strip())  # street+house relevance ranking
    )
    order = _sql_order(sort, period=period)

    if needs_memory:
        candidates = list(
            db.scalars(
                select(Listing).where(*filters).order_by(order).limit(2500)
            ).all()
        )
        candidates = _dedupe_listings_by_property(candidates)
        if activity_filter == "new":
            # One representative listing per newly observed property.
            unique_candidates = []
            seen_properties: set[int] = set()
            for candidate in candidates:
                property_id = candidate.property_id or -candidate.id
                if property_id in seen_properties:
                    continue
                seen_properties.add(property_id)
                unique_candidates.append(candidate)
            candidates = unique_candidates
        candidates = _apply_range_filters(
            candidates,
            price_min=price_min,
            price_max=price_max,
            area_min=None,  # already in SQL
            area_max=None,
            deal_type=deal_type,
        )
        signals_tmp = _annotate_listings(db, candidates, market)
        if opex_mode:
            candidates = [
                x for x in candidates if signals_tmp.get(x.id, {}).get("opex") == opex_mode
            ]
        if seller:
            candidates = [
                x for x in candidates if signals_tmp.get(x.id, {}).get("seller") == seller
            ]
        if below_market:
            candidates = [
                x for x in candidates if signals_tmp.get(x.id, {}).get("below_market")
            ]
        if activity_ids is not None and sort == "newest":
            rank = {lid: i for i, lid in enumerate(activity_ids)}
            candidates.sort(key=lambda x: rank.get(x.id, 10**9))
            if (q or "").strip():
                candidates = sorted(
                    candidates,
                    key=lambda x: search_relevance_tier(x, q),
                    reverse=True,
                )
        else:
            candidates = _sort_listings_in_memory(candidates, sort, q=q)
        total = len(candidates)
        selection_stats = selection_price_stats(candidates)
        pages = max(1, (total + per_page - 1) // per_page)
        page = min(page, pages)
        offset = (page - 1) * per_page
        listings = candidates[offset : offset + per_page]
        signals = {i.id: signals_tmp[i.id] for i in listings if i.id in signals_tmp}
        # annotate page if somehow missing
        missing = [x for x in listings if x.id not in signals]
        if missing:
            signals.update(_annotate_listings(db, missing, market))
    else:
        from app.domain.ttl_cache import cache_get

        bind = str(db.get_bind().url)
        rep_key = f"catalog-reps:{bind}:" + "|".join(
            [
                deal_type,
                source or "",
                segment or "",
                district if district in KYIV_DISTRICTS else "",
                period or "",
                activity_filter or "",
                "1" if stats_excluded_filter else "0",
                "" if area_min is None else str(area_min),
                "" if area_max is None else str(area_max),
            ]
        )

        def _load_reps():
            rep_subq = _one_per_property_id_subquery(filters).subquery()
            return db.execute(
                select(
                    Listing.id,
                    Listing.price,
                    Listing.currency,
                    Listing.area_sqm,
                    Listing.deal_type,
                    Listing.price_per_sqm,
                )
                .join(rep_subq, Listing.id == rep_subq.c.listing_id)
                .order_by(Listing.id.desc())
            ).all()

        price_rows = cache_get(rep_key, 90.0, _load_reps)
        total = len(price_rows)
        selection_stats = selection_price_stats(price_rows)
        pages = max(1, (total + per_page - 1) // per_page)
        page = min(page, pages)
        offset = (page - 1) * per_page
        rep_ids = [row.id for row in price_rows[offset : offset + per_page]]
        if rep_ids:
            listings = list(
                db.scalars(select(Listing).where(Listing.id.in_(rep_ids))).all()
            )
            order_map = {lid: i for i, lid in enumerate(rep_ids)}
            listings.sort(key=lambda x: order_map.get(x.id, 10**9))
        else:
            listings = []
        signals = _annotate_listings(db, listings, market)

    deal_preview = _deal_cards(
        db,
        recent_deal_hypotheses(
            db, deal_type=deal_type, bucket="likely_deal", hours=168, limit=5
        ),
    )

    from app.domain.ttl_cache import cache_get

    bind = str(db.get_bind().url)
    segments = cache_get(
        f"catalog-segments:{bind}:{deal_type}",
        90.0,
        lambda: [
            r[0]
            for r in db.execute(
                select(Listing.property_type, func.count())
                .where(
                    Listing.property_type.is_not(None),
                    Listing.deal_type == deal_type,
                    Listing.status.in_(["active", "relisted"]),
                )
                .group_by(Listing.property_type)
                .order_by(func.count().desc())
            ).all()
            if r[0]
        ],
    )
    sources = cache_get(
        f"catalog-sources:{bind}:{deal_type}",
        90.0,
        lambda: [
            r[0]
            for r in db.execute(
                select(Listing.source, func.count())
                .where(
                    Listing.deal_type == deal_type,
                    Listing.status.in_(["active", "relisted"]),
                )
                .group_by(Listing.source)
                .order_by(func.count().desc())
            ).all()
        ],
    )

    list_params = {
        "q": q or None,
        "source": source or None,
        "deal_type": deal_type,
        "segment": segment or None,
        "period": period or None,
        "district": district if district in KYIV_DISTRICTS else None,
        "activity": activity_filter or None,
        "stats_excluded": 1 if stats_excluded_filter else None,
        "seller": seller or None,
        "opex": opex_mode or None,
        "below_market": below_market or None,
        "sort": sort if sort != "newest" else None,
        "price_min": price_min,
        "price_max": price_max,
        "area_min": area_min,
        "area_max": area_max,
    }
    list_qs = urlencode({k: v for k, v in list_params.items() if v not in (None, "", 0)})

    return templates.TemplateResponse(
        request,
        "dashboard.html",
        {
            "activity_stats": activity_stats,
            "activity_filter": activity_filter or "",
            "last_updated_at": last_updated_at,
            "source_updated": source_updated,
            "seller": seller or "",
            "watches": watches,
            "signals": signals,
            "listings": listings,
            "total": total,
            "selection_stats": selection_stats,
            "page": page,
            "pages": pages,
            "per_page": per_page,
            "source": source or "",
            "deal_type": deal_type,
            "segment": segment or "",
            "q": q or "",
            "period": period or "",
            "district": district if district in KYIV_DISTRICTS else "",
            "opex": opex_mode or "",
            "below_market": below_market,
            "sort": sort,
            "price_min": "" if price_min is None else price_min,
            "price_max": "" if price_max is None else price_max,
            "area_min": "" if area_min is None else area_min,
            "area_max": "" if area_max is None else area_max,
            "list_qs": list_qs,
            "segments": segments,
            "sources": sources,
            "districts": KYIV_DISTRICTS,
            "market": market,
            "market_slice": market_slice,
            "rent_slice_label": rent_slice_label,
            "inventory": inventory,
            "stats_excluded_n": stats_excluded_n,
            "stats_excluded_filter": stats_excluded_filter,
            "deal_preview": deal_preview,
            "mode_rows": mode_rows,
        },
    )


@router.post("/listings/{listing_id}/stats-exclude")
def toggle_stats_exclude(
    listing_id: int,
    request: Request,
    exclude: int = Form(0),
    db: Session = Depends(get_db),
):
    listing = db.get(Listing, listing_id)
    if listing is None:
        return RedirectResponse("/", status_code=303)
    set_stats_exclusion(listing, excluded=bool(exclude), user_action=True)
    db.commit()
    cache_clear()
    target = request.headers.get("referer") or "/"
    return RedirectResponse(target, status_code=303)


@router.post("/watches")
def create_watch(
    name: str = Form(...),
    q: str = Form(""),
    source: str = Form(""),
    deal_type: str = Form(""),
    segment: str = Form(""),
    period: str = Form(""),
    below_market: int = Form(0),
    price_min: str = Form(""),
    price_max: str = Form(""),
    db: Session = Depends(get_db),
):
    name = (name or "").strip()[:120] or "Подборка"

    def _f(raw: str) -> float | None:
        raw = (raw or "").strip().replace(" ", "").replace(",", ".")
        if not raw:
            return None
        try:
            v = float(raw)
            return v if math.isfinite(v) and v >= 0 else None
        except ValueError:
            return None

    watch = WatchFilter(
        name=name,
        q=(q or "").strip() or None,
        source=(source or "").strip() or None,
        deal_type=(deal_type or "").strip() or None,
        segment=(segment or "").strip() or None,
        period=(period or "").strip() or None,
        below_market=bool(below_market),
        price_min=_f(price_min),
        price_max=_f(price_max),
    )
    db.add(watch)
    db.commit()
    params = {
        "q": watch.q or "",
        "source": watch.source or "",
        "deal_type": watch.deal_type or "",
        "segment": watch.segment or "",
        "period": watch.period or "",
        "below_market": "1" if watch.below_market else "0",
    }
    if watch.price_min is not None:
        params["price_min"] = str(watch.price_min)
    if watch.price_max is not None:
        params["price_max"] = str(watch.price_max)
    return RedirectResponse("/?" + urlencode(params), status_code=303)


@router.post("/watches/{watch_id}/delete")
def delete_watch(watch_id: int, db: Session = Depends(get_db)):
    watch = db.get(WatchFilter, watch_id)
    if watch:
        db.delete(watch)
        db.commit()
    return RedirectResponse("/", status_code=303)


@router.get("/market", response_class=HTMLResponse)
def market_page(
    request: Request,
    db: Session = Depends(get_db),
    mode: str = Query("sale", pattern="^(sale|rent)$"),
    opex: str | None = Query(None, pattern="^(with|without|unknown)$"),
):
    market = compute_all_market_stats(db)
    inventory = count_active_inventory(db)
    stats_excluded_n = (
        db.scalar(
            select(func.count())
            .select_from(Listing)
            .where(
                Listing.status.in_(["active", "relisted"]),
                Listing.deal_type == mode,
                Listing.exclude_from_stats.is_(True),
            )
        )
        or 0
    )
    stress_map = {s.district: s for s in compute_seller_stress(db, deal_type=mode)}
    opex_mode = opex if mode == "rent" else None
    mode_rows = _mode_district_rows(
        market, inventory, stress_map, mode=mode, opex=opex_mode
    )
    if mode == "rent":
        market_slice = pick_rent_market_slice(market, opex_mode)
        rent_slice_label = {
            None: (
                "без OPEX"
                if (market["rent_without_opex"].city_count or 0) >= 15
                else "все (OPEX смешан)"
            ),
            "without": "без OPEX",
            "with": "с OPEX",
            "unknown": "OPEX не указан",
        }.get(opex_mode, "")
    else:
        market_slice = market["sale"]
        rent_slice_label = ""
    compare_rows = _district_rows(market, with_median=True)
    compare_by = {r["district"]: r for r in compare_rows}
    yields = rough_yield_by_district(market)
    yield_by = {r["district"]: r for r in yields["rows"]}
    activity_stats = activity_summary(db, hours=24, deal_type=mode)
    deal_counts = deal_bucket_counts(db, deal_type=mode, hours=168)
    deal_preview = _deal_cards(
        db,
        recent_deal_hypotheses(
            db, deal_type=mode, bucket="likely_deal", hours=168, limit=4
        ),
    )
    return templates.TemplateResponse(
        request,
        "market.html",
        {
            "mode": mode,
            "opex": opex_mode or "",
            "market": market,
            "market_slice": market_slice,
            "rent_slice_label": rent_slice_label,
            "inventory": inventory,
            "mode_rows": mode_rows,
            "compare_by": compare_by,
            "yields": yields,
            "yield_by": yield_by,
            "stats_excluded_n": stats_excluded_n,
            "activity_stats": activity_stats,
            "deal_counts": deal_counts,
            "deal_preview": deal_preview,
        },
    )


@router.get("/stats", response_class=HTMLResponse)
def stats_page(
    request: Request,
    db: Session = Depends(get_db),
    mode: str = Query("sale", pattern="^(sale|rent)$"),
):
    import json

    ensure_today_snapshot(db)
    series = series_for_charts(db, limit=90)
    market = compute_all_market_stats(db)
    inventory = count_active_inventory(db)
    from app.domain.coverage import coverage_report, recent_crawls

    coverage = coverage_report(db)
    crawls = recent_crawls(db, limit=12)
    market_slice = market["sale"] if mode == "sale" else pick_rent_market_slice(market)
    stress_map = {s.district: s for s in compute_seller_stress(db, deal_type=mode)}
    mode_rows = _mode_district_rows(
        market, inventory, stress_map, mode=mode, opex=None
    )
    district_labels = [district_label_ru(r["district"]) for r in mode_rows]
    district_medians = [r["median_psm"] for r in mode_rows]
    chart_payload = {
        "labels": series["labels"],
        "sale_median": series["sale_median"],
        "sale_avg": series["sale_avg"],
        "rent_median": series["rent_median"],
        "rent_avg": series["rent_avg"],
        "sale_active": series["sale_active"],
        "rent_active": series["rent_active"],
        "district_labels": district_labels,
        "district_medians": district_medians,
        "mode": mode,
    }
    latest = series["latest"]
    return templates.TemplateResponse(
        request,
        "stats.html",
        {
            "mode": mode,
            "market_slice": market_slice,
            "inventory": inventory,
            "series_n": series["n"],
            "latest": latest,
            "mode_rows": mode_rows,
            "chart_json": json.dumps(chart_payload, ensure_ascii=False),
            "coverage": coverage,
            "recent_crawls": crawls,
        },
    )


def _hyp_features(hyp: DealHypothesis) -> list[dict]:
    raw = hyp.features or {}
    if isinstance(raw, dict) and isinstance(raw.get("features"), list):
        return raw["features"]
    if isinstance(raw, list):
        return raw
    return []


_EXPLICIT_MARKS = ("sold", "продано", "здано", "арендовано", "орендовано", "rented")


def _source_label(rows: list[tuple]) -> tuple[list[str], str, bool]:
    sources = sorted({source for source, _raw in rows if source})
    explicit = any(
        mark in (raw or "").lower()
        for _source, raw in rows
        for mark in _EXPLICIT_MARKS
    )
    n_src = len(sources) or 1
    if explicit:
        label = "явный sold/rented"
    elif n_src >= 2:
        label = f"{n_src} источника"
    else:
        label = "1 источник"
    return sources, label, explicit


def _deal_cards(db: Session, hyps: list[DealHypothesis]) -> list[dict]:
    """Same cards as before, without loading every sibling's description."""
    if not hyps:
        return []
    prop_ids = list({int(h.property_id) for h in hyps if h.property_id})
    listing_ids = list({int(h.listing_id) for h in hyps if h.listing_id})
    props: dict[int, Property] = {}
    listings: dict[int, Listing] = {}
    siblings: dict[int, list[tuple]] = {}
    for chunk in _chunks(prop_ids):
        for prop in db.scalars(select(Property).where(Property.id.in_(chunk))):
            props[int(prop.id)] = prop
        for pid, source, raw in db.execute(
            select(Listing.property_id, Listing.source, Listing.source_status_raw).where(
                Listing.property_id.in_(chunk)
            )
        ):
            if pid is None:
                continue
            siblings.setdefault(int(pid), []).append((source, raw))
    for chunk in _chunks(listing_ids):
        for listing in db.scalars(select(Listing).where(Listing.id.in_(chunk))):
            listings[int(listing.id)] = listing
    cards: list[dict] = []
    for hyp in hyps:
        prop = props.get(int(hyp.property_id)) if hyp.property_id else None
        listing = listings.get(int(hyp.listing_id)) if hyp.listing_id else None
        if listing is None and prop is not None:
            listing = db.scalars(
                select(Listing)
                .where(Listing.property_id == prop.id)
                .order_by(Listing.last_seen_at.desc())
            ).first()
        sources, label, explicit = _source_label(
            siblings.get(int(prop.id), []) if prop is not None else []
        )
        cards.append(
            {
                "hyp": hyp,
                "property": prop,
                "listing": listing,
                "features": _hyp_features(hyp),
                "sources": sources,
                "source_label": label,
                "explicit_sold": explicit,
            }
        )
    return cards


def _deal_card(db: Session, hyp: DealHypothesis) -> dict:
    return _deal_cards(db, [hyp])[0]


@router.get("/deals", response_class=HTMLResponse)
def deals_page(
    request: Request,
    db: Session = Depends(get_db),
    bucket: str | None = Query("likely_deal"),
    deal_type: str = Query("sale", pattern="^(sale|rent)$"),
    hours: int = Query(168, ge=0, le=8760),
):
    since = None
    if hours > 0:
        since = datetime.now(timezone.utc) - timedelta(hours=hours)

    q = (
        select(DealHypothesis)
        .join(Listing, DealHypothesis.listing_id == Listing.id)
        .where(Listing.deal_type == deal_type)
        .order_by(DealHypothesis.score.desc(), DealHypothesis.created_at.desc())
    )
    if bucket:
        q = q.where(DealHypothesis.bucket == bucket)
    if since is not None:
        q = q.where(DealHypothesis.created_at >= since)
    hyps = db.scalars(q.limit(100)).all()
    cards = _deal_cards(db, list(hyps))

    counts = deal_bucket_counts(db, deal_type=deal_type, hours=hours if hours > 0 else None)
    period_label = {0: "всё время", 24: "за сутки", 168: "за неделю"}.get(
        hours, f"за {hours} ч"
    )
    from app.domain.coverage import coverage_report

    coverage = coverage_report(db)
    return templates.TemplateResponse(
        request,
        "deals.html",
        {
            "cards": cards,
            "bucket": bucket or "",
            "counts": counts,
            "deal_type": deal_type,
            "hours": hours,
            "period_label": period_label,
            "coverage": coverage,
        },
    )


@router.get("/deals/{hyp_id}", response_class=HTMLResponse)
def deal_detail(hyp_id: int, request: Request, db: Session = Depends(get_db)):
    hyp = db.get(DealHypothesis, hyp_id)
    if not hyp:
        return HTMLResponse("Not found", status_code=404)
    card = _deal_card(db, hyp)
    events = []
    if hyp.property_id:
        events = db.scalars(
            select(PropertyEvent)
            .where(PropertyEvent.property_id == hyp.property_id)
            .order_by(PropertyEvent.occurred_at.desc())
            .limit(50)
        ).all()
    listings = []
    if hyp.property_id:
        listings = db.scalars(
            select(Listing).where(Listing.property_id == hyp.property_id)
        ).all()
    return templates.TemplateResponse(
        request,
        "deal.html",
        {**card, "events": events, "listings": listings},
    )


@router.get("/properties/{property_id}", response_class=HTMLResponse)
def property_page(property_id: int, request: Request, db: Session = Depends(get_db)):
    prop = db.get(Property, property_id)
    if not prop:
        return HTMLResponse("Not found", status_code=404)
    listings = db.scalars(select(Listing).where(Listing.property_id == property_id)).all()
    events = db.scalars(
        select(PropertyEvent)
        .where(PropertyEvent.property_id == property_id)
        .order_by(PropertyEvent.occurred_at.desc())
    ).all()
    hyps = db.scalars(
        select(DealHypothesis)
        .where(DealHypothesis.property_id == property_id)
        .order_by(DealHypothesis.created_at.desc())
    ).all()
    market = compute_all_market_stats(db)
    signals = _annotate_listings(db, list(listings), market)
    spreads = _portal_spreads(db, [property_id])
    portal_compare = spreads.get(property_id) or {
        "count": len(listings),
        "sources": list({x.source for x in listings if x.source}),
        "spread_pct": None,
    }
    from app.domain.property_match import describe_match_reasons

    match_reasons = describe_match_reasons(list(listings))
    price_history = [
        e
        for e in events
        if e.event_type == "price_changed" and e.payload
    ][:20]
    return templates.TemplateResponse(
        request,
        "property.html",
        {
            "property": prop,
            "listings": listings,
            "events": events,
            "hyps": hyps,
            "signals": signals,
            "portal_compare": portal_compare,
            "match_reasons": match_reasons,
            "price_history": price_history,
        },
    )
