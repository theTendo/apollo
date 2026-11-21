"""Serve Apollo's private dashboard over a loopback connection."""

import json
import logging
import os
import re
import sqlite3
import subprocess
from collections import Counter
from contextlib import closing
from datetime import date, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import Lock, Thread
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from .artist_inventory import artist_catalog, set_artist_country
from .config import load_config
from .origin import _COUNTRY_CODES
from .sources import source_jobs
from .state import (
    get_setting, ignored_concert_ids, open_state, set_concert_ignored,
    set_source_enabled, source_overrides, upcoming_concerts,
)
from .tour_locations import event_location

_LOG = logging.getLogger("apollo")
_ASSETS = Path(__file__).with_name("dashboard")
_STATIC_ROUTES = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/styles.css": ("styles.css", "text/css; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/favicon.svg": ("favicon.svg", "image/svg+xml"),
    "/hero.webp": ("hero.webp", "image/webp"),
    "/hero-tours.webp": ("hero-tours.webp", "image/webp"),
    "/artist-flags.webp": ("artist-flags.webp", "image/webp"),
    "/cormorant-garamond.woff2": ("cormorant-garamond.woff2", "font/woff2"),
    "/tour-map.js": ("tour-map.js", "text/javascript; charset=utf-8"),
    "/map/leaflet.js": ("map/leaflet.js", "text/javascript; charset=utf-8"),
    "/map/leaflet.css": ("map/leaflet.css", "text/css; charset=utf-8"),
    "/map/leaflet.markercluster.js": ("map/leaflet.markercluster.js", "text/javascript; charset=utf-8"),
    "/map/world.json": ("map/world.json", "application/json"),
}
_LOCAL_HOST = re.compile(r"(?:127\.0\.0\.1|localhost)(?::[0-9]{1,5})?", re.IGNORECASE)
_CONCERT_FIELDS = ("artist", "title", "city", "venue", "date", "ends_on")
_TOUR_FIELDS = ("date", "ends_on", "city", "country", "venue", "url")
_REFRESH_COMMANDS = {"scan": ("scan",), "tour": ("tour", "--refresh"), "artists": ("artists", "--inventory")}
_REFRESH_ROUTES = {f"/api/refresh/{kind}": kind for kind in _REFRESH_COMMANDS}
_SOURCE_ROUTE = "/api/sources/"
_CONCERT_IGNORE_ROUTE = re.compile(r"/api/concerts/([1-9][0-9]{0,18})/ignore")
_ARTIST_COUNTRY_ROUTE = re.compile(r"/api/artists/([0-9]{1,20})/country")


def _web_url(value: object) -> bool:
    if not isinstance(value, str) or any(char.isspace() for char in value):
        return False
    try:
        parts = urlsplit(value)
        return parts.scheme in {"http", "https"} and bool(parts.hostname) and parts.username is None
    except ValueError:
        return False


def _iso_date(value: object) -> date | None:
    try:
        return date.fromisoformat(value) if isinstance(value, str) else None
    except ValueError:
        return None


def _timestamp(value: object) -> datetime | None:
    try:
        stamp = datetime.fromisoformat(value) if isinstance(value, str) else None
    except ValueError:
        return None
    return stamp if stamp and stamp.tzinfo else None


def write_tour_snapshot(path: Path, report: dict) -> None:
    """Replace the private snapshot only after the full report has been written."""
    fields = ("artist", "profile_url", "dates", "status", "stale", "checked_at")
    snapshot = {
        "cache_hours": report["cache_hours"],
        "artists": [{field: row.get(field) for field in fields} for row in report["artists"]],
    }
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    file = NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False)
    temp_path = Path(file.name)
    try:
        with file:
            json.dump(snapshot, file, ensure_ascii=False)
        os.replace(temp_path, path)
    finally:
        temp_path.unlink(missing_ok=True)


def _read_tours(path: Path, today: date, now: datetime) -> dict:
    empty = {"artists": [], "checked_at": None, "stale": False, "available": False}
    try:
        report = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return empty
    except (UnicodeError, ValueError):
        _LOG.warning("The tour snapshot is unreadable. Run apollo --tour to rebuild it.")
        return empty
    if not isinstance(report, dict) or not isinstance(report.get("artists"), list):
        return empty
    hours = report.get("cache_hours")
    ttl = timedelta(hours=hours if type(hours) is int and 1 <= hours <= 168 else 24)
    stamps, artists = [], []
    for row in report["artists"]:
        if not isinstance(row, dict):
            continue
        if stamp := _timestamp(row.get("checked_at")):
            stamps.append(stamp)
        if row.get("status") != "dates" or row.get("stale") or not isinstance(row.get("artist"), str):
            continue
        events = row.get("dates")
        if not isinstance(events, list):
            continue
        dates = []
        for event in events:
            if not isinstance(event, dict):
                continue
            starts = _iso_date(event.get("date"))
            ends = _iso_date(event.get("ends_on")) or starts
            if starts and ends >= today and _web_url(event.get("url")):
                dates.append({**{key: event.get(key) for key in _TOUR_FIELDS}, **event_location(event)})
        if dates:
            profile = row.get("profile_url")
            artists.append({
                "artist": row["artist"],
                "profile_url": profile if _web_url(profile) else "",
                "dates": sorted(dates, key=lambda event: event["date"]),
            })
    last_check = max(stamps, default=None)
    return {
        "artists": sorted(artists, key=lambda row: (row["dates"][0]["date"], row["artist"].casefold())),
        "checked_at": last_check.isoformat() if last_check else None,
        "stale": last_check is None or now - last_check >= ttl,
        "available": True,
    }


def _source_status(db, today: date, settings: dict, results: list[dict]) -> list[dict]:
    jobs = source_jobs(settings, today, today)
    overrides = source_overrides(db) if db is not None else {}
    by_key = {row["key"]: row for row in results if row["key"]}
    # Old scans only stored display names. Match those when the name identifies one source.
    by_name = {row["name"]: row for row in results if not row["key"]}
    name_counts = Counter(job.name for job in jobs)
    sources = []
    for job in jobs:
        result = by_key.get(job.key)
        if result is None and name_counts[job.name] == 1:
            result = by_name.get(job.name)
        sources.append({
            "key": job.key, "name": job.name, "enabled": job.enabled(overrides),
            "listings": result["listings"] if result else None,
            "error": result["error"] if result else None,
        })
    return sources


def dashboard_data(db, today: date, tour_report_path: Path, now: datetime, source_settings: dict | None = None) -> dict:
    concerts = []
    scan = None
    if db is not None:
        ignored = ignored_concert_ids(db, today)
        for row in upcoming_concerts(db, today):
            concerts.append({
                **{name: row.get(name) for name in _CONCERT_FIELDS},
                "id": row["id"], "ignored": row["id"] in ignored,
                "links": {url: source for url, source in row["links"].items() if _web_url(url)},
            })
        record = get_setting(db, "latest_scan")
        if record:
            scan = {key: record.get(key) for key in ("day", "checked_at", "successful_sources", "failed_sources")}
            scan["sources"] = [
                {key: row.get(key) for key in ("key", "name", "listings", "error")}
                for row in record.get("sources", [])
            ]
    status = []
    if source_settings is not None:
        status = _source_status(db, today, source_settings, scan["sources"] if scan else [])
    return {"today": today.isoformat(), "concerts": concerts, "scan": scan, "sources": status,
            "tours": _read_tours(tour_report_path, today, now), "catalog": artist_catalog(db, today)}


def read_dashboard(state_path: Path, tour_report_path: Path, source_settings: dict | None = None) -> dict:
    now = datetime.now(ZoneInfo("Europe/Madrid"))
    if not state_path.exists():
        return dashboard_data(None, now.date(), tour_report_path, now, source_settings)
    with closing(sqlite3.connect(state_path.resolve().as_uri() + "?mode=ro", uri=True, timeout=5)) as db:
        db.row_factory = sqlite3.Row
        # An interrupted first scan may leave a database without the app schema.
        schema = db.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name='concerts'").fetchone()
        return dashboard_data(db if schema else None, now.date(), tour_report_path, now, source_settings)


class RefreshJobs:
    """Keep one web refresh per operation and let the CLI handle process locks."""

    def __init__(self, config_path: Path, state_path: Path, tour_report_path: Path):
        launcher = Path(__file__).resolve().parent.parent / "bin" / "apollo"
        self.command = (str(launcher), "--config", str(config_path.resolve()))
        self.state_path = state_path
        self.tour_report_path = tour_report_path
        self._lock = Lock()
        self._statuses: dict[str, str] = {}

    def status(self, kind: str) -> str:
        with self._lock:
            return self._statuses.get(kind, "idle")

    def start(self, kind: str) -> str:
        with self._lock:
            if self._statuses.get(kind) != "running":
                self._statuses[kind] = "running"
                Thread(target=self._run, args=(kind,), daemon=True).start()
        return "running"

    def _result_stamp(self, kind: str):
        try:
            if kind == "tour":
                return self.tour_report_path.stat().st_mtime_ns
            with closing(sqlite3.connect(self.state_path.resolve().as_uri() + "?mode=ro",
                                         uri=True, timeout=5)) as db:
                db.row_factory = sqlite3.Row
                key = "artist_inventory" if kind == "artists" else "latest_scan"
                return (get_setting(db, key) or {}).get("checked_at")
        except (OSError, sqlite3.Error, ValueError):
            return None

    def _run(self, kind: str) -> None:
        status = "failed"
        try:
            before = self._result_stamp(kind)
            result = subprocess.run(self.command + _REFRESH_COMMANDS[kind], stdout=subprocess.DEVNULL,
                                    timeout=3600)
            if result.returncode == 0:
                status = "completed"
            elif result.returncode == 1:
                # A refresh can save useful results even if a provider fails.
                after = self._result_stamp(kind)
                if after is not None and after != before:
                    status = "partial"
        except (OSError, subprocess.TimeoutExpired):
            _LOG.exception("Could not run the dashboard %s refresh.", kind)
        finally:
            with self._lock:
                self._statuses[kind] = status


def make_handler(
    state_path: Path, tour_report_path: Path, jobs: RefreshJobs | None = None, config_path: Path | None = None,
):
    class DashboardHandler(BaseHTTPRequestHandler):
        server_version = "Apollo"
        sys_version = ""
        timeout = 5

        def _respond(self, status: int, content_type: str, content: bytes):
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(content)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Cross-Origin-Resource-Policy", "same-origin")
            self.send_header("Content-Security-Policy", "default-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'")
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(content)

        def _check_host(self) -> bool:
            hosts = self.headers.get_all("Host", [])
            if len(hosts) == 1 and _LOCAL_HOST.fullmatch(hosts[0]):
                return True
            self._respond(400, "text/plain; charset=utf-8", b"Use a localhost URL.")
            return False

        def _json(self, status: int, payload: dict):
            self._respond(status, "application/json; charset=utf-8",
                          json.dumps(payload, ensure_ascii=False).encode())

        def do_GET(self):
            if not self._check_host():
                return
            route = self.path.partition("?")[0]
            if jobs is not None and route in _REFRESH_ROUTES:
                self._json(200, {"status": jobs.status(_REFRESH_ROUTES[route])})
                return
            if route == "/api/dashboard":
                try:
                    settings = load_config(config_path)["sources"] if config_path is not None else None
                    payload = read_dashboard(state_path, tour_report_path, settings)
                except (OSError, sqlite3.Error, ValueError):
                    _LOG.exception("Could not read dashboard data.")
                    self._respond(503, "application/json", b'{"error":"Dashboard data is temporarily unavailable."}')
                    return
                self._json(200, payload)
                return
            if route in _STATIC_ROUTES:
                filename, content_type = _STATIC_ROUTES[route]
                try:
                    content = (_ASSETS / filename).read_bytes()
                except OSError:
                    self._respond(404, "text/plain; charset=utf-8", b"Asset not found.")
                    return
                self._respond(200, content_type, content)
                return
            self._respond(404, "text/plain; charset=utf-8", b"Not found.")

        do_HEAD = do_GET

        def _update_artist_country(self, artist_id: str):
            selection = self.headers.get("X-Apollo-Artist-Country")
            if selection is None or self.headers.get("Sec-Fetch-Site", "same-origin") != "same-origin":
                self._json(403, {"error": "Artist updates require a same-origin request."})
                return
            if selection not in _COUNTRY_CODES and selection not in {"auto", "none"}:
                self._json(400, {"error": "Select a valid country."})
                return
            try:
                with open_state(state_path) as db:
                    saved = set_artist_country(db, artist_id, selection)
            except (OSError, sqlite3.Error, ValueError):
                _LOG.exception("Could not save the artist origin.")
                self._json(503, {"error": "Could not save the country."})
                return
            if not saved:
                self._json(404, {"error": "Artist not found in the Ampache inventory."})
                return
            self._json(200, {"id": artist_id, "selection": selection})

        def _update_concert_ignore(self, concert_id: int):
            value = self.headers.get("X-Apollo-Concert-Ignored")
            if (value not in {"true", "false"}
                    or self.headers.get("Sec-Fetch-Site", "same-origin") != "same-origin"):
                self._json(403, {"error": "Concert updates require a same-origin request."})
                return
            ignored = value == "true"
            today = datetime.now(ZoneInfo("Europe/Madrid")).date()
            try:
                with open_state(state_path) as db:
                    saved = set_concert_ignored(db, concert_id, today, ignored)
            except (OSError, sqlite3.Error):
                _LOG.exception("Could not save the dashboard concert setting.")
                self._json(503, {"error": "Could not save the concert setting."})
                return
            if not saved:
                self._json(404, {"error": "Concert not found."})
                return
            self._json(200, {"id": concert_id, "ignored": ignored})

        def _update_source(self):
            enabled = self.headers.get("X-Apollo-Source-Enabled")
            if (enabled not in {"true", "false"}
                    or self.headers.get("Sec-Fetch-Site", "same-origin") != "same-origin"):
                self._json(403, {"error": "Source updates require a same-origin request."})
                return
            key = self.path.removeprefix(_SOURCE_ROUTE)
            today = datetime.now(ZoneInfo("Europe/Madrid")).date()
            try:
                settings = load_config(config_path)["sources"]
                if not any(job.key == key for job in source_jobs(settings, today, today)):
                    self._json(404, {"error": "Unknown source."})
                    return
                with open_state(state_path) as db:
                    set_source_enabled(db, key, enabled == "true")
            except (OSError, sqlite3.Error, ValueError):
                _LOG.exception("Could not save the dashboard source setting.")
                self._json(503, {"error": "Could not save the source setting."})
                return
            self._json(200, {"key": key, "enabled": enabled == "true"})

        def do_POST(self):
            if not self._check_host():
                return
            artist = _ARTIST_COUNTRY_ROUTE.fullmatch(self.path)
            if artist:
                self._update_artist_country(artist[1])
                return
            concert = _CONCERT_IGNORE_ROUTE.fullmatch(self.path)
            if concert and int(concert[1]) < 2**63:
                self._update_concert_ignore(int(concert[1]))
                return
            if config_path is not None and self.path.startswith(_SOURCE_ROUTE):
                self._update_source()
                return
            if jobs is None or self.path not in _REFRESH_ROUTES:
                self._json(404, {"error": "Not found."})
                return
            # Other browser origins cannot send this header without a CORS preflight.
            if (self.headers.get("X-Apollo-Refresh") != "1"
                    or self.headers.get("Sec-Fetch-Site", "same-origin") != "same-origin"):
                self._json(403, {"error": "Refresh requires a same-origin request."})
                return
            self._json(202, {"status": jobs.start(_REFRESH_ROUTES[self.path])})

    return DashboardHandler


def serve(state_path: Path, tour_report_path: Path, port: int, config_path: Path) -> None:
    jobs = RefreshJobs(config_path, state_path, tour_report_path)
    handler = make_handler(state_path, tour_report_path, jobs, config_path.resolve())
    with ThreadingHTTPServer(("127.0.0.1", port), handler) as server:
        _LOG.info("Apollo dashboard listening on http://127.0.0.1:%d", server.server_port)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
