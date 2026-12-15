# 🏡 Huizenzoeker

Verzamelt koopwoningen van Funda die passen bij je eigen zoekopdracht, houdt prijswijzigingen en status (onder bod / verdwenen) bij en stuurt meldingen
via Telegram. Draait als één container met een SQLite-database.

## Installeren op de NAS

```bash
# map kopiëren naar de NAS, bijvoorbeeld:
cd /pad/naar/huizenzoeker

cp .env.example .env
nano .env                         # zoekgebied, max. prijs, Telegram

mkdir -p data && sudo chown 1000:1000 data   # container draait als uid 1000, niet als root
docker compose up -d --build
docker logs -f huizenzoeker       # eerste run start na ~10 seconden
```

Open daarna `http://<nas-ip>:8090`.

## Wat zit erin

| Pagina | Wat |
|---|---|
| **Woningen** | Kaarten met foto, prijs, €/m², slaapkamers, oppervlak, perceel, energielabel. Filteren op plaats, prijs, m², perceel, type, “geen onder bod”, “laatste 3 dagen”. Sorteren op o.a. €/m². |
| ★ / ✎ / ✕ | Favoriet maken, notitie toevoegen (bijv. bezichtiging), woning verbergen. |
| **Verkocht** | Woningen die echt verkocht zijn (gecontroleerd op hun Funda-pagina), plus verkocht onder voorbehoud. |
| **Kaart** | Alle woningen op de kaart; klik een woning aan voor de fietsroute naar het station. |
| **Zoekopdracht** | Plaatsen, straal, slaapkamers, prijs, m², type en minimaal energielabel instellen. |
| **Wijzigingen** | Tijdlijn: nieuw, prijs omlaag/omhoog, status, offline, terug. Plus de laatste runs. |

**Meldingen** (Telegram) bij: nieuwe woning, prijsverlaging, en statuswijziging van een favoriet
(onder bod / verdwenen). Meer dan `NOTIFY_MAX_SINGLE` nieuwe woningen in één keer → één
samenvatting. De allereerste run is een nulmeting en stuurt niets. Als 3 runs achter elkaar
mislukken krijg je één waarschuwing.

Controleer de instellingen op de pagina **Wijzigingen** met de knop *Testbericht sturen*.

### Telegram instellen

1. Open in Telegram **@BotFather** → `/newbot` → kies een naam. Je krijgt een token.
2. Stuur je nieuwe bot een bericht (bijv. "hoi").
3. Open `https://api.telegram.org/bot<TOKEN>/getUpdates` en zoek `"chat":{"id":…}`.
4. In `.env`: `TELEGRAM_BOT_TOKEN=<token>` en `TELEGRAM_CHAT_IDS=<id>`.

Samen meldingen krijgen? Maak een Telegram-groep, voeg de bot toe, stuur iets in de groep
en gebruik het groeps-id (begint met `-`). Of zet meerdere id's komma-gescheiden.

## Zoekgebied

Stel je zoekgebied in op de pagina **Zoekopdracht** (of met `LOCATIONS` en `RADIUS_KM` in `.env`).
Funda kent alleen een straal van 1, 2, 5, 10, 15, 30 en 50 km; andere waarden worden afgerond.
Met een straal én meerdere plaatsen wordt per plaats een straal-zoekopdracht gedaan en worden
dubbelen samengevoegd.

## Goed om te weten

- **Bron:** [pyfunda](https://github.com/0xMH/pyfunda) praat met de (niet-officiële) API die
  de Funda-app gebruikt. Als Funda daar iets aan verandert, mislukken runs tot er een nieuwe
  pyfunda-versie is: versie ophogen in `requirements.txt` en `docker compose up -d --build`.
- **Rustig aan:** standaard elke 45 minuten (met wat willekeur) en 4 s tussen verzoeken.
  Funda staat gebruik alleen voor persoonlijke doeleinden toe; zet het interval niet veel lager.
- **Slaapkamers:** Funda filtert op het aantal slaapkamers dat de makelaar invult. Woningen
  waar dat veld leeg is, komen niet mee.
- **Offline-detectie** gebeurt alleen als een run volledig was (niet afgekapt door `MAX_PAGES`)
  en er iets gevonden is, zodat een storing niet alles op “verkocht” zet.
- `tls-client` staat vast op 1.0.1: versie 2.x werkt niet met pyfunda 3.1.5.

## Extra gegevens per woning

- **VvE-bijdrage en VvE-checklist** en **verkoopstatus** komen van de Funda-pagina van de woning
  zelf; per run worden er maar een paar opgehaald (`DETAIL_PER_RUN`).
- **Fietstijd en -route** naar het grote station van de eigen stad (andere plaatsen koppel je
  met `TRAVEL_CITIES`): FOSSGIS-routeplanner
  ([routing.openstreetmap.de](https://routing.openstreetmap.de/about.html)), kaartdata ©
  [OpenStreetMap-bijdragers](https://www.openstreetmap.org/copyright).
- **OV-tijd** (deur tot deur, dinsdag 08:00) via [Transitous](https://transitous.org)
  ([databronnen](https://transitous.org/sources/)). Zet `TRANSITOUS_CONTACT` in `.env`
  (link naar deze repo of een e-mailadres); zonder die waarde wordt er geen OV-tijd opgehaald.
- Coördinaten: PDOK Locatieserver.

## Licentie

MIT, zie `LICENSE`. Persoonlijk, niet-commercieel gebruik; houd je aan de voorwaarden van
Funda, Transitous en de FOSSGIS-servers.

## Overig

- Data staat in `./data/huizen.db` (SQLite). Back-up = dat bestand kopiëren.
- JSON: `/api/listings` (zelfde filters als de pagina), `/api/status`, `/healthz`;
  `POST /api/testbericht` stuurt een testmelding.
- Testen zonder netwerk: `DB_PATH=/tmp/t.db python -m pytest -q tests`
