"""Match explicitly billed performers to verified Ampache artists."""

import re
from collections import defaultdict
from collections.abc import Collection
from dataclasses import dataclass
from datetime import date

from .geography import is_in_bizkaia, is_in_spain, normalized, place_key
from .sources import Event, SourceArtist


@dataclass(frozen=True)
class TrackedArtist:
    source_artist: SourceArtist
    country: str

    @property
    def identity(self) -> str:
        return self.source_artist.mbid or f"ampache:{self.source_artist.id}"


_EXCLUDED_TITLES = re.compile(r"\b(tribute|tributo|homenaje a|cover band|cancelad[oa]|cancell?ed)\b")
_TICKET_LABEL = re.compile(r"^(?:entradas(?: para)? |concierto de )", re.IGNORECASE)
_BILLING_SEPARATOR = re.compile(r"\s+(?:\+|×|feat\.?|ft\.?)\s+", re.IGNORECASE)


def title_credits(title: str, tracked_names: Collection[str]) -> tuple[str, ...]:
    title = _TICKET_LABEL.sub("", title.strip()).strip()
    if normalized(title) in tracked_names:
        return (title,)
    # Venue calendars sometimes append a date, city, or tour name to an artist bill.
    bill = re.split(r"\s+\(|\s+[-–—]\s+", title, maxsplit=1)[0]
    if normalized(bill) in tracked_names:
        return (bill,)
    return tuple(_BILLING_SEPARATOR.split(bill))


def match_events(
    artists: list[TrackedArtist], events: list[Event], today: date, until: date
) -> list[tuple[TrackedArtist, Event]]:
    by_id = {artist.source_artist.id: artist for artist in artists}
    by_name: dict[str, dict[str, TrackedArtist]] = defaultdict(dict)
    for artist in artists:
        for name in (artist.source_artist.name, *artist.source_artist.aliases):
            by_name[normalized(name)][artist.identity] = artist

    matches = []
    for event in events:
        last_day = event.ends_on or event.date
        if last_day < today or event.date > until or not is_in_spain(event.country):
            continue
        if _EXCLUDED_TITLES.search(place_key(event.title)):
            continue

        candidates = {}
        if event.artist_id:
            artist = by_id.get(event.artist_id)
            if artist:
                candidates[artist.identity] = artist
        performers = event.performers
        if not performers and not event.artist_id:
            performers = title_credits(event.title, by_name)
        for performer in performers:
            named = by_name.get(normalized(performer), {})
            if len(named) == 1:
                candidates.update(named)

        for artist in candidates.values():
            if artist.country != "ES" or is_in_bizkaia(event.city, event.province):
                matches.append((artist, event))
    return matches
