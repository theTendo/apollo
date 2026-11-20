"""Additional public calendars requested for the Apollo installation."""

import json
import re
from collections.abc import Callable, Iterator
from datetime import date, datetime, time, timedelta
from html import unescape
from html.parser import HTMLParser
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from .geography import is_in_bizkaia
from .sources import (
    Event, MADRID, SourceError, _MONTHS, _country, _event_nodes, _json,
    _jsonld, _jsonld_nodes, _local_day, _plain, _public_url, _read,
    _schema_event, _schema_types, _text,
)

EUSKADI_NOW = "https://euskadinow.com"
JACKSONLIVE = "https://www.jacksonlive.es/vizcaya"
WEGOW_API = "https://api.wegow.com/api/events/"
FANMUSICFEST = "https://fanmusicfest.com/calendario-festivales"
FEVER_OFFICIAL = "http://fever.es/"
MAX_PAGES = 10


class _PageData(HTMLParser):
    """Read publisher JSON and navigation without executing page scripts."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.documents = []
        self.next_url = ""
        self._script = None

    def handle_starttag(self, tag, attrs):
        attributes = dict(attrs)
        if tag == "script" and attributes.get("type") == "application/json":
            self._script = []
        if tag in {"a", "link"} and "next" in (attributes.get("rel") or "").split():
            self.next_url = attributes.get("href") or ""

    def handle_data(self, data):
        if self._script is not None:
            self._script.append(data)

    def handle_endtag(self, tag):
        if tag == "script" and self._script is not None:
            try:
                self.documents.append(json.loads("".join(self._script)))
            except json.JSONDecodeError:
                pass
            self._script = None


def _page_data(page: str) -> _PageData:
    parser = _PageData()
    parser.feed(page)
    parser.close()
    return parser


def _cancelled(value: object) -> bool:
    return bool(_schema_types(value) & {"EventCancelled", "EventPostponed", "EventMovedOnline"})


def _bizkaianow(today: date, until: date) -> Iterator[Event]:
    # Keep the requested weekend scope; do not download the publisher's whole catalog.
    friday = today + timedelta(days=(4 - today.weekday()) % 7)
    if today.weekday() > 4:
        friday -= timedelta(days=7)
    start, end = max(today, friday), min(until + timedelta(days=1), friday + timedelta(days=3))
    if start >= end:
        return
    query = urlencode({
        "from": datetime.combine(start, time.min, MADRID).isoformat(),
        "to": datetime.combine(end, time.min, MADRID).isoformat(),
        "category": ["concierto", "ocio_nocturno"], "limit": 200,
    }, doseq=True)
    try:
        rows = json.loads(_read(f"{EUSKADI_NOW}/api/events?{query}"))
    except json.JSONDecodeError:
        raise SourceError("Unexpected Euskadi Now response format") from None
    if not isinstance(rows, list):
        raise SourceError("Unexpected Euskadi Now response format")
    for row in rows:
        if not isinstance(row, dict) or row.get("category") not in {"concierto", "ocio_nocturno"}:
            continue
        city, province = _text(row.get("municipality")), _text(row.get("herrialde"))
        if not is_in_bizkaia(city, province):
            continue
        day = _local_day(row.get("start_at"))
        title = _text(row.get("title"))
        url = _public_url(row.get("permalink"), EUSKADI_NOW)
        if not (day and title and url):
            continue
        end_day = _local_day(row.get("end_at"))
        venue = row.get("venue") or {}
        yield Event(
            "Bizkaia Now / Euskadi Now", str(row.get("id") or url), day, title, (),
            _text(venue.get("name")), city, "ES", province or None, url,
            starts_at=_text(row.get("start_at")) or None,
            ends_on=end_day if row.get("is_multiday") and end_day and end_day > day else None,
        )
    if len(rows) >= 200:
        raise SourceError("The weekend calendar reached its 200-event response limit")


def _jacksonlive() -> Iterator[Event]:
    page = _page_data(_read(f"{JACKSONLIVE}?limit=500"))
    props = next((item["props"] for item in page.documents
                  if isinstance(item, dict) and isinstance(item.get("props"), dict)
                  and "conciertos" in item["props"]), None)
    if props is None or not isinstance(props.get("conciertos"), list):
        raise SourceError("Could not find the JacksOnLive concert inventory")
    rows = props["conciertos"]
    for row in rows:
        if not isinstance(row, dict) or row.get("category") not in {"concierto", "festival"}:
            continue
        if _cancelled(row.get("eventStatus")):
            continue
        title, url = _text(row.get("nombre")), _public_url(row.get("path"), JACKSONLIVE)
        day = _local_day(_text(row.get("hora")).replace(" ", "T", 1))
        end = _local_day(_text(row.get("hora_fin")).replace(" ", "T", 1))
        spot = row.get("spot") or {}
        city, province = _text(spot.get("municipio")), _text(spot.get("provincia"))
        if not (day and title and url and is_in_bizkaia(city, province)):
            continue
        performers = tuple(name for artist in row.get("artistas", [])
                           if isinstance(artist, dict) and (name := _text(artist.get("nombre"))))
        yield Event(
            "JacksOnLive / Bizkaia", str(row.get("id") or url), day, title, performers,
            _text(spot.get("nombre")), city, "ES", province or None, url,
            starts_at=_text(row.get("hora")) or None,
            ends_on=end if end and end > day else None,
        )
    if isinstance(props.get("total"), int) and props["total"] > len(rows):
        raise SourceError(f"The publisher returned {len(rows)} of {props['total']} concerts")


def _wegow(today: date, until: date) -> Iterator[Event]:
    seen = set()
    for page in range(1, MAX_PAGES + 1):
        # Bilbao's public GeoNames ID is also used by Wegow's city filter.
        payload = _json(WEGOW_API, cities=3128026, type=0, from_date=today.isoformat(),
                        to_date=until.isoformat(), page=page, page_size=100, count="true")
        if not isinstance(payload, dict) or not isinstance(payload.get("events"), list):
            raise SourceError("Unexpected Wegow event response format")
        rows = payload["events"]
        for row in rows:
            if not isinstance(row, dict) or row.get("enabled") is False or row.get("show_date") is False:
                continue
            if row.get("cancelation_status", 0) not in (None, 0, "0"):
                continue
            source_id = str(row.get("id") or "")
            if not source_id or source_id in seen:
                continue
            seen.add(source_id)
            title, url = _text(row.get("title")), _public_url(row.get("permalink"))
            day, end = _local_day(row.get("start_date")), _local_day(row.get("end_date"))
            city, venue = row.get("city") or {}, row.get("venue") or {}
            if not (day and title and url):
                continue
            performers = tuple(name for artist in row.get("artists", [])
                               if isinstance(artist, dict) and (name := _text(artist.get("name"))))
            yield Event(
                "Wegow / Bilbao", source_id, day, title, performers,
                _text(venue.get("name")), _text(city.get("name")),
                _country(city.get("iso_code") or city.get("country")),
                _text(city.get("administrative_division")) or None, url,
                starts_at=_text(row.get("start_date")) or None,
                ends_on=end if end and end > day else None,
            )
        if not payload.get("next_page"):
            return
        if not rows:
            raise SourceError("Wegow returned an empty page with more results pending")
    raise SourceError("Wegow exceeded the ten-page import limit")


def _fanmusicfest(today: date, until: date) -> Iterator[Event]:
    page_url = FANMUSICFEST
    visited, seen = set(), set()
    failed = 0
    details = 0
    for _ in range(MAX_PAGES):
        visited.add(page_url)
        page = _read(page_url)
        nodes = _event_nodes(_jsonld_nodes(page))
        if not nodes:
            raise SourceError("Could not find FanMusicFest festival metadata")
        for node in nodes:
            event = _schema_event(node, page_url, {"name": "FanMusicFest"})
            if not event or event.source_id in seen or event.country != "ES":
                continue
            seen.add(event.source_id)
            if event.date > until or (event.ends_on or event.date) < today:
                continue
            if not event.performers and urlsplit(event.url).hostname == "fanmusicfest.com":
                if details >= 50:
                    yield event
                    raise SourceError("FanMusicFest exceeded the fifty-detail-page import limit")
                details += 1
                try:
                    candidates = _event_nodes(_jsonld_nodes(_read(event.url)))
                    found = False
                    for candidate in candidates:
                        if _public_url(candidate.get("url"), event.url) == event.url:
                            event = _schema_event(candidate, event.url, {"name": "FanMusicFest"})
                            found = True
                            break
                    if not found:
                        failed += 1
                except SourceError:
                    failed += 1
            if event:
                yield event
        next_url = _public_url(_page_data(page).next_url, page_url)
        if not next_url:
            break
        if urlsplit(next_url).hostname != "fanmusicfest.com" or next_url in visited:
            raise SourceError("FanMusicFest returned an invalid or repeated next-page link")
        page_url = next_url
    else:
        raise SourceError("FanMusicFest exceeded the ten-page import limit")
    if failed:
        raise SourceError(f"Could not read lineups on {failed} festival detail page(s)")


def _fever_day(label: str, url: str, today: date) -> date | None:
    label = _plain(label).upper()
    match = re.search(r"\b([LMXJVSD])\s*(\d{1,2})\s+([A-Z]+)(?:\s+(\d{4}))?", label)
    if not match:
        return None
    weekday, day, month_name, year = match.groups()
    month = _MONTHS.get(month_name.lower())
    if not month:
        return None
    linked = re.search(r"\b(\d{2})-(\d{2})-(\d{4})\b", urlsplit(url).path)
    if linked and (int(linked[1]), int(linked[2])) == (int(day), month):
        year = linked[3]
    candidates = []
    for candidate_year in [int(year)] if year else [today.year - 1, today.year, today.year + 1]:
        try:
            candidate = date(candidate_year, month, int(day))
        except ValueError:
            continue
        if candidate.weekday() == "LMXJVSD".index(weekday) and (year or abs((candidate - today).days) <= 180):
            candidates.append(candidate)
    return candidates[0] if len(candidates) == 1 else None


def _fever_official(today: date) -> Iterator[Event]:
    page = _read(FEVER_OFFICIAL)
    cards = re.findall(
        r'<a\b[^>]*href="([^"]+)"[^>]*>\s*<img\b[^>]*>\s*</a>\s*'
        r'(<strong\b(?:(?!<br).)*?)<br\s*/?>\s*<strong\b[^>]*>(.*?)</strong>',
        page, re.S | re.I,
    )
    if not cards:
        raise SourceError("Could not find the official Fever agenda")
    for raw_url, label, headline in cards:
        url = _public_url(unescape(raw_url), FEVER_OFFICIAL)
        if not url:
            continue
        parts = urlsplit(url)
        query = urlencode([(key, value) for key, value in parse_qsl(parts.query)
                           if not key.startswith("utm_") and key not in {"fbclid", "gclid"}])
        url = urlunsplit((parts.scheme, parts.netloc, parts.path, query, ""))
        day, title = _fever_day(label, url, today), _plain(headline)
        if day and title:
            yield Event(
                "Fever / Official", f"{day.isoformat()}:{title}", day, title, (),
                "Santana 27", "Bilbao", "ES", "Bizkaia", url,
            )


def agenda_jobs(settings: dict, today: date, until: date) -> list[tuple[str, Callable]]:
    jobs = []
    adapters = [
        ("bizkaianow", "Bizkaia Now / Euskadi Now", lambda: _bizkaianow(today, until)),
        ("jacksonlive", "JacksOnLive / Bizkaia", _jacksonlive),
        ("wegow", "Wegow / Bilbao", lambda: _wegow(today, until)),
        ("fanmusicfest", "FanMusicFest", lambda: _fanmusicfest(today, until)),
        ("fever_official", "Fever / Official", lambda: _fever_official(today)),
    ]
    for key, name, adapter in adapters:
        if settings.get(key):
            jobs.append((name, adapter))
    calendars = [
        ("bandsintown_bilbao", {"name": "Bandsintown / Bilbao", "url": "https://www.bandsintown.com/c/bilbao-spain"}),
        ("resident_advisor", {"name": "Resident Advisor / Bilbao", "url": "https://ra.co/events/es/bilbao"}),
        ("fourvenues_sonora", {"name": "Fourvenues / Sala Sonora", "url": "https://site.fourvenues.com/es/sala-sonora",
                               "venue": "Sala Sonora", "city": "Erandio", "province": "Bizkaia", "country": "ES"}),
    ]
    for key, config in calendars:
        if settings.get(key):
            jobs.append((config["name"], lambda config=config: _jsonld({**config, "listing": True})))
    return jobs
