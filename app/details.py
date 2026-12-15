"""VvE-gegevens en verkoopstatus van de detailpagina's van Funda halen.

Verdwijnt een woning uit de zoekresultaten, dan kijkt de app op de pagina van die woning of hij
echt verkocht is ("Status: Verkocht"), nog te koop is (dan viel hij buiten je zoekopdracht) of
van Funda is gehaald (404). Alleen echt verkochte woningen komen onder het tabblad Verkocht.

Funda zet de VvE-bijdrage niet in de zoekresultaten, alleen op de pagina van de woning zelf
(Kenmerken → Overdracht → "Bijdrage VvE: € 93,62 per maand", en de VvE-checklist).
Daarom halen we per run een klein aantal detailpagina's op (DETAIL_PER_RUN, standaard 12),
met dezelfde pauze tussen verzoeken als bij het zoeken. Zo zijn alle woningen binnen een
dag bijgewerkt zonder dat Funda gaat blokkeren.

Handmatig testen (1 woning, 2 verzoeken naar Funda):
    docker exec huizenzoeker python -m app.details            # neemt zelf een appartement
    docker exec huizenzoeker python -m app.details <funda-url>
"""

from __future__ import annotations

import html as htmllib
import json
import logging
import os
import random
import re
import sys
import time
from datetime import datetime, timedelta, timezone
from typing import Any

from . import db
from .config import settings

log = logging.getLogger("huizenzoeker.details")

PER_RUN = int(os.getenv("DETAIL_PER_RUN", "12") or 12)
RECHECK_DAYS = 30          # VvE-bijdrage verandert zelden; eens per maand opnieuw kijken
PAUSE_HOURS = 3            # na een 403 even geen detailpagina's

# labels uit de VvE-checklist van Funda (en oudere varianten)
CHECKLIST = (
    "Inschrijving KvK", "Jaarlijkse vergadering", "Periodiek onderhoud", "Onderhoudsplan",
    "Opstalverzekering", "Reservefonds aanwezig", "Periodieke bijdrage", "Meerjarenonderhoudsplan",
)
COST_PRIORITY = (r"Bijdrage\s+VvE", r"Periodieke\s+bijdrage", r"VvE[- ]bijdrage", r"Servicekosten")
_AMOUNT = r"€\s*([\d.]+(?:,\d{1,2})?)(?:,-)?\s*(?:per\s+(maand|kwartaal|jaar))?"


def _clean(raw: str) -> str:
    text = raw.replace("\\u20ac", "€").replace("\\u00a0", " ").replace("\\/", "/")
    text = htmllib.unescape(text).replace("\xa0", " ").replace("&euro;", "€")
    return text


def _to_month(amount: str, per: str | None) -> float | None:
    value = amount.replace(".", "").replace(",", ".")
    try:
        euros = float(value)
    except ValueError:
        return None
    if per == "kwartaal":
        euros /= 3
    elif per == "jaar":
        euros /= 12
    return round(euros, 2)


def _cost(text: str) -> float | None:
    """Eerst het officiële kenmerk "Bijdrage VvE"; pas daarna wat de makelaar in de tekst zet."""
    for label in COST_PRIORITY:
        for m in re.finditer(label, text, re.I):
            window = text[m.end():m.end() + 300]
            # niet doorlezen tot in het volgende kenmerk met een eigen bedrag
            window = re.split(r"Vraagprijs|Koopsom|Huurprijs|Waarborgsom|Erfpacht|Canon", window)[0]
            a = re.search(_AMOUNT, window)
            if a and (cost := _to_month(a.group(1), (a.group(2) or "maand").lower())) is not None:
                return cost
    return None


def parse_vve(raw_html: str) -> dict | None:
    """Zoekt VvE-gegevens in de HTML (of Nuxt-data) van een detailpagina.

    Geeft None als dit geen herkenbare woningpagina is (dan niets opslaan), anders
    {"vve": "ja"/"nee", "cost": €/maand of None, "items": {label: "Ja"/"Nee"}}.
    """
    text = _clean(raw_html)
    if not re.search(r"Vraagprijs|Overdracht|Kenmerken", text):
        return None
    cost = _cost(text)
    items: dict[str, str] = {}
    for label in CHECKLIST:
        m = re.search(re.escape(label) + r"""[\s\S]{0,200}?[>":]\s*(Ja|Nee)\b""", text)
        if m:
            items[label] = m.group(1)
    has = cost is not None or bool(items)
    return {"vve": "ja" if has else "nee", "cost": cost, "items": items}


_SEP = r"""(?:\s|<[^>]*>|[":*,]|\\")*"""
_STATUSES = r"(Verkocht onder voorbehoud|Verkocht|Beschikbaar|Onder bod|Onder optie|Ingetrokken)"
SOLD = ("Verkocht", "Verkocht onder voorbehoud")
FOR_SALE = ("Beschikbaar", "Onder bod", "Onder optie")


def parse_status(raw_html: str) -> tuple[str | None, str | None]:
    """('Verkocht', '2 juni 2025') uit Kenmerken → Overdracht; (None, None) als het er niet staat."""
    text = _clean(raw_html)
    m = re.search(r"\bStatus" + _SEP + _STATUSES, text)
    d = re.search(r"Verkoopdatum" + _SEP + r"(\d{1,2} [a-z]+ \d{4})", text)
    return (m.group(1) if m else None), (d.group(1) if d else None)


def classify_gone() -> int:
    """Verdwenen woningen die buiten de huidige zoekopdracht vallen meteen als 'buiten' markeren;
    die hoeven niet gecontroleerd te worden en horen niet onder Verkocht."""
    from .search_settings import area_verdict, criteria_sql

    crit, params = criteria_sql()
    with db.tx() as c:
        n = c.execute(f"UPDATE listings SET gone_reason = 'outside' WHERE active = 0 "
                      f"AND gone_reason IS NULL AND NOT {crit}", params).rowcount
    rows = db.query("SELECT id, city, lat, lon FROM listings WHERE active = 0 AND gone_reason IS NULL")
    outside = [r["id"] for r in rows if area_verdict(r["city"], r["lat"], r["lon"]) is False]
    if outside:
        with db.tx() as c:
            c.executemany("UPDATE listings SET gone_reason = 'outside' WHERE id = ?", [(i,) for i in outside])
    return n + len(outside)


def gone_pending(limit: int) -> list[dict]:
    rows = db.query(
        "SELECT id, url, title, city, favorite FROM listings WHERE active = 0 AND hidden = 0 "
        "AND gone_reason IS NULL AND url IS NOT NULL AND COALESCE(detail_tries, 0) < 3 "
        "ORDER BY favorite DESC, last_seen DESC LIMIT ?", (limit,))
    return [dict(r) for r in rows]


def _get(client: Any, url: str) -> tuple[int, str]:
    if hasattr(client, "fetch_detail_html"):          # tests
        return client.fetch_detail_html(url)
    session = getattr(client, "web_session", None)
    if session is None:
        raise RuntimeError("geen websessie")
    r = session.get(url, timeout=30)
    return r.status_code, r.text


def _paused_until() -> datetime | None:
    row = db.query_one("SELECT value FROM settings WHERE key = 'detail_pause_until'")
    if not row:
        return None
    until = datetime.fromisoformat(json.loads(row["value"]))
    return until if until > datetime.now(timezone.utc) else None


def _set_setting(key: str, value: Any) -> None:
    with db.tx() as c:
        c.execute("INSERT INTO settings (key, value) VALUES (?, ?) "
                  "ON CONFLICT(key) DO UPDATE SET value = excluded.value", (key, json.dumps(value)))


def pending(limit: int = PER_RUN) -> list[dict]:
    """Welke woningen eerst: nog nooit bekeken, favorieten, nieuwste; daarna verouderde."""
    from .search_settings import criteria_sql

    crit, params = criteria_sql()
    old = (datetime.now(timezone.utc) - timedelta(days=RECHECK_DAYS)).replace(microsecond=0).isoformat()
    rows = db.query(
        f"SELECT id, url, title FROM listings WHERE active = 1 AND hidden = 0 AND url IS NOT NULL "
        f"AND COALESCE(status, '') != 'sold_under_reservation' AND {crit} "
        f"AND (detail_checked IS NULL OR detail_checked < :old) AND COALESCE(detail_tries, 0) < 3 "
        f"ORDER BY (detail_checked IS NULL) DESC, favorite DESC, "
        f"COALESCE(published_at, first_seen) DESC LIMIT :lim",
        {**params, "old": old, "lim": limit})
    return [dict(r) for r in rows]


def progress() -> dict:
    row = db.query_one(
        "SELECT SUM(detail_checked IS NOT NULL) checked, COUNT(*) total, SUM(vve = 'ja') vve "
        "FROM listings WHERE active = 1 AND hidden = 0 "
        "AND COALESCE(status, '') != 'sold_under_reservation'")
    gone = db.query_one("SELECT COUNT(*) n FROM listings WHERE active = 0 AND hidden = 0 "
                        "AND gone_reason IS NULL AND COALESCE(detail_tries, 0) < 3")["n"]
    return {"checked": row["checked"] or 0, "total": row["total"] or 0, "vve": row["vve"] or 0,
            "gone_pending": gone}


def enrich(client: Any, limit: int = PER_RUN, pause: float | None = None) -> dict:
    """Haalt voor maximaal `limit` woningen de detailpagina op. Fouten breken de run niet."""
    if limit <= 0:
        return {"skipped": "uitgeschakeld"}
    if not (hasattr(client, "fetch_detail_html") or getattr(client, "web_session", None) is not None):
        return {"skipped": "client zonder websessie"}
    if until := _paused_until():
        return {"skipped": f"pauze tot {until.isoformat()}"}
    # eerst verdwenen woningen (verkocht of niet?), daarna VvE-gegevens
    todo = [dict(r, gone=True) for r in gone_pending(limit)]
    todo += pending(limit - len(todo)) if len(todo) < limit else []
    pause = settings.request_interval if pause is None else pause
    done = vve = sold = 0
    for i, row in enumerate(todo):
        if i:
            time.sleep(pause + random.uniform(0, 2))
        try:
            status, body = _get(client, row["url"])
        except Exception as exc:  # netwerkfout: later opnieuw
            log.warning("Detailpagina %s mislukt: %s", row["url"], exc)
            _bump(row["id"])
            continue
        if status in (403, 429):
            log.warning("Funda weigert detailpagina's (status %s); %s uur pauze", status, PAUSE_HOURS)
            _set_setting("detail_pause_until",
                         (datetime.now(timezone.utc) + timedelta(hours=PAUSE_HOURS)).isoformat())
            break
        if row.get("gone"):
            result = _check_gone(row, status, body)
            if result is None:
                _bump(row["id"])
            sold += result == "sold"
            continue
        if status in (404, 410):
            _store(row["id"], None)  # woning weg; niet blijven proberen
            continue
        info = parse_vve(body) if status == 200 else None
        if info is None:
            log.warning("Detailpagina %s niet herkend (status %s)", row["url"], status)
            _bump(row["id"])
            continue
        _store(row["id"], info)
        done += 1
        vve += info["vve"] == "ja"
    if done:
        log.info("VvE-gegevens bijgewerkt voor %s woning(en), %s met VvE", done, vve)
    if sold:
        log.info("%s verdwenen woning(en) bevestigd als verkocht", sold)
    return {"checked": done, "vve": vve, "sold": sold}


def _check_gone(row: dict, status: int, body: str) -> str | None:
    """Verdwenen woning indelen: 'sold', 'withdrawn' of 'outside'. None = later opnieuw proberen."""
    if status in (404, 410):
        reason, sold_date = "withdrawn", None
    elif status == 200:
        state, sold_date = parse_status(body)
        if state in SOLD:
            reason = "sold"
        elif state in FOR_SALE:
            reason = "outside"  # nog te koop, maar valt buiten je zoekopdracht (bijv. prijs verhoogd)
        else:
            return None
        if (info := parse_vve(body)) is not None:
            _store(row["id"], info)
    else:
        return None
    with db.tx() as c:
        c.execute("UPDATE listings SET gone_reason = ?, sold_date = ? WHERE id = ?",
                  (reason, sold_date, row["id"]))
    if reason == "sold" and row.get("favorite") and settings.notify_favorite_status:
        from . import notify
        when = f" op {sold_date}" if sold_date else ""
        notify.send(f"🏷 Favoriet verkocht{when}: {row['title']}, {row['city'] or ''}\n{row['url']}")
    return reason


def _bump(lid: str) -> None:
    with db.tx() as c:
        c.execute("UPDATE listings SET detail_tries = COALESCE(detail_tries, 0) + 1 WHERE id = ?", (lid,))


def _store(lid: str, info: dict | None) -> None:
    with db.tx() as c:
        if info is None:
            c.execute("UPDATE listings SET detail_checked = ? WHERE id = ?", (db.now(), lid))
        else:
            c.execute("UPDATE listings SET vve = ?, vve_cost = ?, vve_info = ?, detail_checked = ?, "
                      "detail_tries = 0 WHERE id = ?",
                      (info["vve"], info["cost"], json.dumps(info["items"], ensure_ascii=False) if info["items"] else None,
                       db.now(), lid))


def _diagnose(url: str | None) -> None:
    from .collector import make_client

    if not url:
        row = (db.query_one("SELECT url FROM listings WHERE active = 1 AND object_type = 'apartment' "
                            "ORDER BY COALESCE(published_at, first_seen) DESC LIMIT 1")
               or db.query_one("SELECT url FROM listings WHERE active = 1 "
                               "ORDER BY COALESCE(published_at, first_seen) DESC LIMIT 1"))
        if not row:
            print("Geen woningen in de database.")
            return
        url = row["url"]
    print("Ophalen:", url)
    client = make_client()
    try:
        status, body = _get(client, url)
    finally:
        client.close()
    print("HTTP-status:", status, "· lengte:", len(body))
    print("Resultaat:", parse_vve(body))
    print("Status:", parse_status(body))
    text = _clean(body)
    for m in list(re.finditer(r"VvE|Vereniging van Eigena", text, re.I))[:6]:
        snippet = re.sub(r"<[^>]+>", " ", text[max(0, m.start() - 60):m.end() + 160])
        print("  …", re.sub(r"\s+", " ", snippet).strip()[:220])


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    _diagnose(sys.argv[1] if len(sys.argv) > 1 else None)
