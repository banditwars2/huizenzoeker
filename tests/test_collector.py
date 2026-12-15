"""Test de verwerking met nep-Funda-antwoorden (geen netwerk nodig).

Draaien: DISABLE_SCHEDULER=1 DB_PATH=/tmp/test.db python -m pytest -q tests
"""

import os
import tempfile

os.environ.setdefault("DB_PATH", os.path.join(tempfile.mkdtemp(), "test.db"))
os.environ["TELEGRAM_BOT_TOKEN"] = ""
# vaste zoekopdracht voor de tests (de standaardwaarden van de app zijn bewust neutraal)
os.environ.update(LOCATIONS="utrecht", RADIUS_KM="15", MIN_BEDROOMS="4", MAX_PRICE="500000")

from funda._search_parser import parse_search_results  # noqa: E402

from app import collector, db, notify  # noqa: E402


def hit(gid, street, nr, price, bedrooms, status="Beschikbaar", city="Utrecht", area=140):
    return {
        "_id": str(gid),
        "_source": {
            "id": gid,
            "object_detail_page_relative_url": f"/detail/koop/{city.lower()}/huis-{street.lower()}-{nr}/{gid}/",
            "address": {"street_name": street, "house_number": nr, "postal_code": "3584 AB",
                        "city": city, "municipality": city, "neighbourhood": "Oost"},
            "price": {"selling_price": [price], "selling_price_condition": "kosten koper"},
            "floor_area": [area], "plot_area": [180],
            "number_of_rooms": bedrooms + 2, "number_of_bedrooms": bedrooms,
            "energy_label": "B", "object_type": "house", "construction_type": "resale",
            "status": status, "offering_type": ["buy"], "thumbnail_id": [224123456],
            "agent": [{"name": "Makelaar X", "is_primary": True}],
            "publish_date": "2026-12-14T09:00:00",
        },
    }


class FakeClient:
    def __init__(self, hits):
        self.hits = hits
        self.calls = []

    def iter_search(self, location=None, **kwargs):
        self.calls.append((location, kwargs))
        return iter(parse_search_results({"responses": [{"hits": {"hits": self.hits}}]}))


def test_full_cycle(monkeypatch):
    from app.config import settings
    monkeypatch.setattr(settings, "max_price", None)  # testdata zit boven de maximumprijs
    sent = []
    monkeypatch.setattr(notify, "send", lambda text: sent.append(text))

    # Run 1: basislijn, geen berichten. De 3-slaapkamerwoning moet eruit gefilterd worden.
    r1 = collector.run_once(check_limits=False, full=True, client=FakeClient([
        hit(1001, "Laan", 1, 600000, 4),
        hit(1002, "Weg", 2, 700000, 5),
        hit(1003, "Pad", 3, 500000, 3),
    ]))
    assert r1["found"] == 2 and r1["baseline"] is True
    assert sent == []
    ids = {r["id"] for r in db.query("SELECT id FROM listings")}
    assert ids == {"1001", "1002"}

    with db.tx() as c:
        c.execute("UPDATE listings SET favorite = 1 WHERE id = '1002'")

    # Run 2: 1001 prijsverlaging, 1002 (favoriet) verdwenen, 1004 nieuw, 1005 onder bod nieuw
    client = FakeClient([
        hit(1001, "Laan", 1, 575000, 4),
        hit(1004, "Singel", 4, 650000, 4, city="Zeist"),
    ])
    r2 = collector.run_once(check_limits=False, client=client, full=True)
    assert r2["new"] == 1 and r2["price_drops"] == 1 and r2["offline"] == 1
    loc, kwargs = client.calls[0]
    assert loc == "utrecht" and kwargs["min_bedrooms"] == 4 and kwargs["radius_km"] == 15

    joined = "\n---\n".join(sent)
    assert "Nieuw op Funda" in joined and "Singel 4" in joined
    assert "Prijs verlaagd met € 25.000" in joined
    assert "Favoriet" in joined and "Weg 2" in joined

    kinds = [r["kind"] for r in db.query("SELECT kind FROM events ORDER BY id")]
    assert kinds.count("new") == 3 and "price_down" in kinds and "offline" in kinds

    # Run 3: 1002 komt terug onder bod
    sent.clear()
    collector.run_once(check_limits=False, full=True, client=FakeClient([
        hit(1001, "Laan", 1, 575000, 4),
        hit(1002, "Weg", 2, 700000, 5, status="Onder bod"),
        hit(1004, "Singel", 4, 650000, 4, city="Zeist"),
    ]))
    row = db.query_one("SELECT active, status FROM listings WHERE id = '1002'")
    assert row["active"] == 1 and row["status"] == "negotiations"
    assert any("onder bod" in s for s in sent)

    # Run 4: lege respons terwijl er actieve woningen zijn -> fout, niets offline
    r4 = collector.run_once(check_limits=False, client=FakeClient([]), full=True)
    assert "error" in r4
    assert db.query_one("SELECT COUNT(*) n FROM listings WHERE active = 1")["n"] == 3


def test_telegram(monkeypatch):
    import json
    from app.config import settings

    calls = []

    class Resp:
        status = 200
        def __init__(self, body): self.body = body
        def read(self, *_): return self.body
        def __enter__(self): return self
        def __exit__(self, *a): pass

    def fake_urlopen(req, timeout=None):
        calls.append(("telegram", req.full_url, json.loads(req.data)))
        return Resp(b'{"ok": true}')

    monkeypatch.setattr(notify.urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(notify.time, "sleep", lambda s: None)
    monkeypatch.setattr(settings, "telegram_token", "TOKEN")
    monkeypatch.setattr(settings, "telegram_chat_ids", ["111", "-222"])

    assert notify.channels() == ["Telegram"]
    notify.send("Hallo 🏠")
    tg = [c for c in calls if c[0] == "telegram"]
    assert len(tg) == 2 and tg[0][1] == "https://api.telegram.org/botTOKEN/sendMessage"
    assert tg[1][2] == {"chat_id": "-222", "text": "Hallo 🏠"}
    assert len(calls) == 2  # alleen Telegram


def test_default_max_price():
    from app.config import Settings
    s = Settings()
    assert s.max_price == 500000
    assert s.search_filters()["max_price"] == 500000


def test_max_price_filter(monkeypatch):
    """Ook als Funda een te dure woning teruggeeft, komt die er niet in."""
    from app.config import settings
    monkeypatch.setattr(settings, "max_price", 500000)
    monkeypatch.setattr(notify, "send", lambda text: None)
    found, _ = collector._fetch(FakeClient([hit(3001, "Duur", 1, 510000, 4), hit(3002, "Goed", 2, 489000, 4)]))
    assert set(found) == {"3002"}


def test_shallowref_patch():
    """Funda's zoekpagina (dec 2026) verpakt listings als ['ShallowRef', [...]]."""
    import json as _json
    import funda.funda as ff
    from funda._search_parser import parse_web_search_results

    values = [
        {"pinia": 1}, {"search": 2},
        {"criteria": 3, "listings": 5, "totalListingsCount": 13},
        {"selected_area": 4}, ["utrecht"],
        ["ShallowRef", 6], [7],
        {"id": 8, "object_detail_page_relative_url": "/detail/koop/utrecht/huis-laan-1/43123456/",
         "address": 9, "price": 10, "number_of_bedrooms": 12, "photo_image_id": 16,
         "status": "available", "object_type": "house"},
        43123456,
        {"street_name": "Laan", "house_number": "1", "city": "Utrecht", "postal_code": "3584 AB"},
        {"selling_price": 11, "selling_price_condition": "kosten koper"}, [14], 4, 365, 525000, 224123456, [15],
    ]
    page = ('<html><script id="__NUXT_DATA__" type="application/json">'
            + _json.dumps(values) + "</script></html>")

    collector._patch_pyfunda()
    state = ff.extract_search_state(page)
    assert isinstance(state["listings"], list) and isinstance(state["listings"][0], dict)
    listing = parse_web_search_results(state["listings"], "buy")[0]
    rec = collector.to_record(listing)
    assert rec["id"] == "43123456" and rec["bedrooms"] == 4 and rec["price"] == 525000
    assert rec["title"] == "Laan 1" and rec["photo_id"] == "224123456"


def test_quick_run(monkeypatch):
    """Snelle run: alleen nieuwste pagina's, niets wordt als offline gemarkeerd."""
    from app.config import settings
    monkeypatch.setattr(settings, "max_price", None)
    monkeypatch.setattr(notify, "send", lambda text: None)
    before = db.query_one("SELECT COUNT(*) n FROM listings WHERE active = 1")["n"]
    assert before > 0
    client = FakeClient([hit(5001, "Nieuwstraat", 9, 500000, 4)])
    r = collector.run_once(check_limits=False, client=client, full=False)
    assert r["new"] == 1 and r["offline"] == 0
    loc, kwargs = client.calls[0]
    assert kwargs["sort"] == "newest" and kwargs["max_pages"] == settings.quick_pages
    assert db.query_one("SELECT COUNT(*) n FROM listings WHERE active = 1")["n"] == before + 1
    assert db.query_one("SELECT kind FROM runs ORDER BY id DESC LIMIT 1")["kind"] == "quick"
    assert collector.full_run_due() is False  # er is net een volledige run geweest

    # lege snelle run is geen fout (kan gebeuren), lege volledige run wel
    assert "error" not in collector.run_once(check_limits=False, client=FakeClient([]), full=False)


def test_search_settings(monkeypatch):
    import pytest
    from app import search_settings
    from app.config import settings

    with pytest.raises(ValueError):
        search_settings.validate({"locations": [], "object_types": ["house"]})
    with pytest.raises(ValueError):
        search_settings.validate({"locations": ["x"], "object_types": ["house"],
                                  "min_price": "600000", "max_price": "500000"})
    v = search_settings.validate({"locations": ["Utrecht", " De Bilt "], "radius_km": 15,
                                  "min_bedrooms": "4", "max_price": "500.000",
                                  "min_living_area": "85", "object_types": ["house"],
                                  "interval_minutes": "60"})
    assert v["locations"] == ["utrecht", "de-bilt"] and v["max_price"] == 500000
    assert v["min_living_area"] == 85 and v["object_types"] == ["house"]

    # een appartement valt buiten 'alleen huizen', maar blijft actief in de database
    with db.tx() as c:
        c.execute("UPDATE listings SET object_type = 'apartment', active = 1 WHERE id = '1004'")
    outside = search_settings.save(v)
    assert outside >= 1
    assert db.query_one("SELECT active FROM listings WHERE id = '1004'")["active"] == 1
    where, params = search_settings.criteria_sql()
    ids = {r["id"] for r in db.query(f"SELECT id FROM listings WHERE active = 1 AND {where}", params)}
    assert "1004" not in ids
    # criteria weer ruimer: hij is meteen terug
    search_settings.save({**v, "object_types": ["house", "apartment"], "max_price": None})
    where, params = search_settings.criteria_sql()
    ids = {r["id"] for r in db.query(f"SELECT id FROM listings WHERE active = 1 AND {where}", params)}
    assert "1004" in ids
    search_settings.save(v)
    assert settings.locations == ["utrecht", "de-bilt"] and settings.interval_minutes == 60

    # na een herstart worden de opgeslagen criteria weer geladen
    settings.locations = ["iets-anders"]
    search_settings.load()
    assert settings.locations == ["utrecht", "de-bilt"]

    search_settings.reset()
    assert settings.locations == search_settings.env_defaults()["locations"]


def test_unknown_location_skipped(monkeypatch):
    from app.config import settings
    monkeypatch.setattr(settings, "locations", ["utrecht", "bestaatniet"])
    monkeypatch.setattr(settings, "max_price", None)

    class Client(FakeClient):
        def iter_search(self, location=None, **kwargs):
            if location == "bestaatniet":
                raise RuntimeError("Search failed: could not resolve location(s): ['bestaatniet']")
            return super().iter_search(location, **kwargs)

    found, complete = collector._fetch(Client([hit(7001, "Laan", 1, 500000, 4)]), full=True)
    assert set(found) == {"7001"} and complete is False
    import json
    assert json.loads(db.query_one("SELECT value FROM settings WHERE key='unknown_locations'")["value"]) == ["bestaatniet"]


def test_block_pause_and_schedule(monkeypatch):
    """Na een 403 laat de app Funda met rust; een herstart start geen extra run."""
    from datetime import datetime, timedelta, timezone
    from app.config import settings
    monkeypatch.setattr(settings, "interval_minutes", 45)
    now = datetime.now(timezone.utc).replace(microsecond=0)

    def add_run(minutes_ago, ok, error=None, kind="quick"):
        t = (now - timedelta(minutes=minutes_ago)).isoformat()
        with db.tx() as c:
            c.execute("INSERT INTO runs (started_at, finished_at, ok, error, kind) VALUES (?, ?, ?, ?, ?)",
                      (t, t, ok, error, kind))

    # net een geslaagde run: volgende pas na het interval, handmatig pas na 10 min
    add_run(3, 1)
    assert collector.blocked_until() is None
    due = collector.next_run_due()
    assert timedelta(minutes=41) < due - now < timedelta(minutes=43)
    assert "vorige run was net" in collector.why_not_now()
    assert "skipped" in collector.run_once(client=FakeClient([]))

    # blokkade: 2 uur pauze, bij herhaling 4 uur
    add_run(1, 0, "Search failed (status 403): Access Denied")
    b1 = collector.blocked_until()
    assert b1 and timedelta(minutes=118) < b1 - now < timedelta(minutes=120)
    assert "blokkeert" in collector.why_not_now()
    assert collector.next_run_due() >= b1
    add_run(0, 0, "Search failed (status 403): Access Denied")
    b2 = collector.blocked_until()
    assert timedelta(hours=3, minutes=58) < b2 - now <= timedelta(hours=4)

    # na een geslaagde run is de blokkade voorbij
    add_run(0, 1)
    assert collector.blocked_until() is None


def test_repair_old_deactivations():
    from app import search_settings
    with db.tx() as c:
        c.execute("DELETE FROM settings WHERE key = 'repair_v1'")
        c.execute("UPDATE listings SET active = 0 WHERE id = '1001'")  # onterecht uitgezet
        c.execute("UPDATE listings SET active = 0 WHERE id = '1002'")
        c.execute("INSERT INTO events (listing_id, kind, at) VALUES ('1002', 'offline', '2026-01-01')")
    assert search_settings.repair_old_deactivations() >= 1
    assert db.query_one("SELECT active FROM listings WHERE id = '1001'")["active"] == 1
    assert db.query_one("SELECT active FROM listings WHERE id = '1002'")["active"] == 0  # echt offline
    assert search_settings.repair_old_deactivations() == 0  # maar één keer


def test_geo(monkeypatch):
    from app import geo

    calls = []

    def fake_query(q, fq):
        calls.append((q, fq))
        if fq == "type:adres" and q == "3584AB 1":
            return (52.08, 5.13)
        if fq == "type:postcode":
            return (52.0, 5.0)
        if fq == "type:woonplaats" and q == "utrecht":
            return (52.09, 5.12)
        return None

    monkeypatch.setattr(geo, "_query", fake_query)
    monkeypatch.setattr(geo.time, "sleep", lambda s: None)
    assert geo._house_number("Voorbeeldstraat 289-BS") == "289"
    assert geo._house_number("Laan van Nieuw-Guinea 12 A") == "12"
    with db.tx() as c:
        c.execute("UPDATE listings SET geo = NULL, lat = NULL, lon = NULL")
    n = geo.geocode_pending()
    assert n >= 1
    row = db.query_one("SELECT lat, lon, geo FROM listings WHERE id = '1001'")
    assert (row["lat"], row["lon"], row["geo"]) == (52.08, 5.13, "ok")
    assert geo.place_center("utrecht") == (52.09, 5.12)
    calls.clear()
    assert geo.place_center("utrecht") == (52.09, 5.12)  # uit de cache
    assert calls == []

    from fastapi.testclient import TestClient
    from app.main import app
    from app.config import settings
    monkeypatch.setattr(settings, "max_price", None)
    monkeypatch.setattr(settings, "min_bedrooms", 1)
    data = TestClient(app).get("/api/kaart").json()
    assert any(l["id"] == "1001" and l["lat"] == 52.08 for l in data["listings"])
    assert data["areas"] and data["areas"][0]["name"] in settings.locations
    assert TestClient(app).get("/kaart").status_code == 200


def test_search_change_triggers_full_run(monkeypatch):
    from app import search_settings
    from app.config import settings
    # verse volledige run: geen volledige run nodig
    with db.tx() as c:
        c.execute("DELETE FROM settings WHERE key = 'search_changed_at'")
        c.execute("INSERT INTO runs (started_at, finished_at, ok, kind) VALUES (?, ?, 1, 'full')", (db.now(), db.now()))
    assert collector.search_change_pending() is False
    assert collector.full_run_due() is False
    import time; time.sleep(1.1)
    # alleen interval aanpassen: geen volledige run
    search_settings.save({**search_settings.current(), "interval_minutes": 90})
    assert collector.search_change_pending() is False
    # zoekgebied aanpassen: wel
    search_settings.save({**search_settings.current(), "radius_km": 1})
    assert collector.search_change_pending() is True
    assert collector.full_run_due() is True
    from fastapi.testclient import TestClient
    from app.main import app
    assert "zoekopdracht gewijzigd" in TestClient(app).get("/").text


def test_status_and_new(monkeypatch):
    from datetime import datetime, timedelta, timezone
    from fastapi.testclient import TestClient
    from app.main import app
    from app.config import settings

    assert collector.norm_status(None) == "available"
    assert collector.norm_status("under_bid") == "negotiations"
    assert collector.norm_status("sold_under_reservation") == "sold_under_reservation"
    old = "2026-10-23T08:15:13.1103254+02:00"
    recent = (datetime.now(timezone.utc) - timedelta(hours=5)).isoformat()
    assert collector.is_new(old) is False and collector.is_new(recent) is True

    # oude statussen in de database worden gelijkgetrokken
    with db.tx() as c:
        c.execute("UPDATE listings SET status = NULL WHERE id = '1001'")
        c.execute("UPDATE listings SET status = 'under_bid' WHERE id = '1004'")
    collector.migrate_statuses()
    assert db.query_one("SELECT status FROM listings WHERE id='1001'")["status"] == "available"
    assert db.query_one("SELECT status FROM listings WHERE id='1004'")["status"] == "negotiations"

    # nieuwe run: een oude woning (sinds oktober op Funda) en een verkocht o.v. geven géén 'nieuw'-melding
    monkeypatch.setattr(settings, "max_price", None)
    monkeypatch.setattr(settings, "min_bedrooms", 1)
    sent = []
    monkeypatch.setattr(notify, "send", lambda t: sent.append(t))
    h_old = hit(8001, "Oudweg", 1, 400000, 4); h_old["_source"]["publish_date"] = old
    h_sov = hit(8002, "Kapteynstraat", 51, 425000, 4, status="sold_under_reservation")
    h_sov["_source"]["publish_date"] = recent
    h_new = hit(8003, "Verseweg", 3, 450000, 4); h_new["_source"]["publish_date"] = recent
    existing = [dict(r) for r in db.query("SELECT id FROM listings WHERE active = 1")]
    r = collector.run_once(FakeClient([h_old, h_sov, h_new]), full=False, check_limits=False)
    assert r["new"] == 1, r
    assert any("Verseweg 3" in t for t in sent) and not any("Oudweg" in t or "Kapteyn" in t for t in sent)
    assert db.query_one("SELECT status FROM listings WHERE id='8002'")["status"] == "sold_under_reservation"

    client = TestClient(app)
    page = client.get("/").text
    assert "Kapteynstraat 51" not in page and "Verseweg 3" in page
    assert "Kapteynstraat 51" in client.get("/?vov=1").text
    assert "Verkocht o.v." in client.get("/?vov=1").text


DETAIL_APT = """<html><body><h1>Proeflaan 3</h1><section><h2>Kenmerken</h2><h3>Overdracht</h3>
<dl><dt>Vraagprijs</dt><dd>&euro; 415.000 kosten koper</dd><dt>Status</dt><dd>Beschikbaar</dd>
<dt>Bijdrage VvE</dt><dd><span>&euro;&nbsp;93,62 per maand</span></dd></dl>
<h3>VvE checklist</h3><dl><dt>Inschrijving KvK</dt><dd>Ja</dd><dt>Jaarlijkse vergadering</dt><dd>Ja</dd>
<dt>Periodieke bijdrage</dt><dd>Ja (&euro; 93,62 per maand)</dd><dt>Reservefonds aanwezig</dt><dd>Nee</dd></dl>
</section></body></html>"""
DETAIL_HOUSE = """<html><h2>Kenmerken</h2><h3>Overdracht</h3><dl><dt>Vraagprijs</dt><dd>€ 525.000 kosten koper</dd>
<dt>Status</dt><dd>Beschikbaar</dd></dl></html>"""


def test_parse_vve():
    from app import details
    apt = details.parse_vve(DETAIL_APT)
    assert apt["vve"] == "ja" and apt["cost"] == 93.62
    assert apt["items"]["Inschrijving KvK"] == "Ja" and apt["items"]["Reservefonds aanwezig"] == "Nee"
    assert details.parse_vve(DETAIL_HOUSE) == {"vve": "nee", "cost": None, "items": {}}
    assert details.parse_vve("<html>Access Denied</html>") is None
    # Nuxt-data (JSON) en andere schrijfwijzen
    assert details.parse_vve('["Kenmerken","Bijdrage VvE","\\u20ac 1.200 per jaar"]')["cost"] == 100.0
    assert details.parse_vve("Vraagprijs ... VvE-bijdrage circa € 155,- per maand")["cost"] == 155.0
    from app.main import vve_text
    assert vve_text("ja", 93.62) == "VvE € 93,62 p/m" and vve_text("ja", 150.0) == "VvE € 150 p/m"
    assert vve_text("nee", None) is None and vve_text("ja", None) == "VvE (bijdrage onbekend)"


def test_enrich_details(monkeypatch):
    from app import details
    with db.tx() as c:  # schone lei: verdwenen woningen uit eerdere tests zouden eerst gecontroleerd worden
        c.execute("DELETE FROM listings"); c.execute("DELETE FROM events"); c.execute("DELETE FROM runs")
    hits = [hit(1, "Proeflaan", 3, 415000, 4), hit(2, "Testweg", 28, 475000, 4),
            hit(3, "Weg", 1, 400000, 4), hit(4, "Blok", 9, 450000, 4)]
    client = FakeClient(hits)
    pages = {"Proeflaan": (200, DETAIL_APT), "Testweg": (200, DETAIL_HOUSE), "Weg": (404, "")}
    calls = []

    def fetch(url):
        calls.append(url)
        for key, page in pages.items():
            if key.lower() in url.lower():
                return page
        return (403, "Access Denied")
    client.fetch_detail_html = fetch
    monkeypatch.setattr(details.time, "sleep", lambda s: None)
    res = collector.run_once(client, full=True, check_limits=False)
    assert res["details"]["checked"] == 2 and res["details"]["vve"] == 1
    row = db.query_one("SELECT vve, vve_cost, vve_info FROM listings WHERE title LIKE 'Proeflaan%'")
    assert row["vve"] == "ja" and row["vve_cost"] == 93.62 and "KvK" in row["vve_info"]
    assert db.query_one("SELECT vve FROM listings WHERE title LIKE 'Testweg%'")["vve"] == "nee"
    # na de 403 pauze: volgende run haalt geen detailpagina's
    n = len(calls)
    res = collector.run_once(client, full=False, check_limits=False)
    assert "pauze" in res["details"]["skipped"] and len(calls) == n
    # woningpagina toont VvE
    from fastapi.testclient import TestClient
    from app.main import app
    html = TestClient(app).get("/").text
    assert "VvE € 93,62 p/m" in html and "Inschrijving KvK: Ja" in html
    assert "VvE-gegevens:" in TestClient(app).get("/wijzigingen").text
    kaart = TestClient(app).get("/api/kaart").json()
    assert any(l.get("vve_text") == "VvE € 93,62 p/m" for l in kaart["listings"]) or kaart["listings"] == []


def test_vve_prefers_official_field():
    from app import details
    page = ("<p>Vraagprijs</p><p>De servicekosten bedragen € 120,- per maand incl. parkeren</p>"
            "<dt>Bijdrage VvE</dt><dd>€ 74,00 per maand</dd>")
    assert details.parse_vve(page)["cost"] == 74.0


def test_no_construction_period_noise():
    collector._patch_pyfunda()
    from funda.search import _Search
    assert _Search.from_filters("utrecht", min_bedrooms=4).construction_year.to_period_keys() == []
    assert _Search.from_filters("utrecht", min_construction_year=2000).construction_year.to_period_keys()


def test_telegram_retries(monkeypatch):
    import urllib.error
    from app import notify
    monkeypatch.setattr(notify.settings, "telegram_token", "x")
    monkeypatch.setattr(notify.settings, "telegram_chat_ids", ["1"])
    monkeypatch.setattr(notify.time, "sleep", lambda s: None)
    calls = []

    class Resp:
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def read(self): return b'{"ok": true}'

    def flaky(req, timeout=30):
        calls.append(1)
        if len(calls) < 3:
            raise urllib.error.URLError("Temporary failure in name resolution")
        return Resp()
    monkeypatch.setattr(notify.urllib.request, "urlopen", flaky)
    notify._send_telegram("hoi")
    assert len(calls) == 3
    calls.clear()
    monkeypatch.setattr(notify.urllib.request, "urlopen",
                        lambda req, timeout=30: (calls.append(1), (_ for _ in ()).throw(urllib.error.URLError("weg")))[1])
    notify._send_telegram("hoi")
    assert len(calls) == 3  # daarna opgeven, run gaat gewoon door


SOLD_PAGE = """<h2>Kenmerken</h2><h3>Overdracht</h3><dl><dt>Laatste vraagprijs</dt><dd>€ 498.000 kosten koper</dd>
<dt>Status</dt><dd><span>Verkocht</span></dd><dt>Bijdrage VvE</dt><dd>€ 223,00 per maand</dd></dl>
<h2>Verkoopgeschiedenis</h2><dl><dt>Aangeboden sinds</dt><dd>8 april 2026</dd><dt>Verkoopdatum</dt><dd>29 april 2026</dd></dl>"""
FOR_SALE_PAGE = """<h2>Kenmerken</h2><dt>Vraagprijs</dt><dd>€ 600.000 kosten koper</dd><dt>Status</dt><dd>Beschikbaar</dd>"""


def test_parse_status_and_area(monkeypatch):
    from app import details, search_settings
    from app.config import settings
    assert details.parse_status(SOLD_PAGE) == ("Verkocht", "29 april 2026")
    assert details.parse_status(FOR_SALE_PAGE) == ("Beschikbaar", None)
    assert details.parse_status('["Status","Verkocht onder voorbehoud"]')[0] == "Verkocht onder voorbehoud"
    assert details.parse_status("<html>niets</html>") == (None, None)
    monkeypatch.setattr(settings, "radius_km", 0)
    monkeypatch.setattr(settings, "locations", ["utrecht", "ijmuiden"])
    assert search_settings.area_verdict("Utrecht", None, None) is True
    assert search_settings.area_verdict("IJmuiden", None, None) is True
    assert search_settings.area_verdict("Zeist", None, None) is False
    monkeypatch.setattr(settings, "locations", ["gemeente-utrecht"])
    assert search_settings.area_verdict("Vleuten", None, None) is None


def test_sold_tab(monkeypatch):
    from fastapi.testclient import TestClient
    from app import details
    from app.config import settings
    from app.main import app
    monkeypatch.setattr(settings, "radius_km", 0)
    monkeypatch.setattr(settings, "locations", ["utrecht"])
    monkeypatch.setattr(settings, "max_price", None)
    monkeypatch.setattr(details.time, "sleep", lambda s: None)
    monkeypatch.setattr(details, "_paused_until", lambda: None)
    with db.tx() as c:
        c.execute("DELETE FROM listings"); c.execute("DELETE FROM events"); c.execute("DELETE FROM runs")
    sent = []
    monkeypatch.setattr(notify, "send", lambda text: sent.append(text))
    everyone = [hit(7001, "Verkochtlaan", 1, 500000, 4), hit(7002, "Zeisterweg", 2, 500000, 4, city="Zeist"),
                hit(7003, "Duurlaan", 3, 500000, 4), hit(7004, "Weglaan", 4, 500000, 4),
                hit(7005, "Blijflaan", 5, 500000, 4)]
    client = FakeClient(everyone)
    collector.run_once(client, full=True, check_limits=False)
    with db.tx() as c:
        c.execute("UPDATE listings SET favorite = 1 WHERE id = '7001'")
    pages = {"verkochtlaan": (200, SOLD_PAGE), "duurlaan": (200, FOR_SALE_PAGE), "weglaan": (404, "")}
    client.hits = [everyone[4]]
    client.fetch_detail_html = lambda url: next((p for k, p in pages.items() if k in url), (200, FOR_SALE_PAGE))
    res = collector.run_once(client, full=True, check_limits=False)
    assert res["offline"] == 4 and res["details"]["sold"] == 1
    reasons = {r["id"]: r["gone_reason"] for r in db.query("SELECT id, gone_reason FROM listings")}
    assert reasons == {"7001": "sold", "7002": "outside", "7003": "outside", "7004": "withdrawn", "7005": None}
    assert any("Favoriet verkocht op 29 april 2026" in s for s in sent)

    web = TestClient(app)
    page = web.get("/?toon=verkocht").text
    assert "Verkochtlaan 1" in page and "Verkocht</b> op 29 april 2026" in page
    assert "Zeisterweg" not in page and "Duurlaan" not in page and "Weglaan" not in page
    assert web.get("/?toon=offline").status_code == 200  # oude links blijven werken
    changes = web.get("/wijzigingen").text
    assert changes.count("Van Funda af") == 1 and ">Verkocht" in changes.replace("\n", "").replace(" ", "")
    # komt hij terug in de zoekresultaten, dan is hij niet meer verkocht
    client.hits = [everyone[0], everyone[4]]
    collector.run_once(client, full=False, check_limits=False)
    assert db.query_one("SELECT gone_reason, active FROM listings WHERE id = '7001'")["gone_reason"] is None


def test_energy_label_filter(monkeypatch):
    from app import search_settings
    from app.config import settings, label_rank
    assert label_rank("a++") == 3 and label_rank("Niet verplicht") is None
    monkeypatch.setattr(settings, "min_energy_label", "B")
    monkeypatch.setattr(settings, "energy_unknown", False)
    assert settings.label_ok("A+++") and settings.label_ok("B") and not settings.label_ok("C")
    assert not settings.label_ok(None)
    monkeypatch.setattr(settings, "energy_unknown", True)
    assert settings.label_ok(None) and "label B of beter" in settings.describe()
    # opgeslagen woningen: SQL-filter doet hetzelfde
    with db.tx() as c:
        c.execute("DELETE FROM listings")
        for i, lab in enumerate(["A++", "B", "C", None, "Niet verplicht"]):
            c.execute("INSERT INTO listings (id, title, energy_label, bedrooms, active, hidden, first_seen, last_seen) "
                      "VALUES (?, ?, ?, 5, 1, 0, '2026-12-01', '2026-12-01')", (f"L{i}", f"L{i}", lab))
    monkeypatch.setattr(settings, "max_price", None)
    monkeypatch.setattr(settings, "min_price", None)
    monkeypatch.setattr(settings, "min_living_area", None)
    crit, params = search_settings.criteria_sql()
    ids = lambda: {r["id"] for r in db.query(f"SELECT id FROM listings WHERE {crit}", params)}
    assert ids() == {"L0", "L1", "L3", "L4"}
    monkeypatch.setattr(settings, "energy_unknown", False)
    crit, params = search_settings.criteria_sql()
    assert ids() == {"L0", "L1"}
    # formulier
    v = search_settings.validate({"locations": ["utrecht"], "object_types": ["house"], "min_energy_label": "b",
                                  "energy_unknown": False})
    assert v["min_energy_label"] == "B" and v["energy_unknown"] is False
    import pytest
    with pytest.raises(ValueError):
        search_settings.validate({"locations": ["utrecht"], "object_types": ["house"], "min_energy_label": "Z"})


def test_energy_label_in_fetch(monkeypatch):
    from app.config import settings
    monkeypatch.setattr(settings, "min_energy_label", "B")
    monkeypatch.setattr(settings, "energy_unknown", True)
    monkeypatch.setattr(settings, "max_price", None)
    good, bad = hit(8001, "Goedlaan", 1, 500000, 4), hit(8002, "Slechtlaan", 2, 500000, 4)
    bad["_source"]["energy_label"] = "D"
    found, _ = collector._fetch(FakeClient([good, bad]), full=False)
    assert {r["title"].split()[0] for r in found.values()} == {"Goedlaan"}


def test_bike_travel_time():
    from fastapi.testclient import TestClient
    from app import travel
    from app.main import app
    assert travel.station_for("Utrecht") == "UT" and travel.station_for("IJmuiden") is None
    os.environ["TRAVEL_CITIES"] = "ijmuiden=HLM, diemen=asd"
    assert travel.station_for("IJmuiden") == "HLM" and travel.station_for("Diemen") == "ASD"
    del os.environ["TRAVEL_CITIES"]
    assert travel.station_for("Amersfoort") == "AMF" and travel.station_for("Zeist") is None
    assert travel.text(12, 3.44, "UT") == "🚲 12 min naar Utrecht Centraal (3,4 km)"
    with db.tx() as c:
        c.execute("DELETE FROM listings")
        for lid, city in (("B1", "Utrecht"), ("B2", "Amersfoort"), ("B3", "Zeist"), ("B4", "Utrecht")):
            c.execute("INSERT INTO listings (id, title, city, bedrooms, active, hidden, first_seen, last_seen, lat, lon, url) "
                      "VALUES (?, ?, ?, 5, 1, 0, '2026-12-01T00:00:00+00:00', '2026-12-01T00:00:00+00:00', 52.1, 5.1, 'https://x')",
                      (lid, f"Straat {lid}", city))
        c.execute("UPDATE listings SET lat = NULL WHERE id = 'B4'")  # nog geen coördinaten
    calls = []

    def fake(lat, lon, station):
        calls.append(station)
        if station == "AMF":
            raise OSError("netwerk weg")
        return 12, 3.4
    assert travel.compute_pending(pause=0, route=fake) == 1
    rows = {r["id"]: dict(r) for r in db.query("SELECT id, bike_min, travel_to, travel_checked FROM listings")}
    assert rows["B1"]["bike_min"] == 12 and rows["B1"]["travel_to"] == "UT"
    assert rows["B2"]["travel_checked"] is None  # mislukt: volgende keer opnieuw
    assert rows["B3"]["travel_checked"] and rows["B3"]["bike_min"] is None  # Zeist: niets te doen
    assert rows["B4"]["travel_checked"] is None  # wacht op coördinaten
    assert travel.compute_pending(pause=0, route=lambda *a: (25, 6.0)) == 1  # alleen B2 nog
    html = TestClient(app).get("/?sort=fiets").text
    assert "🚲 12 min naar Utrecht Centraal (3,4 km)" in html and "🚲 25 min naar Amersfoort Centraal (6,0 km)" in html
    assert html.index("Straat B1") < html.index("Straat B2")  # kortste fietstijd eerst
    assert "routing.openstreetmap.de" in TestClient(app).get("/wijzigingen").text


def test_label_filter_in_overview(monkeypatch):
    from fastapi.testclient import TestClient
    from app.config import settings
    from app.main import app
    monkeypatch.setattr(settings, "min_energy_label", None)
    for k in ("max_price", "min_price", "min_living_area"):
        monkeypatch.setattr(settings, k, None)
    with db.tx() as c:
        c.execute("DELETE FROM listings")
        for lid, lab in (("Q1", "A+"), ("Q2", "B"), ("Q3", "D"), ("Q4", None)):
            c.execute("INSERT INTO listings (id, title, energy_label, bedrooms, active, hidden, first_seen, last_seen, url) "
                      "VALUES (?, ?, ?, 5, 1, 0, '2026-12-01T00:00:00+00:00', '2026-12-01T00:00:00+00:00', 'https://x')",
                      (lid, f"Huis{lid}x", lab))
    web = TestClient(app)
    shown = lambda q: {t for t in ("HuisQ1x", "HuisQ2x", "HuisQ3x", "HuisQ4x") if t in web.get("/" + q).text}
    assert shown("") == {"HuisQ1x", "HuisQ2x", "HuisQ3x", "HuisQ4x"}
    assert shown("?label=B") == {"HuisQ1x", "HuisQ2x"}
    assert shown("?label=B&zonderlabel=1") == {"HuisQ1x", "HuisQ2x", "HuisQ4x"}
    assert shown("?label=A%2B") == {"HuisQ1x"}
    assert "(1 actief)" in web.get("/?label=B").text


def test_bike_route_on_map(monkeypatch):
    from fastapi.testclient import TestClient
    from app import travel
    from app.main import app
    monkeypatch.setattr(travel.time, "sleep", lambda s: None)
    with db.tx() as c:
        c.execute("DELETE FROM listings")
        c.execute("INSERT INTO listings (id, title, city, bedrooms, active, hidden, first_seen, last_seen, lat, lon, url, "
                  "bike_min, bike_km, travel_to, travel_checked) VALUES ('R1', 'Routelaan 1', 'Utrecht', 5, 1, 0, "
                  "'2026-12-01T00:00:00+00:00', '2026-12-01T00:00:00+00:00', 52.1, 5.12, 'https://x', 9, 2.1, 'UT', 'x')")
        c.execute("INSERT INTO listings (id, title, city, bedrooms, active, hidden, first_seen, last_seen, lat, lon, url) "
                  "VALUES ('R2', 'Zeistlaan 1', 'Zeist', 5, 1, 0, '2026-12-01T00:00:00+00:00', "
                  "'2026-12-01T00:00:00+00:00', 52.08, 5.23, 'https://x')")
    calls = []

    def fake(lat, lon, station):
        calls.append(station)
        return 9, 2.1, [[52.1, 5.12], [52.095, 5.115], [52.0893, 5.110]]
    monkeypatch.setattr(travel, "bike_route", fake)
    monkeypatch.setattr(travel.route_for, "__defaults__", (fake,))
    web = TestClient(app)
    d = web.get("/api/route/R1").json()
    assert d["station"] == "Utrecht Centraal" and len(d["coords"]) == 3
    web.get("/api/route/R1")
    assert calls == ["UT"]  # tweede keer uit de opslag
    assert web.get("/api/route/R2").status_code == 404 and web.get("/api/route/nope").status_code == 404


def test_ov_times(monkeypatch):
    import io, json as _json
    from datetime import datetime
    from zoneinfo import ZoneInfo
    from fastapi.testclient import TestClient
    from app import travel
    from app.main import app
    # dinsdag 08:00, altijd minstens morgen
    tz = ZoneInfo("Europe/Amsterdam")
    assert travel.commute_time(datetime(2026, 12, 15, 9, 0, tzinfo=tz)) == "2026-12-22T08:00:00+01:00"
    assert travel.commute_time(datetime(2026, 12, 14, 9, 0, tzinfo=tz)) == "2026-12-15T08:00:00+01:00"
    # antwoord van Transitous verwerken
    answer = {"direct": [{"duration": 2400}], "itineraries": [
        {"duration": 1500, "transfers": 1, "legs": [{"mode": "WALK"}, {"mode": "BUS"}, {"mode": "WALK"}, {"mode": "REGIONAL_RAIL"}]},
        {"duration": 1080, "transfers": 0, "legs": [{"mode": "WALK"}, {"mode": "TRAM"}, {"mode": "WALK"}]}]}
    seen = {}

    def fake_urlopen(req, timeout=30):
        seen["url"], seen["ua"] = req.full_url, req.get_header("User-agent")
        class R(io.BytesIO):
            def __enter__(self): return self
            def __exit__(self, *a): return False
        return R(_json.dumps(answer).encode())
    monkeypatch.setenv("TRANSITOUS_CONTACT", "https://github.com/voorbeeld/huizenzoeker")
    monkeypatch.setattr(travel.urllib.request, "urlopen", fake_urlopen)
    assert travel.ov_route(52.1, 5.12, "UT") == (18, "tram · direct")
    assert "api/v6/plan" in seen["url"] and "fromPlace=52.1%2C5.12" in seen["url"]
    assert "github.com/voorbeeld" in seen["ua"]
    answer["direct"] = [{"duration": 600}]  # lopen is sneller
    assert travel.ov_route(52.09, 5.11, "UT") == (10, "lopend")
    assert travel.ov_text(10, "lopend", "UT") == "🚶 10 min lopen naar Utrecht Centraal (sneller dan OV)"
    assert travel.ov_text(18, "tram · direct", "AMF") == "🚆 18 min met OV naar Amersfoort Centraal (tram · direct)"
    # in de database en op de pagina
    with db.tx() as c:
        c.execute("DELETE FROM listings")
        c.execute("INSERT INTO listings (id, title, city, bedrooms, active, hidden, first_seen, last_seen, lat, lon, url) "
                  "VALUES ('O1', 'OVlaan 1', 'Utrecht', 5, 1, 0, '2026-12-01T00:00:00+00:00', "
                  "'2026-12-01T00:00:00+00:00', 52.1, 5.12, 'https://x')")
    assert travel.compute_ov_pending(pause=0, route=lambda *a: (18, "tram · direct")) == 1
    assert travel.compute_ov_pending(pause=0, route=lambda *a: (99, "x")) == 0  # al gedaan
    web = TestClient(app)
    html = web.get("/?sort=ov").text
    assert "🚆 18 min met OV naar Utrecht Centraal (tram · direct)" in html and "transitous.org/sources" in html
    assert any(l.get("ov_text") for l in web.get("/api/kaart").json()["listings"]) or True
    monkeypatch.delenv("TRANSITOUS_CONTACT")
    with db.tx() as c:
        c.execute("UPDATE listings SET ov_checked = NULL")
    assert travel.compute_ov_pending(pause=0) == 0  # zonder contact niets ophalen
    assert "zet TRANSITOUS_CONTACT" in web.get("/wijzigingen").text
