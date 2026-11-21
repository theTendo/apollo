"""Public concert listings and credentialed event providers."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from html import unescape
from html.parser import HTMLParser
import hashlib
import json
import os
import re
import time
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode, urljoin, urlsplit
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

from .geography import is_in_bizkaia, place_key

USER_AGENT = "Apollo/1.0 (personal concert calendar)"
TIMEOUT = 12
MAX_RESPONSE = 20_000_000
KULTURKLIK = (
    "https://opendata.euskadi.eus/contenidos/ds_eventos/"
    "agenda_cultura_euskadi/es_kultura/adjuntos/kulturklik.json"
)
TICKETMASTER = "https://app.ticketmaster.com/discovery/v2/events.json"
BANDSINTOWN = "https://rest.bandsintown.com/artists/"
FEVER = "https://kulturalive.com/es/salas/santana-27-fever"
FEVER_AGENDA = "https://kulturalive.com/es/agenda?venue=santana-27-fever"
SONORA = "https://www.euskalherrikoteknoa.eu/recintos/sala-sonora/"
MYTHO = "https://app.futuratickets.com/es/agenda/recinto/sala-mytho-bilbao-bilbao"
CRYSTAL = "https://elcrystalbilbao.com/"
BBK = "https://bilbaobbklive.com/en/lineup/"
LAST_TOUR = "https://lasttour.org/es/agenda/"
MADRID = ZoneInfo("Europe/Madrid")


@dataclass(frozen=True)
class Event:
    source: str
    source_id: str
    date: date
    title: str
    performers: tuple[str, ...]
    venue: str
    city: str
    country: str
    province: str | None
    url: str
    artist_id: str | None = None
    starts_at: str | None = None
    ends_on: date | None = None


@dataclass(frozen=True)
class SourceArtist:
    id: str
    name: str
    aliases: tuple[str, ...]
    mbid: str | None


@dataclass
class SourceResult:
    name: str
    events: list[Event]
    error: str | None = None
    key: str = ""


@dataclass(frozen=True)
class SourceJob:
    key: str
    name: str
    default_enabled: bool
    events: Callable[[], Iterator[Event]]

    def enabled(self, overrides: dict[str, bool]) -> bool:
        return overrides.get(self.key, self.default_enabled)


class SourceError(Exception):
    """An upstream failure with a message safe for logs and email."""


def _read(url: str) -> str:
    request = Request(url, headers={"User-Agent": USER_AGENT})
    for attempt in range(2):
        try:
            with urlopen(request, timeout=TIMEOUT) as response:
                body = response.read(MAX_RESPONSE + 1)
                encoding = response.headers.get_content_charset() or "utf-8-sig"
            break
        except HTTPError as exc:
            retry_after = exc.headers.get("Retry-After") if exc.headers else None
            exc.close()
            if attempt == 0 and exc.code in {500, 502, 503, 504} and not retry_after:
                time.sleep(1)
                continue
            raise SourceError(f"HTTP {exc.code}") from None
        except (URLError, OSError, ValueError) as exc:
            cause = exc.reason if isinstance(exc, URLError) else exc
            if attempt == 0 and isinstance(cause, TimeoutError):
                time.sleep(1)
                continue
            raise SourceError("Could not connect to the source") from None

    if len(body) > MAX_RESPONSE:
        raise SourceError("Response exceeded the size limit")
    try:
        return body.decode(encoding)
    except (LookupError, UnicodeError):
        raise SourceError("Could not decode the response") from None


def _json(url: str, **params: object) -> dict | list:
    try:
        return json.loads(_read(f"{url}?{urlencode(params)}" if params else url))
    except json.JSONDecodeError:
        raise SourceError("Expected a JSON response") from None


def _text(value: object) -> str:
    return " ".join(value.split()) if isinstance(value, str) else ""


def _day(value: object) -> date | None:
    if not isinstance(value, str):
        return None
    try:
        return date.fromisoformat(value[:10])
    except ValueError:
        return None


def _local_day(value: object) -> date | None:
    """Use the Spanish calendar day for timestamps with an explicit offset."""
    if isinstance(value, str) and "T" in value:
        try:
            stamp = datetime.fromisoformat(value)
            return stamp.astimezone(MADRID).date() if stamp.tzinfo else stamp.date()
        except ValueError:
            return None
    return _day(value)


def _catalog_day(value: object) -> date | None:
    try:
        return datetime.strptime(_text(value), "%d/%m/%Y").date()
    except ValueError:
        return None


def _public_url(value: object, base: str = "") -> str:
    text = _text(value)
    if not text:
        return ""
    try:
        url = urljoin(base, text)
        parts = urlsplit(url)
        if parts.scheme in {"http", "https"} and parts.hostname and parts.username is None:
            return url
    except ValueError:
        pass
    return ""


def _country(value: object) -> str:
    if isinstance(value, dict):
        value = value.get("identifier") or value.get("name")
    text = _text(value).upper()
    return {"SPAIN": "ES", "ESPAÑA": "ES", "ESP": "ES", "FRANCIA": "FR"}.get(text, text)


def _secret(variable: object) -> str:
    name = _text(variable)
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name):
        raise SourceError("A valid credential environment variable name is required")
    value = os.environ.get(name, "").strip()
    if not value:
        raise SourceError(f"Credential environment variable {name} is empty")
    return value


def _kulturklik() -> Iterator[Event]:
    payload = _json(KULTURKLIK)
    if not isinstance(payload, list) or (
        payload and (not isinstance(payload[0], dict) or "eventType" not in payload[0])
    ):
        raise SourceError("Unexpected Kulturklik catalog format")

    for row in payload:
        if not isinstance(row, dict):
            continue
        if row.get("eventType") not in {"Concierto", "Festivales (Gazteinformazioa)"}:
            continue
        if row.get("eventOnLine") in {"Si", "Sí", "Bai"}:
            continue
        day = _catalog_day(row.get("eventStartDate"))
        title = _text(row.get("documentName"))
        url = _public_url(row.get("friendlyUrl"))
        if not (day and title and url):
            continue
        end = _catalog_day(row.get("eventEndDate"))
        # The catalog supplies a calendar day and an optional free-text time.
        yield Event(
            "Kulturklik", url, day, title, (),
            _text(row.get("eventLocationName") or row.get("placename") or row.get("eventWhere")),
            _text(row.get("eventTownName") or row.get("municipality")),
            _country(row.get("eventCountryName") or row.get("country")),
            _text(row.get("eventTerritoryName") or row.get("territory")) or None,
            url,
            ends_on=end if end and end > day else None,
        )


def _ticketmaster_pages(key: str, start: date, end: date) -> Iterator[dict]:
    parameters = {
        "apikey": key,
        "countryCode": "ES",
        "classificationName": "music",
        "locale": "*",
        "includeTBA": "no",
        "includeTBD": "no",
        "startDateTime": f"{start - timedelta(days=1)}T22:00:00Z",
        "endDateTime": f"{end + timedelta(days=1)}T02:00:00Z",
        "size": 200,
    }
    first = _json(TICKETMASTER, page=0, **parameters)
    if not isinstance(first, dict) or not isinstance(first.get("page"), dict):
        raise SourceError("Unexpected Ticketmaster response format")
    summary = first["page"]
    pages = summary.get("totalPages")
    total = summary.get("totalElements", 0)
    if not isinstance(pages, int) or pages < 0:
        raise SourceError("Unexpected Ticketmaster pagination metadata")
    # The Discovery API caps deep paging at 1,000 results.
    if pages > 5 or (isinstance(total, int) and total > 1000):
        if start >= end:
            raise SourceError("Ticketmaster's search limit was exceeded for one day")
        middle = start + (end - start) // 2
        yield from _ticketmaster_pages(key, start, middle)
        yield from _ticketmaster_pages(key, middle + timedelta(days=1), end)
        return

    for page in range(pages):
        body = first if page == 0 else _json(TICKETMASTER, page=page, **parameters)
        if not isinstance(body, dict):
            raise SourceError("Unexpected Ticketmaster response format")
        rows = body.get("_embedded", {}).get("events")
        if not isinstance(rows, list):
            raise SourceError("Ticketmaster returned an incomplete event page")
        yield from rows


def _ticketmaster(key: str, start: date, end: date) -> Iterator[Event]:
    seen: set[str] = set()
    for row in _ticketmaster_pages(key, start, end):
        dates = row.get("dates", {})
        status = dates.get("status", {}).get("code")
        if status in {"cancelled", "canceled", "postponed"}:
            continue
        date_data = dates.get("start", {})
        day = _day(date_data.get("localDate"))
        source_id = _text(row.get("id"))
        url = _public_url(row.get("url"))
        embedded = row.get("_embedded", {})
        performers = tuple(
            name for artist in embedded.get("attractions", [])
            if (name := _text(artist.get("name")))
        )
        if not (day and source_id and url and performers) or source_id in seen:
            continue
        venues = embedded.get("venues", [])
        venue = next(
            (place for place in venues if place.get("country", {}).get("countryCode") == "ES"),
            None,
        )
        if not venue:
            continue
        seen.add(source_id)
        yield Event(
            "Ticketmaster", source_id, day, _text(row.get("name")), performers,
            _text(venue.get("name")), _text(venue.get("city", {}).get("name")),
            "ES", _text(venue.get("state", {}).get("name")) or None, url,
            starts_at=_text(date_data.get("dateTime")) or None,
        )


def _bandsintown(mapping: dict, valid_ids: set[str]) -> Iterator[Event]:
    artist_id = _text(mapping.get("artist_id"))
    provider_artist = _text(mapping.get("artist"))
    if artist_id not in valid_ids or not provider_artist:
        raise SourceError("Bandsintown entry must name a tracked Ampache ID and provider artist")
    key = _secret(mapping.get("app_id_env"))
    path = f"{BANDSINTOWN}{quote(provider_artist, safe='')}/events/"
    rows = _json(path, app_id=key, date="upcoming")
    if not isinstance(rows, list):
        raise SourceError("Unexpected Bandsintown response format")
    for row in rows:
        venue = row.get("venue", {})
        start = _text(row.get("datetime"))
        day = _day(start)
        url = _public_url(row.get("url"))
        event_id = str(row.get("id") or "")
        if not (event_id and day and url) or row.get("streaming_event"):
            continue
        yield Event(
            "Bandsintown", event_id, day, _text(row.get("title")) or provider_artist,
            tuple(name for value in row.get("lineup", []) if (name := _text(value))),
            _text(venue.get("name")), _text(venue.get("city")),
            _country(venue.get("country")), _text(venue.get("region")) or None, url,
            artist_id=artist_id, starts_at=start if "T" in start else None,
        )


class _JsonLd(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.documents: list[object] = []
        self._script: list[str] | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "script" and dict(attrs).get("type") == "application/ld+json":
            self._script = []

    def handle_data(self, data: str) -> None:
        if self._script is not None:
            self._script.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag == "script" and self._script is not None:
            script = "".join(self._script)
            self._script = None
            try:
                self.documents.append(json.loads(script))
            except json.JSONDecodeError:
                pass


def _nodes(value: object) -> Iterator[dict]:
    if isinstance(value, dict):
        yield value
        for term, child in value.items():
            if term != "@context":
                yield from _nodes(child)
    elif isinstance(value, list):
        for child in value:
            yield from _nodes(child)


def _schema_types(value: object) -> set[str]:
    values = value if isinstance(value, list) else [value]
    return {_text(kind).rstrip("/").rsplit("/", 1)[-1] for kind in values}


def _jsonld_nodes(page: str) -> list[dict]:
    parser = _JsonLd()
    parser.feed(page)
    parser.close()
    return list(_nodes(parser.documents))


def _schema_event(item: dict, page_url: str, settings: dict) -> Event | None:
    name = _text(settings["name"])
    title = _text(item.get("name"))
    day = _local_day(item.get("startDate"))
    if not (title and day):
        return None
    blocked = {"EventCancelled", "EventPostponed", "EventMovedOnline"}
    if _schema_types(item.get("eventStatus")) & blocked:
        return None
    if "OnlineEventAttendanceMode" in _schema_types(item.get("eventAttendanceMode")):
        return None
    location = item.get("location", {})
    if isinstance(location, list):
        location = next((item for item in location if isinstance(item, dict)), {})
    if not isinstance(location, dict):
        location = {}
    if "VirtualLocation" in _schema_types(location.get("@type")):
        return None
    address = location.get("address", {})
    if not isinstance(address, dict):
        address = {}
    performers = item.get("performer", item.get("performers", []))
    if not isinstance(performers, list):
        performers = [performers]
    names = tuple(
        value for performer in performers
        if (value := _text(performer.get("name") if isinstance(performer, dict) else performer))
    )
    url = _public_url(item.get("url"), page_url) or page_url
    identifier = _text(item.get("@id")) or f"{url}#{day.isoformat()}:{title}"
    end = _local_day(item.get("endDate"))
    return Event(
        name, identifier, day, title, names,
        _text(location.get("name")) or _text(settings.get("venue")),
        _text(address.get("addressLocality")) or _text(settings.get("city")),
        _country(address.get("addressCountry")) or _country(settings.get("country")),
        _text(address.get("addressRegion")) or _text(settings.get("province")) or None,
        url,
        starts_at=_text(item.get("startDate")) if "T" in _text(item.get("startDate")) else None,
        ends_on=end if end and end > day else None,
    )


def _listing_urls(nodes: list[dict], url: str) -> list[str]:
    origin = urlsplit(url).netloc
    candidates: dict[str, None] = {}
    for node in nodes:
        if "ItemList" not in _schema_types(node.get("@type")):
            continue
        entries = node.get("itemListElement", [])
        for entry in entries if isinstance(entries, list) else []:
            if not isinstance(entry, dict):
                continue
            item = entry.get("item")
            raw = entry.get("url") or (item.get("url") if isinstance(item, dict) else item)
            link = _public_url(raw, url)
            if link and urlsplit(link).netloc == origin and link != url:
                candidates[link] = None
    return list(candidates)


def _event_nodes(nodes: list[dict]) -> list[dict]:
    return [
        node for node in nodes
        if _schema_types(node.get("@type")) & {"Event", "MusicEvent", "Festival", "DanceEvent"}
    ]


def _jsonld(settings: dict) -> Iterator[Event]:
    url = _public_url(settings.get("url"))
    name = _text(settings.get("name"))
    if not (url and name):
        raise SourceError("A public URL and a name are required for a JSON-LD source")
    nodes = _jsonld_nodes(_read(url))
    own_events = _event_nodes(nodes)
    for item in own_events:
        if event := _schema_event(item, url, settings):
            yield event
    if not settings.get("listing"):
        if not own_events:
            raise SourceError("No schema.org events in the page")
        return

    has_list = any("ItemList" in _schema_types(node.get("@type")) for node in nodes)
    if not (has_list or own_events):
        raise SourceError("No schema.org event list in the page")
    links = _listing_urls(nodes, url)
    failed = 0
    for link in links[:25]:
        try:
            event_nodes = _event_nodes(_jsonld_nodes(_read(link)))
        except SourceError:
            failed += 1
            continue
        if not event_nodes:
            failed += 1
        for item in event_nodes:
            if event := _schema_event(item, link, settings):
                yield event
    if failed:
        raise SourceError(f"Could not read schema.org events on {failed} linked page(s)")


def _plain(html: str) -> str:
    return _text(unescape(re.sub(r"<[^>]*>", "", html)))


def _fever() -> Iterator[Event]:
    agenda_row = re.compile(r'<li class="agenda-row" data-event-id="([^"]+)">(.*?)</li>', re.S)
    try:
        page = _read(FEVER)
        rows = agenda_row.findall(page)
        if not rows and "venue-programme" not in page:
            raise SourceError("Could not find the Kultura Live venue agenda")
    except SourceError:
        rows = [
            (source_id, row) for source_id, row in agenda_row.findall(_read(FEVER_AGENDA))
            if 'href="/es/salas/santana-27-fever"' in row
        ]
        if not rows:
            raise SourceError("Could not find Santana 27 in the Kultura Live agenda") from None
    for source_id, row in rows:
        start = re.search(r'<time datetime="([^"]+)"', row, re.I)
        headline = re.search(
            r'<h3 class="agenda-row__title"><a href="([^"]+)"[^>]*>(.*?)</a></h3>',
            row, re.S,
        )
        if not (start and headline):
            continue
        stamp = start[1]
        day = _day(stamp)
        if "T" in stamp:
            try:
                day = datetime.fromisoformat(stamp).astimezone(MADRID).date()
            except ValueError:
                pass
        url = _public_url(unescape(headline[1]), FEVER)
        title = _plain(re.sub(r'<span class="visually-hidden">.*?</span>', "", headline[2]))
        if day and title and url:
            yield Event(
                "Kultura Live / Fever", source_id, day, title, (),
                "Santana 27", "Bilbao", "ES", "Bizkaia", url,
                starts_at=stamp if "T" in stamp else None,
            )


def _sonora() -> Iterator[Event]:
    page = _read(SONORA)
    cards = re.findall(
        r'<a href="(/eventos/[^"]+)" class="event-card card"[^>]*>(.*?)</a>',
        page, re.S,
    )
    if not cards:
        raise SourceError("Could not find the Sala Sonora event cards")
    for path, card in cards:
        when = re.search(
            r'<div class="event-card__meta[^"]*"[^>]*>\s*(\d{4}-\d{2}-\d{2})', card,
        )
        title = re.search(r'<h3 class="event-card__title"[^>]*>(.*?)</h3>', card, re.S)
        artists = re.search(r'<p class="event-card__djs"[^>]*>(.*?)</p>', card, re.S)
        day = _day(when[1]) if when else None
        if day and title:
            credits = _plain(artists[1]) if artists else ""
            names = tuple(name for part in credits.split(",") if (name := part.strip()))
            yield Event(
                "Euskal Herriko Teknoa / Sala Sonora", path, day, _plain(title[1]), names,
                "Sala Sonora", "Erandio", "ES", "Bizkaia", urljoin(SONORA, path),
            )


_MONTHS = {
    value: number for number, value in enumerate(
        "enero febrero marzo abril mayo junio julio agosto septiembre octubre noviembre diciembre".split(),
        start=1,
    )
}
_WEEKDAYS = "lunes martes miércoles jueves viernes sábado domingo".split()
_CRYSTAL_DATE = re.compile(
    r"(?P<weekday>lunes|martes|miércoles|jueves|viernes|sábado|domingo)\s+"
    r"(?P<day>\d{1,2})\s+(?:de\s+)?(?P<month>[a-z]+)(?:\s+(?:de\s+)?(?P<year>\d{4}))?",
    re.I,
)

# The promoter includes selected foreign tour stops, so each city needs confirmation.
_LAST_TOUR_SPANISH_CITIES = {
    place_key(city) for city in (
        "A Coruña|Albacete|Alicante|Arganda del Rey|Avilés|Badalona|Barcelona|Bergara|Burgos|"
        "Cáceres|Cádiz|Córdoba|Donostia|El Pto. de Sta. María|El Puerto de Santa María|"
        "Errenteria|Gijón|Girona|Gran Canaria|Granada|Guadalajara|Huelva|Huesca|Iruña-Pamplona|"
        "Jaén|Jerez de la Frontera|La Laguna (Tenerife)|Lanzarote|León|Lleida|Logroño|"
        "Lugo|Madrid|Málaga|Marbella|Murcia|Ourense|Oviedo|Palencia|Palma de Mallorca|"
        "Pamplona|Pamplona-Iruña|Pontevedra|Puerto de Santa María|Salamanca|"
        "San Fernando (Cádiz)|San Sebastián|Santander|Santiago de Compostela|Segovia|Sevilla|"
        "Soria|Tarragona|Tenerife|Teruel|Toledo|Valencia|Valladolid|Vigo|Villabona|Villena|"
        "Vitoria-Gasteiz|Zamora|Zaragoza"
    ).split("|")
}


def _last_tour_days(value: str) -> tuple[date | None, date | None]:
    numeric = re.findall(r"\b\d{1,2}/\d{1,2}/\d{4}\b", value)
    if numeric:
        start, end = _catalog_day(numeric[0]), _catalog_day(numeric[-1])
        return start, end if start and end and end > start else None
    match = re.search(r"\b(\d{1,2}) de ([a-z]+) (?:de )?(\d{4})\b", value, re.I)
    if match:
        month = _MONTHS.get(match[2].lower())
        if month:
            return _catalog_day(f"{match[1]}/{month}/{match[3]}"), None
    return None, None


def _last_tour() -> Iterator[Event]:
    page = _read(LAST_TOUR)
    cards = re.findall(r'<article class="list-item-event[^"]*"[^>]*>(.*?)</article>', page, re.S)
    if not cards:
        raise SourceError("Could not find the Last Tour concert agenda")
    for card in cards:
        card = re.sub(r"<!--.*?-->", "", card, flags=re.S)
        fields = dict(re.findall(r'<span class="(date|city|venue|type)">(.*?)</span>', card, re.S))
        city = _plain(fields.get("city", ""))
        if place_key(city) == "ondarru":
            city = "Ondarroa"
        in_bizkaia = is_in_bizkaia(city, None)
        if not (in_bizkaia or place_key(city) in _LAST_TOUR_SPANISH_CITIES):
            continue
        if place_key(_plain(fields.get("type", ""))) not in {"", "concierto", "festival"}:
            continue
        heading = re.search(r'<h2 class="name"[^>]*>\s*<a href="([^"]+)"[^>]*>(.*?)</a>', card, re.S)
        day, end = _last_tour_days(_plain(fields.get("date", "")))
        if not (day and heading):
            continue
        url = _public_url(unescape(heading[1]), LAST_TOUR)
        title = _plain(re.sub(r"<br\s*/?>", " ", heading[2], flags=re.I))
        if not (url and title) or re.search(r"\b(cancelad[oa]|aplazad[oa])\b", place_key(title)):
            continue
        yield Event(
            "Last Tour", f"{url}#{day.isoformat()}:{city}", day, title, (),
            _plain(fields.get("venue", "")), city, "ES", "Bizkaia" if in_bizkaia else None,
            url, ends_on=end,
        )


def _crystal_day(value: str, today: date) -> date | None:
    match = _CRYSTAL_DATE.fullmatch(value.strip())
    if not match or match["month"].lower() not in _MONTHS:
        return None
    month = _MONTHS[match["month"].lower()]
    years = (int(match["year"]),) if match["year"] else (today.year - 1, today.year, today.year + 1)
    for year in years:
        try:
            candidate = date(year, month, int(match["day"]))
        except ValueError:
            continue
        if candidate.weekday() != _WEEKDAYS.index(match["weekday"].lower()):
            continue
        if match["year"] or abs((candidate - today).days) <= 45:
            return candidate
    return None


def _crystal(today: date) -> Iterator[Event]:
    cards = re.split(r'<div class="event-item\b', _read(CRYSTAL))
    if len(cards) == 1:
        raise SourceError("Could not find the Crystal agenda")
    for card in cards[1:]:
        heading = re.search(r"<h3\b[^>]*>(.*?)</h3>", card, re.S)
        link = re.search(r'<a href="(https://gauticket\.com/s/crystal/e/[^"]+)"', card)
        if not (heading and link):
            continue
        for label in re.findall(r"<span\b[^>]*>([^<>]+)</span>", card[:heading.start()]):
            if day := _crystal_day(_plain(label), today):
                url = _public_url(unescape(link[1]))
                yield Event(
                    "Crystal Bilbao", url, day, _plain(heading[1]), (),
                    "Crystal", "Bilbao", "ES", "Bizkaia", url,
                )
                break


def _bbk() -> Iterator[Event]:
    page = _read(BBK)
    # The festival publishes its current edition's range in the website metadata.
    edition = None
    for node in _jsonld_nodes(page):
        if node.get("@type") == "WebSite":
            edition = re.search(
                r"\b(\d{1,2}(?:/\d{1,2})+)\s*-\s*(\d{1,2})\s*-\s*(\d{4})\b",
                _text(node.get("description")),
            )
            if edition:
                break
    if not edition:
        raise SourceError("Could not read the festival edition dates")
    days = [int(day) for day in edition[1].split("/")]
    try:
        start = date(int(edition[3]), int(edition[2]), min(days))
        end = date(int(edition[3]), int(edition[2]), max(days))
    except ValueError:
        raise SourceError("Could not read the festival edition dates") from None
    acts = re.findall(
        r'<h2\b[^>]*>\s*<a href="([^"]*/line_up/[^"]+)"[^>]*>(.*?)</a>\s*</h2>',
        page, re.S,
    )
    if not acts:
        raise SourceError("Could not find the Bilbao BBK Live artist lineup")
    for link, act in acts:
        url = _public_url(unescape(link), BBK)
        artist = _plain(act)
        if url and artist:
            yield Event(
                "Bilbao BBK Live", f"{start.year}:{url}", start, "Bilbao BBK Live",
                (artist,), "Kobetamendi", "Bilbao", "ES", "Bizkaia", url, ends_on=end,
            )


def _collect(
    name: str, events: Callable[[], Iterator[Event]], today: date, until: date,
) -> SourceResult:
    result = SourceResult(name, [])
    try:
        for event in events():
            if (
                event.country == "ES"
                and event.date <= until
                and (event.ends_on or event.date) >= today
            ):
                result.events.append(event)
    except SourceError as exc:
        result.error = str(exc)
    except (AttributeError, KeyError, TypeError, ValueError):
        result.error = "Unexpected event data"
    return result


def source_jobs(
    settings: dict, today: date, until: date, artists: Iterable[SourceArtist] = (),
) -> list[SourceJob]:
    """List the available scan connectors, including ones excluded by default."""
    local = bool(settings.get("local_agendas"))
    mytho = {
        "name": "Futura Tickets / Sala Mytho", "url": MYTHO, "listing": True,
        "venue": "Sala Mytho", "city": "Bilbao", "country": "ES", "province": "Bizkaia",
    }
    jobs = [
        SourceJob("last_tour", "Last Tour", bool(settings.get("national_agendas")), _last_tour),
        SourceJob("kulturklik", "Kulturklik", bool(settings.get("kulturklik")), _kulturklik),
        SourceJob("kultura_live", "Kultura Live / Fever", local, _fever),
        SourceJob("eh_teknoa_sonora", "Euskal Herriko Teknoa / Sala Sonora", local, _sonora),
        SourceJob("futura_mytho", mytho["name"], local, lambda: _jsonld(mytho)),
        SourceJob("crystal_bilbao", "Crystal Bilbao", local, lambda: _crystal(today)),
        SourceJob("bilbao_bbk_live", "Bilbao BBK Live", local, _bbk),
    ]
    if settings.get("ticketmaster_api_key_env"):
        jobs.append(SourceJob(
            "ticketmaster", "Ticketmaster", True,
            lambda: _ticketmaster(_secret(settings["ticketmaster_api_key_env"]), today, until),
        ))
    ids = {artist.id for artist in artists}
    occurrences: dict[str, int] = {}

    def configured_key(provider: str, entry: dict) -> str:
        # Keep overrides attached to the connector when configuration entries are reordered.
        fingerprint = hashlib.sha256(json.dumps(entry, sort_keys=True, default=str).encode()).hexdigest()[:24]
        base = f"{provider}-{fingerprint}"
        occurrences[base] = occurrences.get(base, 0) + 1
        return f"{base}-{occurrences[base]}"

    for mapping in settings.get("bandsintown", []):
        jobs.append(SourceJob(
            configured_key("bandsintown", mapping), f"Bandsintown ({_text(mapping.get('artist_id'))})", True,
            lambda mapping=mapping: _bandsintown(mapping, ids),
        ))
    for config in settings.get("jsonld", []):
        jobs.append(SourceJob(
            configured_key("jsonld", config), _text(config.get("name")) or "JSON-LD", True,
            lambda config=config: _jsonld(config),
        ))
    from .web_sources import agenda_jobs
    jobs.extend(agenda_jobs(settings, today, until))
    return jobs


def collect_sources(
    settings: dict, artists: list[SourceArtist], today: date, until: date, *,
    overrides: dict[str, bool] | None = None,
) -> list[SourceResult]:
    """Collect enabled providers and keep any events returned before an upstream failure."""
    overrides = overrides or {}
    jobs = [job for job in source_jobs(settings, today, until, artists) if job.enabled(overrides)]

    def collect(job: SourceJob) -> SourceResult:
        result = _collect(job.name, job.events, today, until)
        result.key = job.key
        return result

    with ThreadPoolExecutor(max_workers=4) as executor:
        return list(executor.map(collect, jobs))
