"""Meldingen via Telegram (bot)."""

from __future__ import annotations

import json
import logging
import time
import urllib.error
import urllib.request

from .config import settings

log = logging.getLogger("huizenzoeker.notify")
RETRY_WAITS = (5, 20)  # seconden wachten voor poging 2 en 3
logging.getLogger("urllib3").setLevel(logging.WARNING)


def euro(value: int | None) -> str:
    if value is None:
        return "prijs op aanvraag"
    return "€ " + f"{value:,}".replace(",", ".")


def channels() -> list[str]:
    return ["Telegram"] if settings.telegram_token and settings.telegram_chat_ids else []


def send(text: str) -> None:
    """Stuurt het bericht naar alle ingestelde Telegram-chats."""
    if not channels():
        log.info("Telegram niet ingesteld; bericht niet verstuurd:\n%s", text)
        return
    _send_telegram(text)


def _send_telegram(text: str) -> None:
    if not (settings.telegram_token and settings.telegram_chat_ids):
        return
    url = f"https://api.telegram.org/bot{settings.telegram_token}/sendMessage"
    for chat_id in settings.telegram_chat_ids:
        data = json.dumps({"chat_id": chat_id, "text": text[:4000]}).encode()
        # bij een netwerkhapering of drukte bij Telegram nog twee keer proberen
        for attempt, wait in enumerate(RETRY_WAITS + (None,), start=1):
            req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"})
            try:
                with urllib.request.urlopen(req, timeout=30) as resp:
                    body = json.loads(resp.read().decode("utf-8", "replace"))
                    if not body.get("ok"):
                        log.warning("Telegram naar %s gaf: %s", chat_id, body)
                if attempt > 1:
                    log.info("Telegram naar %s gelukt bij poging %s", chat_id, attempt)
                break
            except urllib.error.HTTPError as exc:
                # token nooit loggen; alleen de uitleg van Telegram
                detail = exc.read(300).decode("utf-8", "replace")
                if wait is not None and (exc.code == 429 or exc.code >= 500):
                    try:
                        wait = max(wait, int(json.loads(detail)["parameters"]["retry_after"]))
                    except Exception:
                        pass
                    log.info("Telegram naar %s: status %s, nieuwe poging over %s s", chat_id, exc.code, wait)
                    time.sleep(wait)
                    continue
                log.warning("Telegram naar %s mislukt (%s): %s", chat_id, exc.code, detail)
                break
            except Exception as exc:  # URLError, time-out: de URL (met token) zit niet in de reden
                reason = getattr(exc, "reason", None) or type(exc).__name__
                if wait is not None:
                    log.info("Telegram naar %s: %s, nieuwe poging over %s s", chat_id, reason, wait)
                    time.sleep(wait)
                    continue
                log.warning("Telegram naar %s mislukt na %s pogingen: %s", chat_id, attempt, reason)


def _line(row: dict) -> str:
    bits = [euro(row.get("price"))]
    if row.get("bedrooms"):
        bits.append(f"{row['bedrooms']} slpk")
    if row.get("living_area"):
        bits.append(f"{row['living_area']} m²")
    if row.get("energy_label"):
        bits.append(f"label {row['energy_label']}")
    return f"{row.get('title')}, {row.get('city')}\n{' · '.join(bits)}\n{row.get('url') or ''}"


def notify_changes(new: list[dict], price_drops: list[tuple[dict, int]],
                   favorite_changes: list[tuple[dict, str]]) -> None:
    messages: list[str] = []

    if settings.notify_new and new:
        if len(new) <= settings.notify_max_single:
            for row in new:
                messages.append("🏠 Nieuw op Funda\n" + _line(row))
        else:
            head = f"🏠 {len(new)} nieuwe woningen gevonden"
            preview = "\n\n".join(_line(r) for r in new[:3])
            more = f"\n\nAlles bekijken: {settings.public_url}" if settings.public_url else ""
            messages.append(f"{head}\n\n{preview}{more}")

    if settings.notify_price_drop:
        for row, old in price_drops:
            diff = old - (row.get("price") or 0)
            messages.append(
                f"📉 Prijs verlaagd met {euro(diff)} (was {euro(old)})\n" + _line(row)
            )

    if settings.notify_favorite_status:
        for row, change in favorite_changes:
            messages.append(f"⭐ Favoriet: {change}\n" + _line(row))

    for text in messages:
        send(text)
