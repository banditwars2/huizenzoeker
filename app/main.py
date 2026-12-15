"""Webinterface + planner."""

from __future__ import annotations

import json
import logging
import os
import random
import threading
import time
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel

from . import collector, db, details, travel
from .collector import STATUS_NL
from .config import ENERGY_LABELS, settings
from . import geo, notify, search_settings
from .notify import euro

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("huizenzoeker")

_stop = threading.Event()
_next_run: datetime | None = None


def _scheduler() -> None:
    """Kijkt elke minuut of er een run mag. Een herstart start dus géén extra run:
    de planner wacht tot het interval na de vorige run om is (en respecteert blokkades)."""
    global _next_run
    _stop.wait(10)  # even wachten tot de webserver draait
    jitter = random.randint(-120, 120)  # beetje willekeur, niet als een klok op Funda kloppen
    while not _stop.is_set():
        try:
            due = collector.next_run_due(jitter)
            _next_run = due
            if datetime.now(timezone.utc) >= due:
                collector.run_once()
                jitter = random.randint(-120, 120)
                continue
        except Exception:
            log.exception("Planner-fout")
        _stop.wait(60)


@asynccontextmanager
async def lifespan(_: FastAPI):
    db.conn()
    collector.migrate_statuses()  # oude statussen (leeg / under_bid) gelijktrekken
    search_settings.load()  # criteria uit de webpagina gaan voor op .env
    if fixed := search_settings.repair_old_deactivations():
        log.info("%d woningen die onterecht op offline stonden teruggezet", fixed)
    try:
        if n := details.classify_gone():
            log.info("%d verdwenen woningen vallen buiten de zoekopdracht (niet onder Verkocht)", n)
    except Exception:
        log.exception("Verdwenen woningen indelen mislukt")
    if not os.getenv("DISABLE_SCHEDULER"):  # handig bij ontwikkelen
        threading.Thread(target=_scheduler, name="scheduler", daemon=True).start()
        geo.geocode_in_background()  # coördinaten voor woningen die ze nog missen
    yield
    _stop.set()


app = FastAPI(title="Huizenzoeker", lifespan=lifespan)
templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))

TYPE_NL = {"house": "huis", "apartment": "appartement"}

SORTS = {
    "nieuw": "COALESCE(published_at, first_seen) DESC",
    "prijs_op": "price IS NULL, price ASC",
    "prijs_af": "price DESC",
    "m2": "living_area DESC",
    "m2prijs": "(price * 1.0 / NULLIF(living_area, 0)) IS NULL, price * 1.0 / NULLIF(living_area, 0) ASC",
    "slpk": "bedrooms DESC, price ASC",
    "fiets": "bike_min IS NULL, bike_min ASC",
    "ov": "ov_min IS NULL, ov_min ASC",
    "perceel": "plot_area DESC",
}


def photo_url(photo_id: str | None) -> str | None:
    if photo_id and str(photo_id).startswith("tiara-media/"):  # nieuw formaat (dec 2026)
        return f"https://cloud.funda.nl/{photo_id}?options=width=720"
    if not photo_id or not str(photo_id).isdigit() or len(str(photo_id)) != 9:
        return None
    p = str(photo_id)
    return f"https://cloud.funda.nl/valentina_media/{p[:3]}/{p[3:6]}/{p[6:]}_720x480.jpg"


def _ago(iso: str | None) -> str:
    if not iso:
        return ""
    then = datetime.fromisoformat(iso)
    secs = (datetime.now(timezone.utc) - then).total_seconds()
    if secs < 3600:
        return f"{int(secs // 60)} min geleden"
    if secs < 86400:
        return f"{int(secs // 3600)} uur geleden"
    return f"{int(secs // 86400)} dagen geleden"


def _local(iso: str | None) -> str:
    if not iso:
        return ""
    from zoneinfo import ZoneInfo
    return datetime.fromisoformat(iso).astimezone(ZoneInfo("Europe/Amsterdam")).strftime("%d-%m %H:%M")


MAANDEN = ["jan", "feb", "mrt", "apr", "mei", "jun", "jul", "aug", "sep", "okt", "nov", "dec"]


def _day(iso: str | None) -> str:
    """'2026-10-23T08:15:13+02:00' -> '23 okt'."""
    if not iso:
        return ""
    try:
        t = collector._ts(iso)
    except ValueError:
        return ""
    return f"{t.day} {MAANDEN[t.month - 1]}"


templates.env.filters["dag"] = _day
templates.env.filters["euro"] = euro
templates.env.filters["ago"] = _ago
templates.env.filters["local"] = _local
templates.env.globals["photo_url"] = photo_url
templates.env.globals["STATUS_NL"] = STATUS_NL
templates.env.globals["TYPE_NL"] = TYPE_NL


def vve_text(vve: str | None, cost: float | None) -> str | None:
    """'VvE € 93,62 p/m', 'VvE (bijdrage onbekend)' of None (geen VvE / nog niet bekeken)."""
    if vve != "ja":
        return None
    if cost is None:
        return "VvE (bijdrage onbekend)"
    whole = abs(cost - round(cost)) < 0.005
    amount = f"{round(cost):,}".replace(",", ".") if whole else f"{cost:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")
    return f"VvE € {amount} p/m"


def _int_param(request: Request, name: str) -> int | None:
    raw = (request.query_params.get(name) or "").replace(".", "").strip()
    return int(raw) if raw.isdigit() else None


def _listings(request: Request) -> tuple[list[dict], dict]:
    qp = request.query_params
    show = qp.get("toon", "actief")
    where, params = [], {}

    if show == "favorieten":
        where.append("favorite = 1")
    elif show == "verborgen":
        where.append("hidden = 1")
    elif show in ("verkocht", "offline"):
        show = "verkocht"
        where.append(SOLD_WHERE)
        crit, crit_params = search_settings.criteria_sql()
        where.append(crit)
        params.update(crit_params)
    elif show == "alles":
        pass
    else:
        show = "actief"
        where.append("active = 1 AND hidden = 0")
        if not qp.get("vov"):  # verkocht onder voorbehoud standaard niet onder 'Te koop'
            where.append(f"COALESCE(status, '') != '{collector.SOLD_UR}'")
        crit, crit_params = search_settings.criteria_sql()  # alleen wat bij de zoekopdracht past
        where.append(crit)
        params.update(crit_params)

    if (v := _int_param(request, "slpk")) is not None:
        where.append("(bedrooms IS NULL OR bedrooms >= :slpk)")
        params["slpk"] = v
    if (v := _int_param(request, "max")) is not None:
        where.append("(price IS NULL OR price <= :max)")
        params["max"] = v
    if (v := _int_param(request, "min")) is not None:
        where.append("price >= :min")
        params["min"] = v
    if (v := _int_param(request, "m2")) is not None:
        where.append("living_area >= :m2")
        params["m2"] = v
    if (v := _int_param(request, "perceel")) is not None:
        where.append("plot_area >= :perceel")
        params["perceel"] = v
    if city := qp.get("plaats"):
        where.append("city = :plaats")
        params["plaats"] = city
    if (t := qp.get("type")) in TYPE_NL:
        where.append("object_type = :type")
        params["type"] = t
    if (lab := (qp.get("label") or "").strip().upper()) in ENERGY_LABELS:  # "B" = B of beter
        allowed = ENERGY_LABELS[:ENERGY_LABELS.index(lab) + 1]
        norm = "UPPER(REPLACE(TRIM(COALESCE(energy_label, '')), ' ', ''))"
        cond = f"{norm} IN ({', '.join(f':fl{i}' for i in range(len(allowed)))})"
        params.update({f"fl{i}": v for i, v in enumerate(allowed)})
        if qp.get("zonderlabel"):  # woningen zonder bekend label (vaak nieuwbouw) toch tonen
            cond = f"({cond} OR {norm} NOT IN ({', '.join(f':fk{i}' for i in range(len(ENERGY_LABELS)))}))"
            params.update({f"fk{i}": v for i, v in enumerate(ENERGY_LABELS)})
        where.append(cond)
    if qp.get("status") == "beschikbaar":
        where.append("status = 'available'")
    if qp.get("nieuw"):
        where.append("COALESCE(published_at, first_seen) >= :since")
        params["since"] = (datetime.now(timezone.utc) - timedelta(days=3)).isoformat()
    if q := (qp.get("q") or "").strip():
        where.append("(title LIKE :q OR postcode LIKE :q OR neighbourhood LIKE :q OR city LIKE :q)")
        params["q"] = f"%{q}%"

    sort = qp.get("sort", "nieuw")
    order = SORTS.get(sort, SORTS["nieuw"])
    sql = (
        "SELECT l.*, "
        " (SELECT price FROM price_history p WHERE p.listing_id = l.id ORDER BY seen_at ASC LIMIT 1) AS first_price "
        "FROM listings l"
        + (" WHERE " + " AND ".join(where) if where else "")
        + f" ORDER BY {order} LIMIT 500"
    )
    rows = [dict(r) for r in db.query(sql, params)]
    for r in rows:
        r["is_new"] = collector.is_new(r["published_at"], r["first_seen"])
        r["price_m2"] = round(r["price"] / r["living_area"]) if r["price"] and r["living_area"] else None
        r["dropped"] = (r["first_price"] - r["price"]) if r["first_price"] and r["price"] and r["first_price"] > r["price"] else 0
        r["vve_text"] = vve_text(r.get("vve"), r.get("vve_cost"))
        r["bike_text"] = travel.text(r.get("bike_min"), r.get("bike_km"), r.get("travel_to"))
        r["ov_text"] = travel.ov_text(r.get("ov_min"), r.get("ov_info"), r.get("travel_to"))
        items = json.loads(r["vve_info"]) if r.get("vve_info") else {}
        r["vve_title"] = " · ".join(f"{k}: {v}" for k, v in items.items()) or None
    if show == "verkocht":
        rows = _in_area(rows)
    filters = {"toon": show, "sort": sort, **{k: qp.get(k, "") for k in
               ("slpk", "max", "min", "m2", "perceel", "plaats", "type", "label", "zonderlabel",
                "status", "nieuw", "vov", "q")}}
    return rows, filters


SOLD_WHERE = (f"hidden = 0 AND ((active = 1 AND COALESCE(status, '') = '{collector.SOLD_UR}') "
              "OR (active = 0 AND gone_reason = 'sold'))")


def _in_area(rows: list[dict]) -> list[dict]:
    """Verkochte woningen alleen tonen als ze in je huidige zoekgebied liggen."""
    return [r for r in rows if search_settings.area_verdict(r.get("city"), r.get("lat"), r.get("lon")) is not False]


def _status() -> dict:
    last = db.query_one("SELECT * FROM runs ORDER BY id DESC LIMIT 1")
    last_ok = db.query_one("SELECT * FROM runs WHERE ok = 1 ORDER BY id DESC LIMIT 1")
    crit, crit_params = search_settings.criteria_sql()
    counts = db.query_one(
        f"SELECT SUM(active = 1 AND hidden = 0 AND COALESCE(status, '') != '{collector.SOLD_UR}' AND {crit}) actief, "
        "SUM(favorite) favorieten, "
        "SUM(hidden) verborgen, COUNT(*) alles FROM listings",
        crit_params,
    )
    counts = {k: (counts[k] or 0) for k in counts.keys()} if counts else {}
    sold = db.query(f"SELECT city, lat, lon FROM listings WHERE {SOLD_WHERE} AND {crit}", crit_params)
    counts["verkocht"] = len(_in_area([dict(r) for r in sold]))
    return {
        "last": dict(last) if last else None,
        "last_ok": dict(last_ok) if last_ok else None,
        "next": _next_run.isoformat() if _next_run else None,
        "blocked_until": (b.isoformat() if (b := collector.blocked_until()) else None),
        "area_pending": collector.search_change_pending(),
        "counts": counts,
        "search": settings.describe(),
        "channels": notify.channels(),
    }


@app.get("/", response_class=HTMLResponse)
def index(request: Request):
    rows, filters = _listings(request)
    cities = [r["city"] for r in db.query(
        "SELECT city, COUNT(*) n FROM listings WHERE active = 1 AND hidden = 0 AND city IS NOT NULL "
        "GROUP BY city ORDER BY n DESC")]
    active_filters = sum(1 for k, v in filters.items() if v and k not in ("toon", "sort"))
    return templates.TemplateResponse(request, "index.html", {
        "rows": rows, "f": filters, "cities": cities, "status": _status(), "page": "woningen",
        "labels": ENERGY_LABELS,
        "active_filters": active_filters,
    })


@app.get("/wijzigingen", response_class=HTMLResponse)
def changes(request: Request):
    events = [dict(r) for r in db.query(
        "SELECT e.*, l.title, l.city, l.url, l.price, l.bedrooms, l.living_area, l.favorite, "
        "l.gone_reason, l.sold_date FROM events e JOIN listings l ON l.id = e.listing_id "
        # 'offline' alleen tonen als bekend is wat er gebeurde (verkocht / van Funda af);
        # woningen die alleen buiten je zoekopdracht vallen zijn geen nieuws
        "WHERE l.hidden = 0 AND (e.kind != 'offline' OR l.gone_reason IN ('sold', 'withdrawn')) "
        "ORDER BY e.id DESC LIMIT 300")]
    runs = [dict(r) for r in db.query("SELECT * FROM runs ORDER BY id DESC LIMIT 15")]
    return templates.TemplateResponse(request, "changes.html", {
        "events": events, "runs": runs, "status": _status(), "page": "wijzigingen",
        "vve": details.progress(), "ov_on": bool(travel.ov_contact()),
    })


@app.get("/kaart", response_class=HTMLResponse)
def map_page(request: Request):
    return templates.TemplateResponse(request, "kaart.html", {"status": _status(), "page": "kaart"})


@app.get("/api/route/{lid}")
def bike_route(lid: str):
    """Fietsroute van een woning naar het centraal station (voor de kaart)."""
    try:
        data = travel.route_for(lid)
    except Exception as exc:
        log.warning("Fietsroute voor %s mislukt: %s", lid, type(exc).__name__)
        raise HTTPException(502, "Route kon niet worden opgehaald")
    if data is None:
        raise HTTPException(404, "Geen route voor deze woning")
    return data


@app.get("/api/kaart")
def map_data():
    crit, params = search_settings.criteria_sql()
    rows = db.query(
        "SELECT id, title, city, neighbourhood, price, bedrooms, living_area, plot_area, energy_label, "
        "status, favorite, url, photo_id, first_seen, published_at, lat, lon, vve, vve_cost, "
        "bike_min, bike_km, travel_to, ov_min, ov_info FROM listings "
        f"WHERE active = 1 AND hidden = 0 AND lat IS NOT NULL AND {crit}", params)
    listings = [{**dict(r), "photo": photo_url(r["photo_id"]),
                 "is_new": collector.is_new(r["published_at"], r["first_seen"]),
                 "price_text": euro(r["price"]), "vve_text": vve_text(r["vve"], r["vve_cost"]),
                 "bike_text": travel.text(r["bike_min"], r["bike_km"], r["travel_to"]),
                 "ov_text": travel.ov_text(r["ov_min"], r["ov_info"], r["travel_to"])} for r in rows]
    pending = db.query_one(f"SELECT COUNT(*) n FROM listings WHERE active = 1 AND hidden = 0 "
                           f"AND geo IS NULL AND {crit}", params)["n"]
    areas = []
    for loc in settings.locations:
        center = geo.place_center(loc)
        if center:
            areas.append({"name": loc, "lat": center[0], "lon": center[1], "radius_km": settings.radius_km or 0})
    return {"listings": listings, "areas": areas, "pending": pending}


@app.get("/zoekopdracht", response_class=HTMLResponse)
def search_page(request: Request):
    return templates.TemplateResponse(request, "zoekopdracht.html", {
        "s": search_settings.current(), "env": search_settings.env_defaults(),
        "radii": search_settings.RADII, "types": search_settings.TYPES, "labels": ENERGY_LABELS,
        "quick_places": settings.quick_places,
        "custom": db.query_one("SELECT 1 FROM settings WHERE key = 'search'") is not None,
        "unknown": _unknown_locations(),
        "status": _status(), "page": "zoekopdracht",
    })


def _unknown_locations() -> list[str]:
    import json
    row = db.query_one("SELECT value FROM settings WHERE key = 'unknown_locations'")
    unknown = json.loads(row["value"]) if row else []
    return [u for u in unknown if u in settings.locations]


class SearchIn(BaseModel):
    locations: list[str]
    radius_km: int | None = None
    min_bedrooms: int | str | None = None
    min_price: int | str | None = None
    max_price: int | str | None = None
    min_living_area: int | str | None = None
    object_types: list[str] = []
    min_energy_label: str | None = None
    energy_unknown: bool = True
    interval_minutes: int | str | None = None
    fetch_now: bool = False


@app.post("/api/zoekopdracht")
def save_search(body: SearchIn):
    try:
        values = search_settings.validate(body.model_dump())
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    outside = search_settings.save(values)
    msg = "Opgeslagen."
    if outside:
        msg += (f" {outside} woning(en) die al bekend waren vallen buiten deze criteria en worden"
                " niet getoond (ze komen terug als je de criteria weer ruimer maakt).")
    if body.fetch_now and (reason := collector.why_not_now()):
        msg += f" Niet meteen opgehaald: {reason}. Dat gebeurt dan vanzelf."
    elif body.fetch_now:
        threading.Thread(target=collector.run_once, kwargs={"full": True}, daemon=True).start()
        msg += " Volledige run gestart; over een paar minuten staan de nieuwe woningen erin."
    else:
        msg += " Nieuwe woningen komen binnen bij de volgende run."
    return {"ok": True, "message": msg, "search": settings.describe()}


@app.post("/api/zoekopdracht/reset")
def reset_search():
    search_settings.reset()
    return {"ok": True, "message": "Terug naar de waarden uit .env."}


@app.get("/api/listings")
def api_listings(request: Request):
    rows, _ = _listings(request)
    return rows


@app.get("/api/listings/{lid}/prijzen")
def api_prices(lid: str):
    return [dict(r) for r in db.query(
        "SELECT price, seen_at FROM price_history WHERE listing_id = ? ORDER BY seen_at", (lid,))]


class Flag(BaseModel):
    value: bool


class Note(BaseModel):
    text: str


def _set(lid: str, column: str, value) -> dict:
    with db.tx() as c:
        cur = c.execute(f"UPDATE listings SET {column} = ? WHERE id = ?", (value, lid))
        if cur.rowcount == 0:
            raise HTTPException(404, "woning niet gevonden")
    return {"ok": True}


@app.post("/api/listings/{lid}/favoriet")
def set_favorite(lid: str, body: Flag):
    return _set(lid, "favorite", int(body.value))


@app.post("/api/listings/{lid}/verberg")
def set_hidden(lid: str, body: Flag):
    return _set(lid, "hidden", int(body.value))


@app.post("/api/listings/{lid}/notitie")
def set_note(lid: str, body: Note):
    return _set(lid, "note", body.text.strip()[:2000] or None)


@app.post("/api/verversen")
def refresh():
    if reason := collector.why_not_now():
        return JSONResponse({"ok": False, "message": reason})
    threading.Thread(target=collector.run_once, daemon=True).start()
    return JSONResponse({"ok": True, "message": "Ophalen gestart, ververs de pagina over een minuut."})


@app.post("/api/testbericht")
def test_message():
    if not notify.channels():
        raise HTTPException(400, "Telegram is niet ingesteld in .env")
    threading.Thread(target=notify.send, args=(
        "✅ Testbericht van de Huizenzoeker. Meldingen komen goed aan.\n" + settings.describe(),),
        daemon=True).start()
    return {"ok": True, "message": "Verstuurd naar " + " en ".join(notify.channels())}


@app.get("/api/status")
def api_status():
    return _status()


@app.get("/healthz")
def healthz():
    last_ok = db.query_one("SELECT finished_at FROM runs WHERE ok = 1 ORDER BY id DESC LIMIT 1")
    if last_ok:
        age = datetime.now(timezone.utc) - datetime.fromisoformat(last_ok["finished_at"])
        if age > timedelta(minutes=settings.interval_minutes * 4 + 30):
            return JSONResponse({"ok": False, "reason": "al lang geen geslaagde run"}, status_code=503)
    return {"ok": True}
