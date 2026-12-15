"""Instellingen, allemaal via environment variables (zie .env.example)."""

from __future__ import annotations

import os
from dataclasses import dataclass, field


def _int(name: str, default: int | None) -> int | None:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    return int(raw.replace(".", "").replace("_", ""))


def _list(name: str, default: str) -> list[str]:
    raw = os.getenv(name, default)
    return [part.strip() for part in raw.split(",") if part.strip()]


def _bool(name: str, default: bool) -> bool:
    raw = os.getenv(name, "").strip().lower()
    if not raw:
        return default
    return raw in {"1", "true", "yes", "ja", "on"}


def nice_word(word: str) -> str:
    """'utrecht' -> 'Utrecht', 'ijmuiden' -> 'IJmuiden' (Nederlandse IJ-hoofdletter)."""
    return "IJ" + word[2:] if word.startswith("ij") else word.capitalize()


# van best naar slechtst; "minimaal B" = alles tot en met B
ENERGY_LABELS = ("A+++++", "A++++", "A+++", "A++", "A+", "A", "B", "C", "D", "E", "F", "G")


def label_rank(label: str | None) -> int | None:
    """Plaats van een energielabel in ENERGY_LABELS (0 = A+++++), None als onbekend."""
    value = (label or "").strip().upper().replace(" ", "")
    return ENERGY_LABELS.index(value) if value in ENERGY_LABELS else None


@dataclass
class Settings:
    # Zoekgebied
    locations: list[str] = field(default_factory=lambda: _list("LOCATIONS", "amsterdam"))
    radius_km: int | None = field(default_factory=lambda: _int("RADIUS_KM", None))

    # Filters
    min_bedrooms: int = field(default_factory=lambda: _int("MIN_BEDROOMS", 1) or 1)
    min_price: int | None = field(default_factory=lambda: _int("MIN_PRICE", None))
    max_price: int | None = field(default_factory=lambda: _int("MAX_PRICE", None))
    min_living_area: int | None = field(default_factory=lambda: _int("MIN_LIVING_AREA", None))
    object_types: list[str] = field(default_factory=lambda: _list("OBJECT_TYPES", "house,apartment"))
    # knoppen "Snel toevoegen" op de pagina Zoekopdracht
    quick_places: list[str] = field(default_factory=lambda: _list(
        "QUICK_PLACES", "Amsterdam,Rotterdam,Den Haag,Utrecht,Eindhoven,Groningen,Tilburg,Almere,"
                        "Breda,Nijmegen,Amersfoort,Arnhem,Haarlem,Zwolle"))
    # Energielabel: leeg = alle labels; "B" = B of beter. Woningen zonder bekend label (vaak
    # nieuwbouw of monumenten) tellen mee zolang ENERGY_UNKNOWN aan staat.
    min_energy_label: str | None = field(default_factory=lambda: (
        os.getenv("MIN_ENERGY_LABEL", "").strip().upper() or None))
    energy_unknown: bool = field(default_factory=lambda: _bool("ENERGY_UNKNOWN", True))

    # Ophalen
    # Snelle run: alleen de nieuwste woningen (eerste pagina's, gesorteerd op datum).
    interval_minutes: int = field(default_factory=lambda: _int("INTERVAL_MINUTES", 45) or 45)
    quick_pages: int = field(default_factory=lambda: _int("QUICK_PAGES", 2) or 2)
    # Volledige run: alle pagina's, één keer per dag rond dit uur (voor status/verkocht).
    full_sync_hour: int = field(default_factory=lambda: _int("FULL_SYNC_HOUR", 4))
    max_pages: int = field(default_factory=lambda: _int("MAX_PAGES", 40) or 40)
    impersonate: str = field(default_factory=lambda: os.getenv("FUNDA_IMPERSONATE", "safari184"))
    request_interval: float = field(default_factory=lambda: float(os.getenv("REQUEST_INTERVAL", "4")))

    # Opslag
    db_path: str = field(default_factory=lambda: os.getenv("DB_PATH", "/data/huizen.db"))

    # Telegram: token van @BotFather + één of meer chat-id's
    telegram_token: str = field(default_factory=lambda: os.getenv("TELEGRAM_BOT_TOKEN", "").strip())
    telegram_chat_ids: list[str] = field(default_factory=lambda: _list("TELEGRAM_CHAT_IDS", ""))
    notify_new: bool = field(default_factory=lambda: _bool("NOTIFY_NEW", True))
    notify_price_drop: bool = field(default_factory=lambda: _bool("NOTIFY_PRICE_DROP", True))
    notify_favorite_status: bool = field(default_factory=lambda: _bool("NOTIFY_FAVORITE_STATUS", True))
    notify_max_single: int = field(default_factory=lambda: _int("NOTIFY_MAX_SINGLE", 5) or 5)
    public_url: str = field(default_factory=lambda: os.getenv("PUBLIC_URL", "").rstrip("/"))

    def search_filters(self) -> dict:
        filters: dict = {"category": "buy", "min_bedrooms": self.min_bedrooms}
        if self.min_price:
            filters["min_price"] = self.min_price
        if self.max_price:
            filters["max_price"] = self.max_price
        if self.min_living_area:
            filters["min_area"] = self.min_living_area
        if self.object_types:
            filters["object_type"] = self.object_types
        return filters

    def describe(self) -> str:
        def nice(slug: str) -> str:
            return " ".join(nice_word(w) for w in slug.split("-"))

        area = ", ".join(nice(loc) for loc in self.locations)
        if self.radius_km:
            area += f" + {self.radius_km} km"
        parts = [area, f"≥ {self.min_bedrooms} slaapkamers"]
        if self.max_price:
            parts.append(f"max € {self.max_price:,}".replace(",", "."))
        if self.min_living_area:
            parts.append(f"≥ {self.min_living_area} m²")
        if self.min_energy_label:
            parts.append(f"label {self.min_energy_label} of beter")
        return " · ".join(parts)

    def label_ok(self, label: str | None) -> bool:
        """Voldoet dit energielabel aan de zoekopdracht?"""
        if not self.min_energy_label or label_rank(self.min_energy_label) is None:
            return True
        rank = label_rank(label)
        if rank is None:
            return self.energy_unknown
        return rank <= label_rank(self.min_energy_label)


settings = Settings()
