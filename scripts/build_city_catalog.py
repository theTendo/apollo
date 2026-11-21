"""Build Apollo's offline city index from a downloaded geonamescache wheel."""

import gzip
import json
import sys
from collections import defaultdict
from pathlib import Path
from zipfile import ZipFile

from apollo.geography import place_key


def build(wheel: Path, output: Path) -> None:
    with ZipFile(wheel) as archive:
        countries = json.loads(archive.read("geonamescache/data/countries.json"))
        states = json.loads(archive.read("geonamescache/data/us_states.json"))
        cities = json.loads(archive.read("geonamescache/data/cities500.json"))

    index = defaultdict(list)
    for row in cities.values():
        name = place_key(row["name"])
        if not name:
            continue
        aliases = {place_key(alias) for alias in row["alternatenames"]}
        aliases = sorted(alias for alias in aliases - {name} if len(alias) >= 4 and alias.isascii())
        index[row["countrycode"]].append([
            name, round(row["latitude"], 4), round(row["longitude"], 4),
            row["admin1code"], row["population"], aliases,
        ])
    catalog = {
        "countries": {place_key(value): row["iso"] for row in countries.values()
                      for value in (row["name"], row["iso"], row["iso3"])},
        "us_states": {place_key(row["name"]): row["code"] for row in states.values()},
        "cities": index,
    }
    output.write_bytes(gzip.compress(
        json.dumps(catalog, ensure_ascii=False, separators=(",", ":"), sort_keys=True).encode(),
        mtime=0,
    ))


if __name__ == "__main__":
    if len(sys.argv) != 2:
        raise SystemExit("Usage: python3 -m scripts.build_city_catalog /path/to/geonamescache.whl")
    build(Path(sys.argv[1]), Path("apollo/data/tour-cities.json.gz"))
