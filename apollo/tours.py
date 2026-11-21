"""Find worldwide live dates without changing geographic email-alert rules."""

import hashlib
import json
import logging
import re
import time
from datetime import date, datetime, timedelta, timezone
from html.parser import HTMLParser
from urllib.parse import urlencode, urlsplit

from .config import ConfigError, setting_int
from .geography import normalized, place_key
from .matching import _EXCLUDED_TITLES
from .origin import OriginError, OriginResolver
from .sources import SourceError, _day, _event_nodes, _jsonld_nodes, _read, _schema_types, _text
from .state import get_setting, set_setting
from .tour_locations import coordinates

SONGKICK = "https://www.songkick.com"
_LOG = logging.getLogger("apollo")
_PROFILE_PATH = re.compile(r"/artists/(\d+)(?:-[^/]+)?/?")


def _profile_id(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    try:
        parts = urlsplit(value)
        if parts.scheme not in {"", "http", "https"} or parts.username:
            return None
        if parts.netloc and parts.hostname not in {"songkick.com", "www.songkick.com"}:
            return None
        match = _PROFILE_PATH.fullmatch(parts.path)
        return match[1] if match else None
    except ValueError:
        return None


class _SongkickPage(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.candidates = {}
        self.statuses = set()
        self.headings = []
        self.search_page = False
        self.canonical = ""
        self._anchor = None
        self._heading = None

    def handle_starttag(self, tag, attrs):
        attributes = dict(attrs)
        classes = (attributes.get("class") or "").split()
        if "component" in classes and "search" in classes:
            self.search_page = True
        status = attributes.get("data-analytics-tour-status")
        if status in {"on_tour", "off_tour"}:
            self.statuses.add(status)
        if tag == "link" and "canonical" in (attributes.get("rel") or "").split():
            self.canonical = attributes.get("href") or ""
        if tag == "a" and "search-link" in classes and attributes.get("data-resource-name") == "artist":
            self._anchor = [_profile_id(attributes.get("href")), []]
        if tag in {"h1", "h2", "h3"}:
            self._heading = []

    def handle_data(self, data):
        if self._anchor is not None:
            self._anchor[1].append(data)
        if self._heading is not None:
            self._heading.append(data)

    def handle_endtag(self, tag):
        if tag == "a" and self._anchor is not None:
            identifier, parts = self._anchor
            name = _text("".join(parts))
            if identifier and name:
                self.candidates[identifier] = name
            self._anchor = None
        if tag in {"h1", "h2", "h3"} and self._heading is not None:
            self.headings.append(_text("".join(self._heading)))
            self._heading = None


def _page(html: str) -> _SongkickPage:
    parser = _SongkickPage()
    parser.feed(html)
    parser.close()
    return parser


def _event_date(item: dict, identifier: str, names: set[str]) -> dict | None:
    if _EXCLUDED_TITLES.search(place_key(_text(item.get("name")))):
        return None
    if _schema_types(item.get("eventStatus")) & {"EventCancelled", "EventPostponed", "EventMovedOnline"}:
        return None
    if "OnlineEventAttendanceMode" in _schema_types(item.get("eventAttendanceMode")):
        return None
    performers = item.get("performer", [])
    performers = performers if isinstance(performers, list) else [performers]
    credited = False
    for performer in performers:
        if not isinstance(performer, dict):
            continue
        same_as = performer.get("sameAs", [])
        same_as = same_as if isinstance(same_as, list) else [same_as]
        ids = {value for url in same_as if (value := _profile_id(url))}
        if identifier in ids or not ids and normalized(_text(performer.get("name"))) in names:
            credited = True
    if not credited:
        return None
    # Worldwide dates retain the venue's published calendar day, not Madrid's day.
    day, end = _day(item.get("startDate")), _day(item.get("endDate"))
    raw_url = _text(item.get("url"))
    try:
        url = urlsplit(raw_url)
        if url.scheme not in {"http", "https"} or url.hostname not in {"songkick.com", "www.songkick.com"} or url.username:
            return None
    except ValueError:
        return None
    location = item.get("location") or {}
    if not isinstance(location, dict) or "VirtualLocation" in _schema_types(location.get("@type")):
        return None
    address = location.get("address") or {}
    address = address if isinstance(address, dict) else {}
    country = address.get("addressCountry")
    if isinstance(country, dict):
        country = country.get("name") or country.get("identifier")
    if not day:
        return None
    event = {
        "date": day.isoformat(), "ends_on": end.isoformat() if end and end > day else None,
        "city": _text(address.get("addressLocality")), "country": _text(country),
        "venue": _text(location.get("name")), "url": f"{SONGKICK}{url.path}", "source": "Songkick",
    }
    if region := _text(address.get("addressRegion")):
        event["region"] = region
    geo = location.get("geo")
    if isinstance(geo, dict) and (point := coordinates(geo.get("latitude"), geo.get("longitude"))):
        event["coordinates"] = point
    return event


def parse_profile(html: str, identifier: str, names: set[str], today: date, until: date) -> dict:
    page, nodes = _page(html), _jsonld_nodes(html)
    if page.canonical and _profile_id(page.canonical) != identifier:
        raise SourceError("Songkick redirected to a different artist identity")
    identities = [node for node in nodes if _schema_types(node.get("@type")) & {"MusicGroup", "Person"}
                  and _profile_id(node.get("url")) == identifier]
    if not identities:
        raise SourceError("Songkick artist identity metadata is missing")
    names = names | {normalized(_text(node.get("name"))) for node in identities}
    dates = {}
    outside_window = False
    for item in _event_nodes(nodes):
        event = _event_date(item, identifier, names)
        if not event:
            continue
        if (event["ends_on"] or event["date"]) < today.isoformat():
            continue
        if event["date"] > until.isoformat():
            outside_window = True
            continue
        key = (event["date"], event["ends_on"], place_key(event["city"]), place_key(event["venue"]))
        dates.setdefault(key, event)
    dates = sorted(dates.values(), key=lambda event: (event["date"], event["city"], event["venue"]))
    url = f"{SONGKICK}/artists/{identifier}"
    if dates:
        return {"status": "dates", "profile_url": url, "dates": dates, "error": None}
    if outside_window or "on_tour" not in page.statuses and (
        "off_tour" in page.statuses or any(normalized(heading) == "no upcoming concerts" for heading in page.headings)
    ):
        return {"status": "no_dates", "profile_url": url, "dates": [], "error": None}
    raise SourceError("No readable upcoming calendar; absence of dates could not be confirmed")


class SongkickClient:
    """Resolve identities and inspect public artist pages at a bounded request rate."""

    def __init__(self, contact: str, interval: int):
        self.resolver = OriginResolver(f"Apollo/1.0 ({contact})") if contact else None
        self.interval = interval
        self.next_request = 0.0
        self.blocked = None
        self.failures = 0
        self.musicbrainz_available = True

    def read(self, url: str) -> str:
        if self.blocked:
            raise SourceError(self.blocked)
        delay = self.next_request - time.monotonic()
        if delay > 0:
            time.sleep(delay)
        self.next_request = time.monotonic() + self.interval
        try:
            html = _read(url)
        except SourceError as exc:
            self.failures += 1
            if str(exc) in {"HTTP 403", "HTTP 429"} or self.failures >= 3:
                self.blocked = f"Songkick access paused for this run: {exc}"
            raise
        self.failures = 0
        return html

    def resolve(self, artist: dict, known_url: str = "") -> tuple[str | None, str | None]:
        if self.resolver and artist["mbid"] and self.musicbrainz_available:
            try:
                data = self.resolver._get(f"artist/{artist['mbid']}", missing_ok=True, inc="url-rels")
                life = (data or {}).get("life-span") or {}
                if (data or {}).get("type") == "Person" and isinstance(life, dict) and life.get("ended") is True:
                    return None, "Deceased performer (MusicBrainz)"
                if artist["songkick_id"]:
                    return artist["songkick_id"], None
                identifiers = {identifier for row in (data or {}).get("relations", [])
                               if isinstance(row, dict) and isinstance(row.get("url"), dict)
                               and (identifier := _profile_id(row["url"].get("resource")))}
                if len(identifiers) == 1:
                    return next(iter(identifiers)), None
                if len(identifiers) > 1:
                    return None, "Multiple Songkick identities linked by MusicBrainz"
            except OriginError:
                self.musicbrainz_available = False
                _LOG.warning("Tour identity links on MusicBrainz are unavailable; using exact artist-name searches.")
        if artist["songkick_id"]:
            return artist["songkick_id"], None
        if identifier := _profile_id(known_url):
            return identifier, None
        names = {normalized(name) for name in [artist["name"], *artist["aliases"]]}
        for query in dict.fromkeys([artist["name"], *artist["aliases"]]):
            page = _page(self.read(f"{SONGKICK}/search?{urlencode({'query': query, 'type': 'artists'})}"))
            if not page.search_page:
                raise SourceError("Songkick artist search results could not be read")
            matches = {identifier for identifier, name in page.candidates.items() if normalized(name) in names}
            if len(matches) > 1:
                return None, "Multiple exact-name Songkick artist matches"
            if matches:
                return next(iter(matches)), None
        return None, "No exact Songkick artist match"

    def lookup(self, artist: dict, today: date, until: date, known_url: str = "") -> dict:
        if self.blocked:
            raise SourceError(self.blocked)
        identifier, reason = self.resolve(artist, known_url)
        if not identifier:
            status = "deceased" if reason.startswith("Deceased") else "ambiguous" if reason.startswith("Multiple") else "not_found"
            return {"status": status, "profile_url": "", "dates": [], "error": reason}
        url = f"{SONGKICK}/artists/{identifier}"
        try:
            return parse_profile(self.read(url), identifier,
                                 {normalized(name) for name in [artist["name"], *artist["aliases"]]}, today, until)
        except SourceError as exc:
            return {"status": "unavailable", "profile_url": url, "dates": [], "error": str(exc)}


def tour_identity(row: dict) -> str:
    return row.get("musicbrainz_id") or f"{normalized(row['name'])}:{row.get('country')}"


def tour_cache_key(identity: str) -> str:
    return "tour_lookup:" + hashlib.sha256(identity.encode()).hexdigest()


def _artists(rows: list[dict], settings: dict) -> tuple[list[dict], list[dict]]:
    overrides = settings.get("songkick_ids", {})
    if not isinstance(overrides, dict) or any(
        not str(key).isdecimal() or type(value) is not int or value < 1 for key, value in overrides.items()
    ):
        raise ConfigError("tour.songkick_ids must map numeric Ampache IDs to positive integer Songkick IDs.")
    grouped, skipped = {}, []
    for row in rows:
        if row["status"] == "excluded":
            continue
        if row["status"] not in {"verified", "unknown_country"}:
            skipped.append({"artist": row["name"], "status": "unverified", "error": "Artist identity needs verification"})
            continue
        identity = tour_identity(row)
        artist = grouped.setdefault(identity, {
            "identity": identity, "name": row["name"], "mbid": row.get("musicbrainz_id"),
            "aliases": [], "ampache_ids": [], "country": row.get("country"), "songkick_id": None,
        })
        artist["ampache_ids"].append(row["ampache_id"])
        artist["aliases"] = list(dict.fromkeys([*artist["aliases"], row["name"], *row.get("aliases", [])]))
        override = overrides.get(row["ampache_id"])
        if override:
            if artist["songkick_id"] and artist["songkick_id"] != str(override):
                raise ConfigError("Duplicate Ampache records have conflicting tour.songkick_ids overrides.")
            artist["songkick_id"] = str(override)
    return sorted(grouped.values(), key=lambda artist: normalized(artist["name"])), skipped


def collect_tours(rows: list[dict], settings: dict, db, now: datetime, *, refresh=False, contact="") -> dict:
    cache_hours = setting_int(settings, "cache_hours", 24, 1, 168)
    horizon = setting_int(settings, "lookahead_days", 730, 1, 3650)
    interval = setting_int(settings, "request_interval_seconds", 1, 1, 60)
    if contact and (not contact.isascii() or "\r" in contact or "\n" in contact):
        raise ConfigError("The MusicBrainz contact must be an ASCII email address or URL.")
    artists, skipped = _artists(rows, settings)
    today, until = now.date(), now.date() + timedelta(days=horizon)
    client, results = SongkickClient(contact, interval), []
    artist_keys = {}
    for index, artist in enumerate(artists, start=1):
        signature = hashlib.sha256(json.dumps(["v1", artist, horizon], sort_keys=True).encode()).hexdigest()
        key = tour_cache_key(artist["identity"])
        artist_keys.update(dict.fromkeys(artist["ampache_ids"], key))
        cached = get_setting(db, key)
        if not isinstance(cached, dict) or cached.get("signature") != signature:
            cached = None
        try:
            checked = datetime.fromisoformat(cached["checked_at"]) if cached else None
            ttl = timedelta(minutes=15) if cached and cached["result"]["status"] == "unavailable" else timedelta(hours=cache_hours)
            fresh = bool(checked and checked.tzinfo and timedelta(0) <= now - checked < ttl)
        except (KeyError, TypeError, ValueError):
            cached, fresh = None, False
        if fresh and not refresh:
            result = dict(cached["result"])
            result.update(cached=True, stale=False, checked_at=cached["checked_at"])
        else:
            try:
                result = client.lookup(artist, today, until, cached["result"].get("profile_url", "") if cached else "")
            except SourceError as exc:
                result = {"status": "unavailable", "profile_url": "", "dates": [], "error": str(exc)}
            checked_at = now.astimezone(timezone.utc).isoformat()
            if result["status"] == "unavailable" and cached and cached["result"].get("dates"):
                result["dates"] = cached["result"]["dates"]
                result["evidence_checked_at"] = cached["result"].get("evidence_checked_at", cached["checked_at"])
            with db:
                set_setting(db, key, {"signature": signature, "checked_at": checked_at, "result": result})
            result = {**result, "cached": False, "checked_at": checked_at, "stale": False}
            _LOG.info("Worldwide tour lookup %d/%d: %s (%s).", index, len(artists), artist["name"], result["status"])
        result["dates"] = [event for event in result["dates"]
                           if today.isoformat() <= (event["ends_on"] or event["date"]) and event["date"] <= until.isoformat()]
        if result["status"] == "dates" and not result["dates"]:
            result["status"] = "no_dates"
        result["stale"] = bool(result["dates"] and result["status"] == "unavailable")
        results.append({"artist": artist["name"], "ampache_ids": artist["ampache_ids"],
                        "country": artist["country"], **result})
    with db:
        set_setting(db, "artist_tour_keys", artist_keys)
    return {"from": today.isoformat(), "until": until.isoformat(), "source": "Songkick",
            "cache_hours": cache_hours, "artists": results, "skipped": skipped}


def print_tours(report: dict):
    active = [row for row in report["artists"] if row["status"] == "dates"]
    inactive = [row for row in report["artists"] if row["status"] == "no_dates"]
    deceased = [row for row in report["artists"] if row["status"] == "deceased"]
    unknown = [row for row in report["artists"] if row["status"] not in {"dates", "no_dates", "deceased"}]
    print(f"Artists with upcoming dates worldwide: {len(active)}")
    print(f"Window: {report['from']} to {report['until']} | Source: Songkick | Cache: {report['cache_hours']} hours")
    print(f"No dates published in this window: {len(inactive)} | Could not confirm: {len(unknown)} | "
          f"Artist identities awaiting verification: {len(report['skipped'])} | Deceased performers excluded: {len(deceased)}")
    for row in sorted(active, key=lambda row: (row["dates"][0]["date"], normalized(row["artist"]))):
        print(f"\n{row['artist']} | Upcoming dates found: {len(row['dates'])} | Checked: {row['checked_at']}")
        for event in row["dates"][:3]:
            when = event["date"] + (f" to {event['ends_on']}" if event["ends_on"] else "")
            where = ", ".join(part for part in [event["venue"], event["city"], event["country"]] if part)
            print(f"  {when} | {where or 'Location not announced'}")
            print(f"    {event['url']}")
        print(f"  Artist calendar: {row['profile_url']}")
    if unknown:
        print("\nCould not confirm current dates:")
        for row in unknown:
            print(f"  {row['artist']}: {row['error']}")
            if row.get("stale"):
                print(f"    Previously published dates are cached from {row.get('evidence_checked_at', row['checked_at'])}; refresh failed.")
    print("\nNo dates found does not establish that an artist is inactive. Published schedules can be incomplete.")
