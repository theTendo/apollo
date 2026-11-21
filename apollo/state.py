"""SQLite state for artist lookups, concert deduplication, and mail delivery."""

import fcntl
import hashlib
import json
import sqlite3
from contextlib import contextmanager
from dataclasses import asdict
from datetime import date
from pathlib import Path

from .geography import city_key, venue_key
from .matching import TrackedArtist
from .origin import Origin
from .sources import Event

_SOURCE_ENABLED_PREFIX = "source_enabled:"
_CONCERT_IGNORED_PREFIX = "concert_ignored:"


class StateBusy(RuntimeError):
    pass


@contextmanager
def run_lock(state_path: Path, operation: str):
    state_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    lock_path = state_path.with_suffix(state_path.suffix + f".{operation}.lock")
    with lock_path.open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise StateBusy(f"Another {operation} is already running.") from None
        yield


@contextmanager
def open_state(path: Path):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    db = sqlite3.connect(path, timeout=30)
    try:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys = ON")
        db.executescript("""
            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS origins (
                artist_id TEXT PRIMARY KEY,
                signature TEXT NOT NULL,
                checked_on TEXT NOT NULL,
                data TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS concerts (
                id INTEGER PRIMARY KEY,
                fingerprint TEXT NOT NULL UNIQUE,
                event_date TEXT NOT NULL,
                expires_on TEXT NOT NULL,
                data TEXT NOT NULL,
                delivered_on TEXT
            );
            CREATE TABLE IF NOT EXISTS listings (
                source TEXT NOT NULL,
                source_id TEXT NOT NULL,
                artist_key TEXT NOT NULL,
                event_date TEXT NOT NULL,
                concert_id INTEGER NOT NULL REFERENCES concerts(id),
                url TEXT NOT NULL,
                PRIMARY KEY (source, source_id, artist_key, event_date)
            );
        """)
        yield db
    finally:
        db.close()


def get_setting(db: sqlite3.Connection, key: str):
    row = db.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
    return json.loads(row["value"]) if row else None


def set_setting(db: sqlite3.Connection, key: str, value):
    db.execute(
        "INSERT INTO settings VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (key, json.dumps(value)),
    )


def source_overrides(db: sqlite3.Connection) -> dict[str, bool]:
    rows = db.execute("SELECT key, value FROM settings WHERE key GLOB ?", (_SOURCE_ENABLED_PREFIX + "*",))
    return {
        row["key"].removeprefix(_SOURCE_ENABLED_PREFIX): row["value"] == "true"
        for row in rows if row["value"] in {"true", "false"}
    }


def set_source_enabled(db: sqlite3.Connection, key: str, enabled: bool) -> None:
    with db:
        set_setting(db, _SOURCE_ENABLED_PREFIX + key, enabled)


def get_origin(db: sqlite3.Connection, artist_id: str, signature: str):
    row = db.execute(
        "SELECT data, checked_on FROM origins WHERE artist_id = ? AND signature = ?",
        (artist_id, signature),
    ).fetchone()
    if row is None:
        return None
    data = json.loads(row["data"])
    data["aliases"] = tuple(data["aliases"])
    return Origin(**data), date.fromisoformat(row["checked_on"])


def put_origin(db: sqlite3.Connection, artist_id: str, signature: str, today: date, origin: Origin):
    with db:
        db.execute(
            """INSERT INTO origins VALUES (?, ?, ?, ?)
               ON CONFLICT(artist_id) DO UPDATE SET signature = excluded.signature,
               checked_on = excluded.checked_on, data = excluded.data""",
            (artist_id, signature, today.isoformat(), json.dumps(asdict(origin))),
        )


def save_scan(
    db: sqlite3.Connection, today: date, matches: list[tuple[TrackedArtist, Event]], stats: dict
) -> int:
    added = 0
    with db:
        for artist, event in matches:
            added += store_match(db, artist, event)
        set_setting(db, "latest_scan", {"day": today.isoformat(), **stats})
        if stats["successful_sources"] and not get_setting(db, "first_scan"):
            set_setting(db, "first_scan", today.isoformat())
        if added:
            set_setting(db, "last_match", today.isoformat())
    return added


def store_match(db: sqlite3.Connection, artist: TrackedArtist, event: Event) -> bool:
    listing = (event.source, event.source_id, artist.identity, event.date.isoformat())
    existing = db.execute(
        """SELECT concert_id FROM listings
           WHERE source = ? AND source_id = ? AND artist_key = ? AND event_date = ?""",
        listing,
    ).fetchone()
    if existing:
        return False

    city, venue = city_key(event.city), venue_key(event.venue)
    identity = (artist.identity, event.date.isoformat(), city, venue)
    if not (city and venue):
        identity += (event.source, event.source_id)
    if event.ends_on and event.ends_on > event.date:
        identity += (event.ends_on.isoformat(),)
    fingerprint = hashlib.sha256(json.dumps(identity).encode()).hexdigest()
    data = {
        "artist": artist.source_artist.name,
        "artist_id": artist.source_artist.id,
        "country": artist.country,
        "city": event.city,
        "venue": event.venue,
        "title": event.title,
        "date": event.date.isoformat(),
        "ends_on": event.ends_on.isoformat() if event.ends_on else None,
    }
    cursor = db.execute(
        """INSERT INTO concerts (fingerprint, event_date, expires_on, data)
           VALUES (?, ?, ?, ?) ON CONFLICT(fingerprint) DO NOTHING""",
        (fingerprint, event.date.isoformat(), (event.ends_on or event.date).isoformat(), json.dumps(data)),
    )
    inserted = cursor.rowcount == 1
    row = db.execute("SELECT id FROM concerts WHERE fingerprint = ?", (fingerprint,)).fetchone()
    db.execute("INSERT INTO listings VALUES (?, ?, ?, ?, ?, ?)", (*listing, row["id"], event.url))
    return inserted


def upcoming_concerts(
    db: sqlite3.Connection, today: date, *, pending_only: bool = False
) -> list[dict]:
    """Return future matches, including delivered concerts unless requested otherwise."""
    concerts = {}
    rows = db.execute(
        """SELECT c.id, c.data, l.url, l.source FROM concerts AS c
           LEFT JOIN listings AS l ON l.concert_id = c.id
           WHERE c.expires_on >= ? AND (? = 0 OR c.delivered_on IS NULL)
           ORDER BY c.event_date, c.id, l.rowid""", (today.isoformat(), int(pending_only)),
    )
    for row in rows:
        concert_id = row["id"]
        if concert_id not in concerts:
            concerts[concert_id] = {"id": concert_id, **json.loads(row["data"]), "links": {}}
        if row["url"]:
            concerts[concert_id]["links"].setdefault(row["url"], row["source"])
    return list(concerts.values())


def pending_concerts(db: sqlite3.Connection, today: date) -> list[dict]:
    return upcoming_concerts(db, today, pending_only=True)


def ignored_concert_ids(db: sqlite3.Connection, today: date) -> set[int]:
    rows = db.execute(
        """SELECT c.id FROM concerts AS c
           JOIN settings AS s ON s.key = ? || c.id
           WHERE c.expires_on >= ? AND s.value = 'true'""",
        (_CONCERT_IGNORED_PREFIX, today.isoformat()),
    )
    return {row["id"] for row in rows}


def set_concert_ignored(db: sqlite3.Connection, concert_id: int, today: date, ignored: bool) -> bool:
    with db:
        concert = db.execute(
            "SELECT 1 FROM concerts WHERE id = ? AND expires_on >= ?", (concert_id, today.isoformat()),
        ).fetchone()
        if concert is None:
            return False
        key = _CONCERT_IGNORED_PREFIX + str(concert_id)
        if ignored:
            set_setting(db, key, True)
        else:
            db.execute("DELETE FROM settings WHERE key = ?", (key,))
    return True


def mark_delivered(db: sqlite3.Connection, ids: tuple[int, ...], today: date):
    with db:
        if ids:
            db.executemany(
                "UPDATE concerts SET delivered_on = ? WHERE id = ?",
                [(today.isoformat(), concert_id) for concert_id in ids],
            )
        else:
            set_setting(db, "last_heartbeat", today.isoformat())
