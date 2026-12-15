"""Haalt woningen op bij Funda (via pyfunda) en werkt de database bij."""

from __future__ import annotations

import logging
import threading
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable, Protocol

from . import db, notify
from .config import settings

log = logging.getLogger("huizenzoeker.collector")

PAGE_SIZE = 15  # Funda geeft 15 resultaten per pagina
_run_lock = threading.Lock()

STATUS_NL = {
    "available": "beschikbaar",
    "negotiations": "onder bod",
    "under_bid": "onder bod",
    "sold_under_reservation": "verkocht o.v.",
    "sold": "verkocht",
}
SOLD_UR = "sold_under_reservation"


def norm_status(raw: Any) -> str:
    """Funda's statussen gelijktrekken: leeg = beschikbaar, under_bid = onder bod."""
    value = str(raw or "").strip().lower()
    if value in ("", "none", "available", "beschikbaar"):
        return "available"
    if value in ("under_bid", "negotiations", "onder bod"):
        return "negotiations"
    if value in ("sold_under_reservation", "verkocht onder voorbehoud"):
        return SOLD_UR
    return value


def is_new(published_at: str | None, first_seen: str | None = None, days: int = 3) -> bool:
    """Nieuw = korter dan `days` dagen op Funda (publicatiedatum; anders eerst gezien)."""
    stamp = published_at or first_seen
    if not stamp:
        return False
    try:
        return datetime.now(timezone.utc) - _ts(stamp) < timedelta(days=days)
    except ValueError:
        return False


def migrate_statuses() -> int:
    """Oude statussen in de database omzetten naar de genormaliseerde vorm (veilig om te herhalen)."""
    with db.tx() as c:
        n = c.execute("UPDATE listings SET status = 'available' WHERE status IS NULL OR status IN ('', 'None')").rowcount
        n += c.execute("UPDATE listings SET status = 'negotiations' WHERE status = 'under_bid'").rowcount
    return n

FIELDS = (
    "global_id", "url", "title", "postcode", "city", "municipality", "neighbourhood",
    "price", "price_condition", "living_area", "plot_area", "rooms", "bedrooms",
    "energy_label", "object_type", "construction", "status", "photo_id", "broker",
    "published_at",
)


class SearchClient(Protocol):
    def iter_search(self, location: Any = None, **kwargs: Any) -> Iterable[Any]: ...


_WRAPPERS = {"ShallowRef", "Ref", "Reactive", "ShallowReactive"}


def _unwrap(value: Any) -> Any:
    """Haalt Nuxt-wrappers als ['ShallowRef', [...]] weg die pyfunda 3.1.5 niet kent."""
    if isinstance(value, list):
        if len(value) == 2 and isinstance(value[0], str) and value[0] in _WRAPPERS:
            return _unwrap(value[1])
        return [_unwrap(v) for v in value]
    if isinstance(value, dict):
        return {k: _unwrap(v) for k, v in value.items()}
    return value


def _patch_pyfunda() -> None:
    """Funda verpakt de lijst woningen sinds kort in een 'ShallowRef' (gezien 15-12-2026)."""
    import funda.funda as ff

    if getattr(ff, "_hz_patched", False):
        return
    original = ff.extract_search_state
    ff.extract_search_state = lambda page: _unwrap(original(page))
    # pyfunda stuurt zonder bouwjaarfilter álle bouwperiodes mee (construction_period=before_1906,…).
    # Een browser doet dat niet; zo'n afwijkend zoekadres valt op bij Funda's botbeveiliging.
    import funda.search as fs
    periods = fs._ConstructionYearBounds.to_period_keys
    fs._ConstructionYearBounds.to_period_keys = lambda self: periods(self) if self else []
    ff._hz_patched = True


def make_client() -> SearchClient:
    from curl_cffi import requests as curl_requests
    from funda import Funda  # pas importeren als het echt nodig is (tests draaien zonder)

    _patch_pyfunda()
    client = Funda(timeout=30, min_request_interval=settings.request_interval)
    # Funda's app-zoek-API vraagt sinds 2026 een Firebase App Check-token (401 "no token
    # provided"); pyfunda valt dan terug op de zoekpagina van funda.nl. pyfunda doet zich daar
    # voor als Chrome 124, wat Akamai nu weigert (curl-fout 92). Daarom een nieuwere Chrome.
    session = curl_requests.Session(impersonate=settings.impersonate)
    session.headers.update({
        "accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "accept-language": "nl-NL,nl;q=0.9,en;q=0.8",
    })
    client._web_session = session
    try:
        session.get("https://www.funda.nl/", timeout=20)  # eerst de homepage, zoals een mens
    except Exception:
        pass
    return client


def to_record(listing: Any) -> dict | None:
    lid = listing.id
    if not lid:
        return None
    photo_ids = getattr(listing.media, "photo_ids", ()) or ()
    broker = listing.broker.name if listing.broker else None
    price = listing.price.amount or listing.price.range_min
    return {
        "id": str(lid),
        "global_id": listing.global_id,
        "url": listing.url,
        "title": listing.title,
        "postcode": listing.address.postcode,
        "city": listing.address.city,
        "municipality": listing.address.municipality,
        "neighbourhood": listing.address.neighbourhood,
        "price": price,
        "price_condition": listing.price.condition,
        "living_area": listing.areas.living or listing.areas.living_range_min,
        "plot_area": listing.areas.plot,
        "rooms": listing.rooms.total,
        "bedrooms": listing.rooms.bedrooms,
        "energy_label": listing.property_details.energy_label,
        "object_type": listing.property_details.object_type,
        "construction": listing.property_details.construction_type,
        "status": norm_status(listing.property_details.status),
        "photo_id": photo_ids[0] if photo_ids else None,
        "broker": broker,
        "published_at": listing.publication_date,
    }


def _fetch(client: SearchClient, full: bool = True) -> tuple[dict[str, dict], bool]:
    """Zoekopdrachten draaien. Geeft (gevonden, volledig?) terug.

    full=True: alle pagina's (één keer per dag). full=False: alleen de eerste QUICK_PAGES
    pagina's, nieuwste eerst. Zo blijft het aantal verzoeken naar Funda laag.
    """
    found: dict[str, dict] = {}
    unknown: list[str] = []
    complete = full
    pages = settings.max_pages if full else settings.quick_pages
    for location in settings.locations:
        kwargs = settings.search_filters()
        if settings.radius_km:
            kwargs["radius_km"] = settings.radius_km
        if not full:
            kwargs["sort"] = "newest"
        count = 0
        try:
            for listing in client.iter_search(location, max_pages=pages, **kwargs):
                count += 1
                rec = to_record(listing)
                if rec is None:
                    continue
                # dubbel controleren: Funda's filter is leidend, maar we vertrouwen niet blind
                if rec["bedrooms"] is not None and rec["bedrooms"] < settings.min_bedrooms:
                    continue
                if settings.max_price and rec["price"] and rec["price"] > settings.max_price:
                    continue
                if settings.min_living_area and rec["living_area"] and rec["living_area"] < settings.min_living_area:
                    continue
                if not settings.label_ok(rec["energy_label"]):  # Funda zelf filtert hier niet op
                    continue
                found[rec["id"]] = rec
        except Exception as exc:
            if "could not resolve location" not in str(exc):
                raise
            # onbekende plaatsnaam: de andere plaatsen gewoon doorzoeken
            log.warning("Funda kent de plaats '%s' niet; overgeslagen", location)
            unknown.append(location)
            complete = False
            continue
        log.info("%s: %d resultaten", location, count)
        if full and count >= settings.max_pages * PAGE_SIZE:
            log.warning("%s: MAX_PAGES (%d) bereikt, mogelijk niet alles opgehaald",
                        location, settings.max_pages)
            complete = False
    _store_unknown(unknown)
    return found, complete


def _store_unknown(unknown: list[str]) -> None:
    """Onbekende plaatsnamen bewaren, zodat de pagina Zoekopdracht ze kan tonen."""
    import json

    with db.tx() as c:
        c.execute("INSERT INTO settings (key, value) VALUES ('unknown_locations', ?) "
                  "ON CONFLICT(key) DO UPDATE SET value = excluded.value", (json.dumps(unknown),))


def _apply(found: dict[str, dict], complete: bool, baseline: bool) -> dict:
    ts = db.now()
    new_rows: list[dict] = []
    price_drops: list[tuple[dict, int]] = []
    fav_changes: list[tuple[dict, str]] = []

    with db.tx() as c:
        existing = {r["id"]: dict(r) for r in c.execute("SELECT * FROM listings")}

        for lid, rec in found.items():
            old = existing.get(lid)
            if old is None:
                cols = ", ".join(("id", *FIELDS, "first_seen", "last_seen"))
                marks = ", ".join("?" for _ in range(len(FIELDS) + 3))
                c.execute(f"INSERT INTO listings ({cols}) VALUES ({marks})",
                          (lid, *(rec[f] for f in FIELDS), ts, ts))
                c.execute("INSERT INTO price_history VALUES (?, ?, ?)", (lid, rec["price"], ts))
                c.execute("INSERT INTO events (listing_id, kind, new_value, at) VALUES (?, 'new', ?, ?)",
                          (lid, rec["price"], ts))
                # alleen melden als hij echt nieuw is: niet al verkocht o.v. en recent op Funda gezet
                # (anders krijg je na het vergroten van je zoekgebied tientallen 'nieuwe' oude woningen)
                if not baseline and rec["status"] != SOLD_UR and (
                        not rec["published_at"] or is_new(rec["published_at"], days=7)):
                    new_rows.append(rec)
                continue

            merged = {**old, **rec}
            if rec["price"] and old["price"] and rec["price"] != old["price"]:
                kind = "price_down" if rec["price"] < old["price"] else "price_up"
                c.execute("INSERT INTO price_history VALUES (?, ?, ?)", (lid, rec["price"], ts))
                c.execute("INSERT INTO events (listing_id, kind, old_value, new_value, at) "
                          "VALUES (?, ?, ?, ?, ?)", (lid, kind, old["price"], rec["price"], ts))
                if kind == "price_down" and not old["hidden"] and rec["status"] != SOLD_UR:
                    price_drops.append((merged, old["price"]))
            if rec["status"] and old["status"] and rec["status"] != old["status"]:
                c.execute("INSERT INTO events (listing_id, kind, old_value, new_value, at) "
                          "VALUES (?, 'status', ?, ?, ?)", (lid, old["status"], rec["status"], ts))
                if old["favorite"]:
                    fav_changes.append((merged, f"status is nu {STATUS_NL.get(rec['status'], rec['status'])}"))
            if not old["active"]:
                c.execute("INSERT INTO events (listing_id, kind, at) VALUES (?, 'back', ?)", (lid, ts))

            sets = ", ".join(f"{f} = ?" for f in FIELDS)
            c.execute(f"UPDATE listings SET {sets}, last_seen = ?, active = 1, gone_reason = NULL, "
                      f"sold_date = NULL WHERE id = ?",
                      (*(rec[f] for f in FIELDS), ts, lid))

        went_offline = 0
        # Alleen als we zeker weten dat we alles gezien hebben
        if complete and found:
            for lid, old in existing.items():
                if old["active"] and lid not in found:
                    went_offline += 1
                    c.execute("UPDATE listings SET active = 0 WHERE id = ?", (lid,))
                    c.execute("INSERT INTO events (listing_id, kind, old_value, at) "
                              "VALUES (?, 'offline', ?, ?)", (lid, old["status"], ts))
                    if old["favorite"]:
                        fav_changes.append((old, "staat niet meer in de zoekresultaten (verkocht of offline)"))

    if new_rows or price_drops or fav_changes:
        notify.notify_changes(new_rows, price_drops, fav_changes)

    return {"found": len(found), "new": len(new_rows) if not baseline else len(found),
            "price_drops": len(price_drops), "offline": went_offline, "baseline": baseline}


def full_run_due() -> bool:
    """Volledige run nodig? Eerste keer, dagelijks rond FULL_SYNC_HOUR, of na 36 uur zonder."""
    if search_change_pending():
        return True  # zoekopdracht gewijzigd: alles opnieuw ophalen
    from zoneinfo import ZoneInfo

    last = db.query_one("SELECT finished_at FROM runs WHERE ok = 1 AND (kind = 'full' OR kind IS NULL) "
                        "ORDER BY id DESC LIMIT 1")
    if not last:
        return True
    age = datetime.now(timezone.utc) - _ts(last["finished_at"])
    hour = datetime.now(ZoneInfo("Europe/Amsterdam")).hour
    return (age > timedelta(hours=20) and hour == settings.full_sync_hour) or age > timedelta(hours=36)


MIN_GAP = timedelta(minutes=10)          # nooit vaker dan dit, ook niet met de knop
BLOCK_PAUSE = timedelta(hours=2)          # na een blokkade door Funda: zo lang wachten…
BLOCK_PAUSE_MAX = timedelta(hours=12)     # …en bij herhaling verdubbelen tot maximaal dit


def _ts(iso: str) -> datetime:
    """ISO-tijd uit de database; zonder tijdzone = UTC."""
    t = datetime.fromisoformat(iso)
    return t if t.tzinfo else t.replace(tzinfo=timezone.utc)


def _is_block(error: str | None) -> bool:
    return bool(error) and ("403" in error or "Access Denied" in error)


def blocked_until() -> datetime | None:
    """Tot wanneer we Funda met rust laten na een blokkade (None = niet geblokkeerd)."""
    rows = db.query("SELECT ok, error, finished_at FROM runs WHERE finished_at IS NOT NULL "
                    "ORDER BY id DESC LIMIT 6")
    streak = 0
    for r in rows:
        if r["ok"] == 0 and _is_block(r["error"]):
            streak += 1
        else:
            break
    if not streak:
        return None
    pause = min(BLOCK_PAUSE * 2 ** (streak - 1), BLOCK_PAUSE_MAX)
    until = _ts(rows[0]["finished_at"]) + pause
    return until if until > datetime.now(timezone.utc) else None


def next_run_due(jitter_s: int = 0) -> datetime:
    """Wanneer de planner de volgende run mag starten."""
    now = datetime.now(timezone.utc)
    last = db.query_one("SELECT started_at, ok FROM runs ORDER BY id DESC LIMIT 1")
    if not last:
        return now
    fails = 0
    for r in db.query("SELECT ok FROM runs WHERE finished_at IS NOT NULL ORDER BY id DESC LIMIT 4"):
        if r["ok"] == 0:
            fails += 1
        else:
            break
    minutes = min(settings.interval_minutes * 2 ** fails, 240)  # bij fouten rustiger aan
    due = _ts(last["started_at"]) + timedelta(minutes=minutes, seconds=jitter_s)
    block = blocked_until()
    return max(due, block) if block else due


def why_not_now() -> str | None:
    """Reden waarom er nu geen (handmatige) run mag starten, of None als het mag."""
    block = blocked_until()
    if block:
        return f"Funda blokkeert tijdelijk; volgende poging na {_hhmm(block)}"
    last = db.query_one("SELECT started_at FROM runs ORDER BY id DESC LIMIT 1")
    if last:
        allowed = _ts(last["started_at"]) + MIN_GAP
        if allowed > datetime.now(timezone.utc):
            return f"De vorige run was net; probeer het na {_hhmm(allowed)} opnieuw"
    if _run_lock.locked():
        return "Er loopt al een run"
    return None


def _hhmm(moment: datetime) -> str:
    from zoneinfo import ZoneInfo
    return moment.astimezone(ZoneInfo("Europe/Amsterdam")).strftime("%H:%M")


def run_once(client: SearchClient | None = None, full: bool | None = None,
             check_limits: bool = True) -> dict:
    """Eén run. check_limits=False alleen voor tests."""
    if check_limits and (reason := why_not_now()):
        log.info("Run overgeslagen: %s", reason)
        return {"skipped": reason}
    if not _run_lock.acquire(blocking=False):
        return {"skipped": "er loopt al een run"}
    run_id = None
    try:
        if full is None:
            full = full_run_due()
        with db.tx() as c:
            baseline = c.execute("SELECT 1 FROM runs WHERE ok = 1 LIMIT 1").fetchone() is None
            run_id = c.execute("INSERT INTO runs (started_at, kind) VALUES (?, ?)",
                               (db.now(), "full" if full else "quick")).lastrowid
        log.info("%s run gestart", "Volledige" if full else "Snelle")

        own_client = client is None
        client = client or make_client()
        try:
            found, complete = _fetch(client, full)

            if not found and full:
                active = db.query_one("SELECT COUNT(*) n FROM listings WHERE active = 1")["n"]
                if active:
                    raise RuntimeError("0 resultaten terwijl er actieve woningen zijn; "
                                       "waarschijnlijk een blokkade of API-wijziging")

            result = _apply(found, complete, baseline)
            with db.tx() as c:
                c.execute("UPDATE runs SET finished_at = ?, ok = 1, found = ?, new = ? WHERE id = ?",
                          (db.now(), result["found"], result["new"], run_id))
            log.info("Run klaar: %s", result)
            # daarna rustig een paar detailpagina's voor de VvE-bijdrage (mag nooit de run breken)
            try:
                from . import details
                details.classify_gone()
                result["details"] = details.enrich(client)
            except Exception:
                log.exception("VvE-gegevens ophalen mislukt")
        finally:
            if own_client and hasattr(client, "close"):
                client.close()
        if result["found"]:
            from . import geo
            geo.geocode_in_background()  # coördinaten voor de kaart
        return result
    except Exception as exc:
        log.exception("Run mislukt")
        if run_id is not None:
            with db.tx() as c:
                c.execute("UPDATE runs SET finished_at = ?, ok = 0, error = ? WHERE id = ?",
                          (db.now(), str(exc)[:500], run_id))
        _maybe_alert_failures()
        blocked = "403" in str(exc) or "Access Denied" in str(exc)
        return {"error": str(exc), "blocked": blocked}
    finally:
        _run_lock.release()


def _maybe_alert_failures() -> None:
    """Eén melding als de laatste 3 runs allemaal mislukt zijn (niet bij elke fout)."""
    rows = db.query("SELECT ok FROM runs WHERE finished_at IS NOT NULL ORDER BY id DESC LIMIT 4")
    oks = [r["ok"] for r in rows]
    if len(oks) >= 3 and oks[:3] == [0, 0, 0] and (len(oks) == 3 or oks[3] == 1):
        notify.send("⚠️ Huizenzoeker: de laatste 3 keer ophalen bij Funda is mislukt. "
                    "Kijk in de logs (docker logs huizenzoeker).")


def search_change_pending() -> bool:
    """Is de zoekopdracht gewijzigd na de laatste geslaagde volledige run?"""
    changed = db.query_one("SELECT value FROM settings WHERE key = 'search_changed_at'")
    if not changed:
        return False
    last = db.query_one("SELECT finished_at FROM runs WHERE ok = 1 AND (kind = 'full' OR kind IS NULL) "
                        "ORDER BY id DESC LIMIT 1")
    return not last or _ts(changed["value"]) > _ts(last["finished_at"])
