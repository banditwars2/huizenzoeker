"""Zoekcriteria die je in de webpagina aanpast. Ze gaan voor op de waarden in .env."""

from __future__ import annotations

import json
import re

from . import db
from .config import ENERGY_LABELS, Settings, settings

RADII = [0, 1, 2, 5, 10, 15, 30, 50]  # 0 = geen straal; de rest kent Funda
TYPES = {"house": "Huis", "apartment": "Appartement"}

# veld -> (omschrijving voor foutmeldingen)
EDITABLE = ("locations", "radius_km", "min_bedrooms", "min_price", "max_price",
            "min_living_area", "object_types", "min_energy_label", "energy_unknown", "interval_minutes")

_defaults = Settings()  # de waarden uit .env, voor de knop "terug naar .env"


def current() -> dict:
    return {k: getattr(settings, k) for k in EDITABLE}


def env_defaults() -> dict:
    return {k: getattr(_defaults, k) for k in EDITABLE}


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9-]", "", re.sub(r"\s+", "-", text.strip().lower()))


def _opt_int(value, name: str, lo: int, hi: int) -> int | None:
    if value in (None, "", 0, "0"):
        return None
    try:
        n = int(str(value).replace(".", "").replace(" ", ""))
    except ValueError:
        raise ValueError(f"{name}: geen geldig getal")
    if not lo <= n <= hi:
        raise ValueError(f"{name}: moet tussen {lo:,} en {hi:,} liggen".replace(",", "."))
    return n


def validate(data: dict) -> dict:
    """Controleert de invoer uit het formulier en geeft nette waarden terug."""
    raw_locs = data.get("locations") or []
    if isinstance(raw_locs, str):
        raw_locs = raw_locs.split(",")
    locations = [s for s in (_slug(x) for x in raw_locs) if s]
    if not locations:
        raise ValueError("Vul minstens één plaats in")
    if len(locations) > 10:
        raise ValueError("Maximaal 10 plaatsen")

    radius = int(data.get("radius_km") or 0)
    if radius not in RADII:
        raise ValueError("Ongeldige straal")

    min_bedrooms = _opt_int(data.get("min_bedrooms"), "Min. slaapkamers", 1, 10) or 1
    min_price = _opt_int(data.get("min_price"), "Min. prijs", 1, 10_000_000)
    max_price = _opt_int(data.get("max_price"), "Max. prijs", 1, 10_000_000)
    if min_price and max_price and min_price > max_price:
        raise ValueError("Min. prijs is hoger dan max. prijs")
    min_area = _opt_int(data.get("min_living_area"), "Min. woonoppervlak", 1, 2000)

    types = [t for t in (data.get("object_types") or []) if t in TYPES]
    if not types:
        raise ValueError("Kies minstens één woningtype")

    label = (data.get("min_energy_label") or "").strip().upper() or None
    if label is not None and label not in ENERGY_LABELS:
        raise ValueError("Ongeldig energielabel")
    unknown = data.get("energy_unknown")
    unknown = True if unknown is None else bool(unknown)

    interval = _opt_int(data.get("interval_minutes"), "Interval", 15, 240) or 45

    return {
        "locations": locations, "radius_km": radius or None, "min_bedrooms": min_bedrooms,
        "min_price": min_price, "max_price": max_price, "min_living_area": min_area,
        "object_types": types, "min_energy_label": label, "energy_unknown": unknown,
        "interval_minutes": interval,
    }


def apply(values: dict) -> None:
    for key, value in values.items():
        if key in EDITABLE:
            setattr(settings, key, value)


def load() -> None:
    """Bij het opstarten: opgeslagen criteria uit de database toepassen."""
    row = db.query_one("SELECT value FROM settings WHERE key = 'search'")
    if row:
        try:
            apply(validate(json.loads(row["value"])))
        except (ValueError, TypeError):
            pass  # kapotte waarde: dan gewoon .env gebruiken


def save(values: dict) -> int:
    """Opslaan + toepassen. Geeft het aantal actieve woningen terug dat buiten de criteria valt.

    Er wordt niets in de database veranderd: de pagina 'Te koop' filtert zelf op de huidige
    criteria. Ruim je de criteria later weer op, dan komen die woningen gewoon terug.
    """
    before = current()
    search_changed = any(before[k] != values.get(k) for k in EDITABLE if k != "interval_minutes")
    with db.tx() as c:
        c.execute("INSERT INTO settings (key, value) VALUES ('search', ?) "
                  "ON CONFLICT(key) DO UPDATE SET value = excluded.value", (json.dumps(values),))
        if search_changed:  # de volgende run wordt een volledige run met de nieuwe zoekopdracht
            c.execute("INSERT INTO settings (key, value) VALUES ('search_changed_at', ?) "
                      "ON CONFLICT(key) DO UPDATE SET value = excluded.value", (db.now(),))
    apply(values)
    where, params = criteria_sql()
    total = db.query_one("SELECT COUNT(*) n FROM listings WHERE active = 1 AND hidden = 0")["n"]
    matching = db.query_one(f"SELECT COUNT(*) n FROM listings WHERE active = 1 AND hidden = 0 AND {where}",
                            params)["n"]
    return total - matching


def reset() -> None:
    with db.tx() as c:
        c.execute("DELETE FROM settings WHERE key = 'search'")
        c.execute("INSERT INTO settings (key, value) VALUES ('search_changed_at', ?) "
                  "ON CONFLICT(key) DO UPDATE SET value = excluded.value", (db.now(),))
    apply(env_defaults())


def criteria_sql() -> tuple[str, dict]:
    """SQL-voorwaarde 'voldoet aan de huidige criteria' (alleen de cijfers en het type;
    plaats en straal bepaalt Funda bij het ophalen). Onbekende waarden tellen als 'voldoet'."""
    cond, params = [], {}
    cond.append("(bedrooms IS NULL OR bedrooms >= :c_slpk)")
    params["c_slpk"] = settings.min_bedrooms
    if settings.max_price:
        cond.append("(price IS NULL OR price <= :c_maxp)")
        params["c_maxp"] = settings.max_price
    if settings.min_price:
        cond.append("(price IS NULL OR price >= :c_minp)")
        params["c_minp"] = settings.min_price
    if settings.min_living_area:
        cond.append("(living_area IS NULL OR living_area >= :c_area)")
        params["c_area"] = settings.min_living_area
    marks = ", ".join(f":c_t{i}" for i, _ in enumerate(settings.object_types))
    cond.append(f"(object_type IS NULL OR object_type IN ({marks}))")
    params.update({f"c_t{i}": t for i, t in enumerate(settings.object_types)})
    if settings.min_energy_label in ENERGY_LABELS:
        allowed = ENERGY_LABELS[:ENERGY_LABELS.index(settings.min_energy_label) + 1]
        label = "UPPER(REPLACE(TRIM(COALESCE(energy_label, '')), ' ', ''))"
        ok = ", ".join(f":c_l{i}" for i in range(len(allowed)))
        known = ", ".join(f":c_k{i}" for i in range(len(ENERGY_LABELS)))
        unknown = f" OR {label} NOT IN ({known})" if settings.energy_unknown else ""
        cond.append(f"({label} IN ({ok}){unknown})")
        params.update({f"c_l{i}": v for i, v in enumerate(allowed)})
        params.update({f"c_k{i}": v for i, v in enumerate(ENERGY_LABELS)})
    return "(" + " AND ".join(cond) + ")", params


def area_verdict(city: str | None, lat: float | None, lon: float | None) -> bool | None:
    """Ligt de woning in het huidige zoekgebied? True / False / None (weet ik niet zeker)."""
    from . import geo

    slugs = settings.locations
    if not slugs:
        return None
    if not settings.radius_km:
        if city:
            cs = _slug(city)
            if cs in slugs or f"gemeente-{cs}" in slugs:
                return True
        # gemeenten, provincies en postcodes bevatten meer dan één plaatsnaam: dan niet gokken
        if any(s.startswith(("gemeente-", "provincie-")) or s[:4].isdigit() for s in slugs):
            return None
        return False if city else None
    if lat is None or lon is None:
        return None
    dists = [_km(lat, lon, *c) for s in slugs if (c := geo.place_center(s))]
    if not dists:
        return None
    if min(dists) <= settings.radius_km:
        return True
    # Funda rekent de straal vanaf de rand van de plaats: ruime marge voordat het 'erbuiten' is
    return False if min(dists) > settings.radius_km + 10 else None


def _km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    from math import asin, cos, radians, sin, sqrt
    a = sin(radians(lat2 - lat1) / 2) ** 2 + cos(radians(lat1)) * cos(radians(lat2)) * sin(radians(lon2 - lon1) / 2) ** 2
    return 12742 * asin(sqrt(a))


def repair_old_deactivations() -> int:
    """Eenmalig: een eerdere versie zette woningen op 'offline' als ze bij Opslaan niet meer
    aan de criteria voldeden. Die woningen (zonder echte offline-gebeurtenis) terugzetten."""
    if db.query_one("SELECT 1 FROM settings WHERE key = 'repair_v1'"):
        return 0
    with db.tx() as c:
        n = c.execute("UPDATE listings SET active = 1 WHERE active = 0 AND id NOT IN "
                      "(SELECT listing_id FROM events WHERE kind = 'offline')").rowcount
        c.execute("INSERT INTO settings (key, value) VALUES ('repair_v1', '1')")
    return n
