"""Fiets- en OV-tijd van elke woning naar het centraal station van de eigen stad.

OV: Transitous (api.transitous.org, MOTIS met open dienstregelingsdata). Voorwaarden: de
code is open source, niet commercieel, zuinig gebruik, een User-Agent met contactgegevens
(TRANSITOUS_CONTACT in .env) en een zichtbare link naar https://transitous.org/sources/.
Zonder TRANSITOUS_CONTACT wordt er geen OV-tijd opgehaald.

Een woning krijgt de reistijd naar het grote station van zijn eigen stad (zie STATIONS).
Woningen in andere plaatsen koppel je via TRAVEL_CITIES in .env aan een station, bijvoorbeeld
TRAVEL_CITIES=nieuwegein=UT,diemen=ASD.
Routes komen van de fietsrouteplanner van FOSSGIS (routing.openstreetmap.de, OSRM met
OpenStreetMap-data). Gebruiksregels: geldige user agent, hooguit 1 verzoek per seconde, geen
zwaar gebruik. Elke woning wordt maar één keer berekend (de route verandert niet).

Handmatig testen (1 verzoek):
    docker exec huizenzoeker python -m app.travel
"""

from __future__ import annotations

import json
import logging
import os
import re
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from . import db

log = logging.getLogger("huizenzoeker.travel")

BIKE_URL = ("https://routing.openstreetmap.de/routed-bike/route/v1/driving/{lon1},{lat1};{lon2},{lat2}"
            "?overview=full&geometries=geojson")
USER_AGENT = "Huizenzoeker/1.0 (zelfgehoste woningzoeker voor eigen gebruik)"
PAUSE = 1.2  # seconden tussen verzoeken (regel: max. 1 per seconde)

STATIONS = {
    "ASD": ("Amsterdam Centraal", 52.37888, 4.90004),
    "RTD": ("Rotterdam Centraal", 51.92490, 4.46897),
    "GVC": ("Den Haag Centraal", 52.08085, 4.32480),
    "UT": ("Utrecht Centraal", 52.08929, 5.11004),
    "EHV": ("Eindhoven Centraal", 51.44335, 5.48080),
    "GN": ("Groningen", 53.21052, 6.56415),
    "TB": ("Tilburg", 51.56055, 5.08360),
    "ALM": ("Almere Centrum", 52.37503, 5.21770),
    "BD": ("Breda", 51.59546, 4.77993),
    "NM": ("Nijmegen", 51.84321, 5.85380),
    "AMF": ("Amersfoort Centraal", 52.15338, 5.37356),
    "AH": ("Arnhem Centraal", 51.98480, 5.89980),
    "HLM": ("Haarlem", 52.38780, 4.63823),
    "ZL": ("Zwolle", 52.50493, 6.09140),
}
# plaatsnaam van de woning (als slug) → station; aan te vullen met TRAVEL_CITIES in .env
CITY_STATION = {"amsterdam": "ASD", "rotterdam": "RTD", "den-haag": "GVC", "s-gravenhage": "GVC",
                "utrecht": "UT", "eindhoven": "EHV", "groningen": "GN", "tilburg": "TB",
                "almere": "ALM", "breda": "BD", "nijmegen": "NM", "amersfoort": "AMF",
                "arnhem": "AH", "haarlem": "HLM", "zwolle": "ZL"}


def _slug(text: str | None) -> str:
    return re.sub(r"[^a-z0-9-]", "", re.sub(r"\s+", "-", (text or "").strip().lower()))


def _extra_cities() -> dict[str, str]:
    """TRAVEL_CITIES=nieuwegein=UT,diemen=ASD → {'nieuwegein': 'UT', 'diemen': 'ASD'}"""
    extra = {}
    for part in os.getenv("TRAVEL_CITIES", "").split(","):
        city, _, code = part.partition("=")
        if city.strip() and code.strip().upper() in STATIONS:
            extra[_slug(city)] = code.strip().upper()
    return extra


OV_URL = "https://api.transitous.org/api/v6/plan"
OV_PAUSE = 2.0  # seconden tussen verzoeken: ruim onder wat Transitous 'veel' noemt
MODE_NL = {"BUS": "bus", "COACH": "bus", "TRAM": "tram", "SUBWAY": "metro", "METRO": "metro",
           "FERRY": "pont", "ODM": "belbus", "RAIL": "trein", "HIGHSPEED_RAIL": "trein",
           "LONG_DISTANCE": "trein", "NIGHT_RAIL": "trein", "REGIONAL_FAST_RAIL": "trein",
           "REGIONAL_RAIL": "trein", "SUBURBAN": "trein"}

_lock = threading.Lock()
_ov_lock = threading.Lock()
_route_lock = threading.Lock()  # routes op aanvraag (kaart): nooit twee tegelijk
_last_request = 0.0


def station_for(city: str | None) -> str | None:
    slug = _slug(city)
    return _extra_cities().get(slug) or CITY_STATION.get(slug)


def bike_route(lat: float, lon: float, station: str) -> tuple[int, float, list]:
    """(minuten, km, [[lat, lon], …]) per fiets naar het station."""
    _, slat, slon = STATIONS[station]
    url = BIKE_URL.format(lat1=lat, lon1=lon, lat2=slat, lon2=slon)
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=20) as resp:
        data = json.loads(resp.read().decode())
    if data.get("code") != "Ok" or not data.get("routes"):
        raise ValueError(f"geen route: {data.get('code')}")
    route = data["routes"][0]
    coords = [[round(y, 5), round(x, 5)] for x, y in route.get("geometry", {}).get("coordinates", [])]
    return max(1, round(route["duration"] / 60)), round(route["distance"] / 1000, 1), coords


def _store(lid: str, minutes: int, km: float, station: str, coords: list | None) -> None:
    with db.tx() as c:
        c.execute("UPDATE listings SET bike_min = ?, bike_km = ?, travel_to = ?, travel_checked = ?, "
                  "bike_route = ? WHERE id = ?",
                  (minutes, km, station, db.now(), json.dumps(coords) if coords else None, lid))


def route_for(lid: str, route=bike_route) -> dict | None:
    """Fietsroute voor de kaart. Uit de opslag, of één keer ophalen en bewaren."""
    global _last_request
    row = db.query_one("SELECT city, lat, lon, bike_route, travel_to FROM listings WHERE id = ?", (lid,))
    if not row or row["lat"] is None:
        return None
    station = row["travel_to"] or station_for(row["city"])
    if station is None:
        return None
    coords = json.loads(row["bike_route"]) if row["bike_route"] else None
    if not coords:
        with _route_lock:  # hooguit 1 verzoek per seconde naar de routeplanner
            wait = _last_request + 1.1 - time.monotonic()
            if wait > 0:
                time.sleep(wait)
            _last_request = time.monotonic()
            minutes, km, coords = route(row["lat"], row["lon"], station)
        _store(lid, minutes, km, station, coords)
    name, slat, slon = STATIONS[station]
    return {"coords": coords, "station": name, "station_lat": slat, "station_lon": slon}


def compute_pending(limit: int = 300, pause: float = PAUSE, route=bike_route) -> int:
    """Fietstijd berekenen voor woningen die er nog geen hebben. Geeft het aantal berekend."""
    if not _lock.acquire(blocking=False):
        return 0
    done = 0
    try:
        rows = db.query(
            "SELECT id, city, lat, lon FROM listings WHERE lat IS NOT NULL AND lon IS NOT NULL "
            "AND travel_checked IS NULL AND hidden = 0 ORDER BY active DESC, first_seen DESC LIMIT ?",
            (limit,))
        for i, r in enumerate(rows):
            station = station_for(r["city"])
            if station is None:  # andere plaats: niets te berekenen
                with db.tx() as c:
                    c.execute("UPDATE listings SET travel_checked = ? WHERE id = ?", (db.now(), r["id"]))
                continue
            if done:
                time.sleep(pause)
            try:
                result = route(r["lat"], r["lon"], station)
            except Exception as exc:  # netwerk of geen route: volgende keer opnieuw
                log.warning("Fietsroute voor %s mislukt: %s", r["id"], type(exc).__name__)
                if isinstance(exc, urllib.error.HTTPError) and exc.code == 429:
                    break  # te veel verzoeken: stoppen en later verder
                continue
            minutes, km = result[0], result[1]
            _store(r["id"], minutes, km, station, result[2] if len(result) > 2 else None)
            done += 1
        if done:
            log.info("Fietstijd berekend voor %d woning(en)", done)
    finally:
        _lock.release()
    return done


def ov_contact() -> str:
    return os.getenv("TRANSITOUS_CONTACT", "").strip()


def commute_time(now: datetime | None = None) -> str:
    """Eerstvolgende dinsdag 08:00 (een gewone werkdag in de spits), minstens morgen."""
    tz = ZoneInfo("Europe/Amsterdam")
    day = (now or datetime.now(tz)).astimezone(tz).date() + timedelta(days=1)
    while day.weekday() != 1:
        day += timedelta(days=1)
    return datetime(day.year, day.month, day.day, 8, 0, tzinfo=tz).isoformat()


def ov_route(lat: float, lon: float, station: str) -> tuple[int, str]:
    """(minuten, omschrijving) deur tot deur met het OV, of lopend als dat sneller is."""
    _, slat, slon = STATIONS[station]
    query = urllib.parse.urlencode({
        "fromPlace": f"{lat},{lon}", "toPlace": f"{slat},{slon}", "time": commute_time(),
        "detailedLegs": "false", "detailedTransfers": "false"})
    req = urllib.request.Request(f"{OV_URL}?{query}", headers={
        "User-Agent": f"Huizenzoeker/1.0 (+{ov_contact()})", "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=30) as resp:
        data = json.loads(resp.read().decode())
    best = None
    for it in data.get("itineraries") or []:
        modes = [MODE_NL[leg["mode"]] for leg in it.get("legs", []) if leg.get("mode") in MODE_NL]
        if modes and (best is None or it["duration"] < best[0]):
            best = (it["duration"], list(dict.fromkeys(modes)), it.get("transfers", 0))
    walk = min((it["duration"] for it in data.get("direct") or [] if it.get("duration")), default=None)
    if best is None and walk is None:
        raise ValueError("geen verbinding gevonden")
    if best is None or (walk is not None and walk <= best[0]):
        return max(1, round(walk / 60)), "lopend"
    seconds, modes, transfers = best
    change = "direct" if not transfers else f"{transfers}× overstappen"
    return max(1, round(seconds / 60)), f"{' + '.join(modes)} · {change}"


def compute_ov_pending(limit: int = 150, pause: float = OV_PAUSE, route=ov_route) -> int:
    """OV-tijd berekenen voor woningen die er nog geen hebben."""
    if route is ov_route and not ov_contact():
        return 0  # Transitous vraagt contactgegevens; zonder TRANSITOUS_CONTACT niets ophalen
    if not _ov_lock.acquire(blocking=False):
        return 0
    done = 0
    try:
        rows = db.query(
            "SELECT id, city, lat, lon FROM listings WHERE lat IS NOT NULL AND lon IS NOT NULL "
            "AND ov_checked IS NULL AND active = 1 AND hidden = 0 ORDER BY first_seen DESC LIMIT ?", (limit,))
        for r in rows:
            station = station_for(r["city"])
            if station is None:
                with db.tx() as c:
                    c.execute("UPDATE listings SET ov_checked = ? WHERE id = ?", (db.now(), r["id"]))
                continue
            if done:
                time.sleep(pause)
            try:
                minutes, info = route(r["lat"], r["lon"], station)
            except Exception as exc:
                log.warning("OV-route voor %s mislukt: %s", r["id"], type(exc).__name__)
                if isinstance(exc, urllib.error.HTTPError) and exc.code in (403, 429):
                    break  # Transitous wil even niet: later verder
                continue
            with db.tx() as c:
                c.execute("UPDATE listings SET ov_min = ?, ov_info = ?, travel_to = COALESCE(travel_to, ?), "
                          "ov_checked = ? WHERE id = ?", (minutes, info, station, db.now(), r["id"]))
            done += 1
        if done:
            log.info("OV-tijd berekend voor %d woning(en)", done)
    finally:
        _ov_lock.release()
    return done


def ov_text(ov_min: int | None, info: str | None, station: str | None) -> str | None:
    """'🚆 18 min met OV naar Utrecht Centraal (bus · direct)'"""
    if ov_min is None or station not in STATIONS:
        return None
    if info == "lopend":
        return f"🚶 {ov_min} min lopen naar {STATIONS[station][0]} (sneller dan OV)"
    return f"🚆 {ov_min} min met OV naar {STATIONS[station][0]}" + (f" ({info})" if info else "")


def in_background() -> None:
    if os.getenv("DISABLE_SCHEDULER"):
        return
    threading.Thread(target=compute_pending, name="fietstijd", daemon=True).start()


def text(bike_min: int | None, bike_km: float | None, station: str | None) -> str | None:
    """'🚲 12 min naar Utrecht Centraal (3,4 km)'"""
    if bike_min is None or station not in STATIONS:
        return None
    km = f" ({bike_km:.1f} km)".replace(".", ",") if bike_km is not None else ""
    return f"🚲 {bike_min} min naar {STATIONS[station][0]}{km}"


def _example_listing():
    for row in db.query("SELECT title, city, lat, lon FROM listings WHERE lat IS NOT NULL AND active = 1"):
        if station_for(row["city"]):
            return row
    sys.exit("Geen woning met coördinaten in een plaats met een station gevonden.")


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    if sys.argv[1:2] == ["ov"]:  # docker exec huizenzoeker python -m app.travel ov
        if not ov_contact():
            sys.exit("Zet eerst TRANSITOUS_CONTACT in .env (zie uitleg) en herstart de container.")
        row = _example_listing()
        st = station_for(row["city"])
        print("Woning:", row["title"], row["city"], "· vertrek", commute_time())
        print(ov_text(*ov_route(row["lat"], row["lon"], st), st))
        sys.exit(0)
    if len(sys.argv) == 3:
        lat, lon = float(sys.argv[1]), float(sys.argv[2])
    else:
        row = _example_listing()
        print("Woning:", row["title"], row["city"])
        lat, lon = row["lat"], row["lon"]
    st = station_for(row["city"]) if len(sys.argv) != 3 else "UT"
    minutes, km, coords = bike_route(lat, lon, st)
    print(text(minutes, km, st), f"· route met {len(coords)} punten")
