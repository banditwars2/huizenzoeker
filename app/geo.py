"""Coördinaten opzoeken bij PDOK (gratis adressenservice van het Kadaster).

Funda geeft in de zoekresultaten geen coördinaten mee; daarom zoeken we per woning
postcode + huisnummer op. Het resultaat wordt in de database bewaard, dus elk adres
wordt maar één keer opgevraagd.
"""

from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
import urllib.parse
import urllib.request

from . import db

log = logging.getLogger("huizenzoeker.geo")

PDOK_URL = "https://api.pdok.nl/bzk/locatieserver/search/v3_1/free"
_lock = threading.Lock()
_POINT = re.compile(r"POINT\s*\(\s*([-\d.]+)\s+([-\d.]+)\s*\)")


def _query(q: str, fq: str) -> tuple[float, float] | None:
    """Eén zoekvraag aan PDOK. Geeft (lat, lon) of None."""
    params = urllib.parse.urlencode({"q": q, "fq": fq, "rows": 1, "fl": "centroide_ll,weergavenaam,type"})
    req = urllib.request.Request(f"{PDOK_URL}?{params}", headers={"User-Agent": "huizenzoeker/1.0"})
    with urllib.request.urlopen(req, timeout=15) as resp:
        docs = json.load(resp).get("response", {}).get("docs", [])
    if not docs:
        return None
    m = _POINT.search(docs[0].get("centroide_ll", ""))
    return (float(m.group(2)), float(m.group(1))) if m else None


def _house_number(title: str | None) -> str | None:
    """'Voorbeeldstraat 289-BS' -> '289'; 'Laan van de Proef 12 A' -> '12'."""
    numbers = re.findall(r"\b(\d+)", title or "")
    return numbers[-1] if numbers else None


def locate_listing(title: str | None, postcode: str | None, city: str | None) -> tuple[float, float] | None:
    pc = (postcode or "").replace(" ", "").upper()
    nr = _house_number(title)
    if pc and nr and (hit := _query(f"{pc} {nr}", "type:adres")):
        return hit
    if pc and (hit := _query(pc, "type:postcode")):
        return hit  # postcode is al op straatniveau nauwkeurig
    if title and city:
        return _query(f"{title} {city}", "type:adres")
    return None


def geocode_pending(limit: int = 500) -> int:
    """Coördinaten opzoeken voor woningen die ze nog niet hebben. Geeft het aantal gevonden."""
    if not _lock.acquire(blocking=False):
        return 0
    found = 0
    try:
        rows = db.query("SELECT id, title, postcode, city FROM listings WHERE geo IS NULL "
                        "ORDER BY active DESC, first_seen DESC LIMIT ?", (limit,))
        for r in rows:
            try:
                hit = locate_listing(r["title"], r["postcode"], r["city"])
            except Exception as exc:  # netwerkprobleem: later opnieuw proberen
                log.warning("PDOK niet bereikbaar (%s); later opnieuw", type(exc).__name__)
                break
            with db.tx() as c:
                if hit:
                    c.execute("UPDATE listings SET lat = ?, lon = ?, geo = 'ok' WHERE id = ?", (*hit, r["id"]))
                    found += 1
                else:
                    c.execute("UPDATE listings SET geo = 'fail' WHERE id = ?", (r["id"],))
            time.sleep(0.2)  # vriendelijk blijven voor PDOK
        if rows:
            log.info("Coördinaten gevonden voor %d van %d woningen", found, len(rows))
        return found
    finally:
        _lock.release()


def geocode_in_background() -> None:
    if os.getenv("DISABLE_SCHEDULER"):  # ontwikkelen/testen: geen netwerkverkeer op de achtergrond
        return
    def work() -> None:
        geocode_pending()
        from . import travel  # daarna de fietstijd, want die heeft de coördinaten nodig
        travel.compute_pending()
        travel.compute_ov_pending()

    threading.Thread(target=work, name="geocoder", daemon=True).start()


def place_center(slug: str) -> tuple[float, float] | None:
    """Middelpunt van een zoekplaats ('utrecht', 'de-bilt', 'gemeente-utrecht'). Wordt bewaard."""
    key = f"geo:place:{slug}"
    row = db.query_one("SELECT value FROM settings WHERE key = ?", (key,))
    if row:
        value = json.loads(row["value"])
        return tuple(value) if value else None
    name = slug.replace("-", " ")
    try:
        if slug.startswith("gemeente-"):
            hit = _query(name.removeprefix("gemeente "), "type:gemeente")
        else:
            hit = _query(name, "type:woonplaats") or _query(name, "type:gemeente")
    except Exception as exc:
        log.warning("PDOK niet bereikbaar voor plaats %s (%s)", slug, type(exc).__name__)
        return None  # niet bewaren: volgende keer opnieuw proberen
    with db.tx() as c:
        c.execute("INSERT INTO settings (key, value) VALUES (?, ?) "
                  "ON CONFLICT(key) DO UPDATE SET value = excluded.value", (key, json.dumps(hit)))
    return hit
