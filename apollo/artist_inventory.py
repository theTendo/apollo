"""The private Ampache inventory and country corrections used by Apollo."""

import json
from datetime import date, datetime

from .origin import _COUNTRY_CODES
from .state import get_setting, set_setting
from .tours import tour_cache_key, tour_identity

_COUNTRY_PREFIX = "artist_country:"
_INVENTORY_KEY = "artist_inventory"


def country_overrides(db) -> dict:
    rows = db.execute("SELECT key, value FROM settings WHERE key GLOB ?", (_COUNTRY_PREFIX + "*",))
    return {row["key"].removeprefix(_COUNTRY_PREFIX): json.loads(row["value"]) for row in rows}


def apply_country(row: dict, overrides: dict) -> dict:
    artist_id = row["ampache_id"]
    if artist_id not in overrides:
        return row
    country = overrides[artist_id]
    status = row["status"]
    if status != "excluded":
        if country:
            status = "verified"
        elif status == "verified":
            status = "unknown_country"
    return {
        **row, "country": country, "status": status, "is_spanish": country == "ES" if country else None,
        "origin_source": "manual" if country else None,
    }


def save_inventory(db, rows: list[dict], checked_at: datetime) -> None:
    fields = ("ampache_id", "name", "country", "status", "musicbrainz_id")
    snapshot = {"checked_at": checked_at.isoformat(),
                "artists": [{field: row[field] for field in fields} for row in rows]}
    with db:
        db.execute("BEGIN IMMEDIATE")
        previous = get_setting(db, _INVENTORY_KEY)
        if not previous or snapshot["checked_at"] >= previous["checked_at"]:
            set_setting(db, _INVENTORY_KEY, snapshot)


def set_artist_country(db, artist_id: str, selection: str) -> bool:
    with db:
        db.execute("BEGIN IMMEDIATE")
        snapshot = get_setting(db, _INVENTORY_KEY) or {}
        if not any(row["ampache_id"] == artist_id for row in snapshot.get("artists", [])):
            return False
        key = _COUNTRY_PREFIX + artist_id
        if selection == "auto":
            db.execute("DELETE FROM settings WHERE key = ?", (key,))
        else:
            set_setting(db, key, None if selection == "none" else selection)
    return True


def _tour_status(db, row: dict, base: dict, keys: dict, today: date) -> tuple[str, str | None]:
    if row["status"] == "excluded":
        return "unconfirmed", None
    artist_id = row["ampache_id"]
    candidates = (keys.get(artist_id), tour_cache_key(tour_identity(row)), tour_cache_key(tour_identity(base)))
    for key in dict.fromkeys(candidates):
        cached = get_setting(db, key) if key else None
        if not cached:
            continue
        result = cached["result"]
        checked = cached.get("checked_at")
        if result["status"] == "dates":
            upcoming = any((event.get("ends_on") or event["date"]) >= today.isoformat()
                           for event in result.get("dates", []))
            return ("dates" if upcoming else "no_dates"), checked
        if result["status"] in {"no_dates", "deceased"}:
            return "no_dates", checked
        return "unconfirmed", checked
    return "unconfirmed", None


def artist_catalog(db, today: date) -> dict:
    inventory = get_setting(db, _INVENTORY_KEY) if db is not None else None
    if not inventory:
        return {"artists": [], "countries": sorted(_COUNTRY_CODES), "checked_at": None}
    overrides = country_overrides(db)
    tour_keys = get_setting(db, "artist_tour_keys") or {}
    artists = []
    for base in inventory["artists"]:
        row = apply_country(base, overrides)
        tour, tour_checked_at = _tour_status(db, row, base, tour_keys, today)
        artists.append({
            "id": row["ampache_id"], "name": row["name"], "country": row["country"],
            "catalog_country": base["country"], "country_corrected": row["ampache_id"] in overrides,
            "tour": tour, "tour_checked_at": tour_checked_at,
        })
    return {"artists": artists, "countries": sorted(_COUNTRY_CODES), "checked_at": inventory["checked_at"]}
