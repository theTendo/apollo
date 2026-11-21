"""Resolve tour locations from publisher coordinates or the offline city index."""

import gzip
import json
import logging
import re
from collections import defaultdict
from functools import cache, lru_cache
from pathlib import Path
from typing import NamedTuple

from .geography import place_key

_CATALOG_PATH = Path(__file__).with_name("data") / "tour-cities.json.gz"
_COUNTRY_ALIASES = {
    "uk": "GB", "united kingdom": "GB", "great britain": "GB",
    "czech republic": "CZ", "turkey": "TR", "espana": "ES", "netherlands": "NL",
    "united states of america": "US", "south korea": "KR",
}
# GeoNames localities outside the cities500 extract.
_LOCALITIES = {
    ("AU", "moore park"): (-33.8956, 151.2221),
    ("ES", "almassera"): (39.5153, -0.3487),
    ("IT", "lido di camaiore"): (43.9001, 10.2269),
}
# Published venue addresses disambiguate metro names in older snapshots.
_VENUE_LOCATIONS = {
    ("AR", "san isidro", "hipodromo de san isidro"): ("San Isidro", "01"),
    ("AU", "claremont", "robinson pavilion claremont showground"): ("Claremont", "08"),
    ("CL", "huechuraba", "parque ciudad empresarial"): ("Santiago", ""),
    ("MX", "riviera maya", "hard rock hotel riviera maya"): ("Puerto Aventuras", ""),
    ("US", "cleveland", "globe iron"): ("Cleveland", "OH"),
    ("US", "columbus", "skully s"): ("Columbus", "OH"),
    ("US", "columbus", "the bluestone"): ("Columbus", "OH"),
    ("US", "george", "the gorge"): ("George", "WA"),
    ("US", "hollywood", "avalon"): ("Hollywood", "CA"),
    ("US", "madison", "the sylvee"): ("Madison", "WI"),
    ("US", "portland", "realm pdx"): ("Portland", "OR"),
    ("US", "roswell", "twistflower nuclear missile silo"): ("Roswell", "NM"),
}


class City(NamedTuple):
    lat: float
    lon: float
    region: str
    population: int


def coordinates(lat: object, lon: object) -> tuple[float, float] | None:
    if type(lat) not in {int, float, str} or type(lon) not in {int, float, str}:
        return None
    try:
        point = float(lat), float(lon)
    except (ValueError, OverflowError):
        return None
    if -90 <= point[0] <= 90 and -180 <= point[1] <= 180:
        return point
    return None


@cache
def _catalog() -> dict:
    try:
        with gzip.open(_CATALOG_PATH, "rt", encoding="utf-8") as data:
            return json.load(data)
    except (OSError, EOFError, ValueError):
        logging.getLogger("apollo").exception("Could not open the tour city catalog.")
        return {"countries": {}, "us_states": {}, "cities": {}}


@cache
def _country_cities(country: str) -> tuple[dict[str, list[City]], dict[str, list[City]]]:
    primary, alternates = defaultdict(list), defaultdict(list)
    for name, lat, lon, region, population, aliases in _catalog()["cities"].get(country, []):
        city = City(lat, lon, region, population)
        primary[name].append(city)
        for alias in aliases:
            alternates[alias].append(city)
    return primary, alternates


@lru_cache(maxsize=4096)
def _city_coordinates(city: str, country_code: str, region: str) -> tuple[float, float] | None:
    # Songkick sometimes appends a metro abbreviation to its city label.
    name = place_key(re.sub(r"\s*\([^)]*\)\s*$", "", city))
    if point := _LOCALITIES.get((country_code, name)):
        return point
    primary, alternates = _country_cities(country_code)
    region_code = region if region.isdecimal() else ""
    if region and country_code == "US":
        region_key = place_key(region)
        region_code = _catalog()["us_states"].get(region_key, region_key.upper().removeprefix("US "))
    if region_code:
        exact = [match for match in primary.get(name, []) if match.region == region_code]
        matches = exact or [match for match in alternates.get(name, []) if match.region == region_code]
    else:
        matches = primary.get(name) or alternates.get(name, [])
    if not matches:
        return None
    first, *other = sorted(matches, key=lambda match: match.population, reverse=True)
    if other:
        same_area = all(abs(first.lat - match.lat) <= 0.35 and abs(first.lon - match.lon) <= 0.35
                        for match in other)
        dominant = first.population >= max(10_000, 10 * other[0].population)
        if not same_area and not dominant:
            return None
    return first.lat, first.lon


def event_location(event: dict) -> dict:
    point = event.get("coordinates")
    if isinstance(point, (list, tuple)) and len(point) == 2:
        if precise := coordinates(*point):
            return {"coordinates": precise, "location_precision": "venue"}
    city, country = event.get("city"), event.get("country")
    if isinstance(city, str) and city and isinstance(country, str) and country:
        country_key = place_key(country)
        country_code = _COUNTRY_ALIASES.get(country_key) or _catalog()["countries"].get(country_key)
        if not country_code:
            return {}
        region = event.get("region")
        region = region if isinstance(region, str) else ""
        venue = event.get("venue")
        location_key = (country_code, place_key(city), place_key(venue) if isinstance(venue, str) else "")
        if not region and location_key in _VENUE_LOCATIONS:
            city, region = _VENUE_LOCATIONS[location_key]
        if approximate := _city_coordinates(city, country_code, region):
            return {"coordinates": approximate, "location_precision": "city"}
    return {}
