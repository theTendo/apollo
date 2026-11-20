"""Verify artist identities and resolve their associated countries via MusicBrainz."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from http.client import HTTPException
import json
import time
from typing import TYPE_CHECKING
import unicodedata
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from uuid import UUID

if TYPE_CHECKING:
    from .ampache import AmpacheArtist


_MUSICBRAINZ_API = "https://musicbrainz.org/ws/2"
_MIN_REQUEST_INTERVAL = 1.05
_THROTTLED_REQUEST_INTERVAL = 2.2
_THROTTLE_STATUS = (429, 503)
_MAX_RETRIES = 2
_MAX_RETRY_WAIT = 30
_SEARCH_LIMIT = 100
_PERFORMER_TYPES = ("Person", "Group", "Orchestra", "Choir", "Character")
_PLACEHOLDER_NAMES = frozenset({
    "[anonymous]", "[data]", "[dialogue]", "[no artist]", "[traditional]", "[unknown]",
    "musicbrainz test artist", "unknown artist", "various artists",
})
# ISO 3166-1 alpha-2 assignments from the IANA Time Zone Database's iso3166.tab.
_COUNTRY_CODES = frozenset("""
    AD AE AF AG AI AL AM AO AQ AR AS AT AU AW AX AZ BA BB BD BE BF BG BH BI BJ BL BM BN BO BQ BR BS
    BT BV BW BY BZ CA CC CD CF CG CH CI CK CL CM CN CO CR CU CV CW CX CY CZ DE DJ DK DM DO DZ EC EE
    EG EH ER ES ET FI FJ FK FM FO FR GA GB GD GE GF GG GH GI GL GM GN GP GQ GR GS GT GU GW GY HK HM
    HN HR HT HU ID IE IL IM IN IO IQ IR IS IT JE JM JO JP KE KG KH KI KM KN KP KR KW KY KZ LA LB LC
    LI LK LR LS LT LU LV LY MA MC MD ME MF MG MH MK ML MM MN MO MP MQ MR MS MT MU MV MW MX MY MZ NA
    NC NE NF NG NI NL NO NP NR NU NZ OM PA PE PF PG PH PK PL PM PN PR PS PT PW PY QA RE RO RS RU RW
    SA SB SC SD SE SG SH SI SJ SK SL SM SN SO SR SS ST SV SX SY SZ TC TD TF TG TH TJ TK TL TM TN TO
    TR TT TV TW TZ UA UG UM US UY UZ VA VC VE VG VI VN VU WF WS YE YT ZA ZM ZW
""".split())


@dataclass(frozen=True)
class Origin:
    country: str | None
    mbid: str | None
    status: str
    aliases: tuple[str, ...] = ()

    @property
    def is_spanish(self) -> bool | None:
        return self.country == "ES" if self.country else None


class OriginError(RuntimeError):
    """A MusicBrainz failure that should be retried on a later run."""


def _name_key(value: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", value).casefold().split())


def _country_code(value: object) -> str | None:
    if isinstance(value, str):
        code = value.strip().upper()
        if code in _COUNTRY_CODES:
            return code
    return None


def _area_country(area: object) -> str | None:
    if not isinstance(area, dict):
        return None
    codes = area.get("iso-3166-1-codes")
    if isinstance(codes, list) and len(codes) == 1:
        return _country_code(codes[0])
    return None


def _mbid(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    try:
        identifier = UUID(value)
    except ValueError:
        return None
    return str(identifier) if identifier.int else None


def _retry_after(value: str | None) -> float:
    if not value:
        return 0
    try:
        return max(0, int(value))
    except ValueError:
        pass
    try:
        retry_at = parsedate_to_datetime(value)
        if retry_at.tzinfo is None:
            retry_at = retry_at.replace(tzinfo=timezone.utc)
        return max(0, (retry_at - datetime.now(timezone.utc)).total_seconds())
    except (TypeError, ValueError, OverflowError):
        return 0


def _unique_aliases(name: str, candidates: tuple[str, ...]) -> tuple[str, ...]:
    seen = {_name_key(name), ""}
    aliases = []
    for candidate in candidates:
        key = _name_key(candidate)
        if key not in seen:
            aliases.append(candidate.strip())
            seen.add(key)
    return tuple(aliases)


def _names_match(name: str, candidate: dict) -> bool:
    names = [candidate["name"]]
    aliases = candidate.get("aliases")
    if isinstance(aliases, list):
        for alias in aliases:
            if (
                isinstance(alias, dict)
                and isinstance(alias.get("name"), str)
                and alias.get("type") in (None, "Artist name")
            ):
                names.append(alias["name"])
    return any(_name_key(value) == name for value in names)


class OriginResolver:
    def __init__(self, user_agent: str, *, timeout: float = 20):
        self.user_agent = user_agent
        self.timeout = timeout
        self._request_interval = _MIN_REQUEST_INTERVAL
        self._next_request = 0.0
        self._paused = False

    def resolve(self, artist: AmpacheArtist, override: dict | None = None) -> Origin:
        override = override or {}
        exclude = override.get("exclude", False)
        if not isinstance(exclude, bool):
            raise ValueError("Artist override exclude must be true or false.")
        if exclude:
            return Origin(None, None, "excluded")

        aliases = override.get("aliases", [])
        if not isinstance(aliases, (list, tuple)) or any(
            not isinstance(alias, str) or not alias.strip() for alias in aliases
        ):
            raise ValueError("Artist override aliases must be a list of nonempty names.")
        manual_aliases = _unique_aliases(artist.name, tuple(aliases))

        raw_mbid = override.get("mbid", artist.mbid)
        mbid = _mbid(raw_mbid)
        if "mbid" in override and mbid is None:
            raise ValueError("Artist override MBID must be a UUID.")
        if "country" in override:
            country = _country_code(override["country"])
            if country is None:
                raise ValueError("Artist override country must be an ISO 3166-1 alpha-2 code.")
            return Origin(country, mbid, "verified", manual_aliases)

        if mbid is not None:
            candidate = self._get(f"artist/{mbid}", missing_ok=True)
            return self._origin(artist.name, candidate, manual_aliases, known_identity=True)

        name = _name_key(artist.name)
        if not name or name in _PLACEHOLDER_NAMES or artist.matches_genre:
            return Origin(None, None, "unresolved")

        escaped_name = artist.name.strip().replace("\\", "\\\\").replace('"', '\\"')
        payload = self._get(
            "artist",
            query=f'artistaccent:"{escaped_name}" OR alias:"{escaped_name}"',
            limit=_SEARCH_LIMIT,
        )
        if payload is None:
            raise OriginError("MusicBrainz did not return an artist search response.")
        results = payload.get("artists")
        count = payload.get("count")
        if not isinstance(count, int) or not isinstance(results, list) or count < len(results):
            raise OriginError("MusicBrainz returned an invalid artist search response.")
        if any(not isinstance(row, dict) or not isinstance(row.get("name"), str) for row in results):
            raise OriginError("MusicBrainz returned an invalid artist search result.")
        if count > len(results):
            return Origin(None, None, "ambiguous")

        matches = [row for row in results if _names_match(name, row)]
        if len(matches) > 1:
            return Origin(None, None, "ambiguous")
        return self._origin(artist.name, matches[0] if matches else None, manual_aliases)

    def _get(self, resource: str, *, missing_ok: bool = False, **parameters) -> dict | None:
        if not self.user_agent.strip():
            raise OriginError("MusicBrainz needs a User-Agent with contact information.")

        query = urlencode({"fmt": "json", **parameters})
        request = Request(
            f"{_MUSICBRAINZ_API}/{resource}?{query}",
            headers={"User-Agent": self.user_agent, "Accept": "application/json"},
        )
        for attempt in range(_MAX_RETRIES + 1):
            self._wait_for_turn()
            try:
                with urlopen(request, timeout=self.timeout) as response:
                    payload = json.load(response)
                break
            except HTTPError as error:
                retry_header = error.headers.get("Retry-After") if error.headers is not None else None
                error.close()
                if missing_ok and error.code == 404:
                    return None
                throttled = error.code in _THROTTLE_STATUS
                if not throttled or not self._schedule_retry(attempt, retry_header):
                    raise OriginError(f"MusicBrainz request failed with HTTP {error.code}.") from error
            except (OSError, HTTPException, ValueError) as error:
                raise OriginError("MusicBrainz could not be reached or returned invalid JSON.") from error
        if not isinstance(payload, dict):
            raise OriginError("MusicBrainz returned an invalid response.")
        return payload

    def _wait_for_turn(self) -> None:
        if self._paused:
            raise OriginError("MusicBrainz has asked the client to wait before making further requests.")
        delay = self._next_request - time.monotonic()
        if delay > 0:
            time.sleep(delay)
        self._next_request = time.monotonic() + self._request_interval

    def _schedule_retry(self, attempt: int, retry_header: str | None) -> bool:
        self._request_interval = _THROTTLED_REQUEST_INTERVAL
        delay = max(self._request_interval * 2**attempt, _retry_after(retry_header))
        if delay > _MAX_RETRY_WAIT:
            self._paused = True
            return False
        self._next_request = time.monotonic() + delay
        return attempt < _MAX_RETRIES

    @staticmethod
    def _origin(
        name: str,
        candidate: dict | None,
        manual_aliases: tuple[str, ...],
        *,
        known_identity: bool = False,
    ) -> Origin:
        if candidate is None:
            return Origin(None, None, "unresolved")
        canonical_name = candidate.get("name")
        mbid = _mbid(candidate.get("id"))
        if mbid is None or not isinstance(canonical_name, str) or not canonical_name.strip():
            raise OriginError("MusicBrainz returned an invalid artist identity.")
        if _name_key(canonical_name) in _PLACEHOLDER_NAMES:
            return Origin(None, None, "unresolved")
        if not known_identity and candidate.get("type") not in _PERFORMER_TYPES:
            return Origin(None, None, "unresolved")

        country = (
            _country_code(candidate.get("country"))
            or _area_country(candidate.get("area"))
            or _area_country(candidate.get("begin-area"))
        )
        aliases = _unique_aliases(name, (*manual_aliases, canonical_name))
        return Origin(country, mbid, "verified" if country else "unknown_country", aliases)
