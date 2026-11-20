"""Read artist catalog records from the Ampache JSON API."""

from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from html import unescape
from http.client import HTTPException
import json
import logging
from pathlib import Path
import re
import shlex
import subprocess
import unicodedata
from urllib.error import HTTPError
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener


LOG = logging.getLogger(__name__)
API_VERSION = "6.0.0"
PAGE_SIZE = 200
_MUSICBRAINZ_ID = re.compile(
    r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.I
)
_DOCKER_CATALOG_PREFIX = b"CONCERT_RADAR_CATALOG="
_CONTAINER_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*")
_SSH_TARGET = re.compile(r"(?:[A-Za-z0-9_][A-Za-z0-9_.-]*@)?[A-Za-z0-9][A-Za-z0-9_.:-]*")


@dataclass(frozen=True)
class AmpacheArtist:
    id: str
    name: str
    mbid: str | None
    page_url: str
    matches_genre: bool = False


class AmpacheError(RuntimeError):
    """Ampache could not return a complete artist catalog."""


class _NoRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _label_key(name: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", name).casefold().split())


def _name(row: dict) -> str:
    name = row.get("name")
    return unescape(name).strip() if isinstance(name, str) else ""


def _base_url(base_url: str) -> str:
    try:
        url = urlsplit(base_url.strip())
        if (
            url.scheme not in {"http", "https"}
            or not url.hostname
            or url.username is not None
            or url.query
            or url.fragment
        ):
            raise ValueError
        url.port  # Validate an optional port before creating a request.
    except ValueError:
        raise AmpacheError("AMPACHE_URL must be the Ampache HTTP(S) installation URL.") from None
    return url.geturl().rstrip("/").removesuffix("/index.php")


def _artist_records(base_url: str, rows: Iterable[dict], genres: Iterable[dict]) -> list[AmpacheArtist]:
    genre_names = {_label_key(_name(row)) for row in genres}
    artists = []
    for row in rows:
        name = _name(row)
        if not name:
            continue
        artist_id = str(row["id"])
        raw_mbid = row.get("mbid")
        mbid = raw_mbid.strip().lower() if isinstance(raw_mbid, str) else ""
        query = urlencode({"action": "show", "artist": artist_id})
        artists.append(
            AmpacheArtist(
                id=artist_id,
                name=name,
                mbid=mbid if _MUSICBRAINZ_ID.fullmatch(mbid) else None,
                page_url=f"{base_url}/artists.php?{query}",
                matches_genre=_label_key(name) in genre_names,
            )
        )
    return artists


class AmpacheClient:
    def __init__(self, base_url: str, api_key: str, *, timeout: float = 20):
        self.base_url = _base_url(base_url)
        if not api_key.strip() or any(character.isspace() for character in api_key.strip()):
            raise AmpacheError("AMPACHE_API_KEY must be a valid Ampache user API key.")

        self.endpoint = f"{self.base_url}/server/json.server.php"
        self._api_key = api_key.strip()
        self._timeout = timeout
        self._opener = build_opener(_NoRedirects())

    def _request(self, action: str, token: str, **params: str | int) -> dict:
        body = urlencode({"action": action, "version": API_VERSION, "auth": token, **params})
        request = Request(
            self.endpoint,
            data=body.encode("ascii"),
            headers={
                "Accept": "application/json",
                "Content-Type": "application/x-www-form-urlencoded",
            },
        )

        try:
            try:
                response = self._opener.open(request, timeout=self._timeout)
            except HTTPError as error:
                response = error
            with response:
                http_status = response.code
                body = response.read()
        except (OSError, HTTPException, ValueError):
            raise AmpacheError(
                f"Ampache {action} request failed. Check AMPACHE_URL and connectivity."
            ) from None

        if 300 <= http_status < 400:
            raise AmpacheError(
                "Ampache redirected the API request. Set AMPACHE_URL to the final installation URL."
            )
        try:
            data = json.loads(body)
        except ValueError:
            data = None

        if isinstance(data, dict) and "error" in data:
            details = data["error"]
            code = str(details.get("errorCode", "")) if isinstance(details, dict) else ""
            if code in {"4700", "4701", "4703", "4742"}:
                raise AmpacheError(
                    f"Ampache {action} rejected access ({code}). Check the user key and API/RPC ACL."
                )
            label = code if code.isascii() and code.isdigit() else "unknown"
            raise AmpacheError(f"Ampache {action} returned API error {label}.")

        # Ampache can be configured to force API8, which returns 404 with an empty collection.
        empty_collection = (
            action in {"artists", "genres"}
            and isinstance(data, dict)
            and data.get(action[:-1]) == []
        )
        if http_status != 200 and not (http_status == 404 and empty_collection):
            raise AmpacheError(f"Ampache {action} returned HTTP {http_status}.")
        if not isinstance(data, dict):
            raise AmpacheError(f"Ampache {action} did not return a JSON object. Check AMPACHE_URL.")
        return data

    def _records(self, action: str, token: str) -> Iterator[dict]:
        key = action[:-1]
        offset = 0
        first_checksum = None
        seen: set[str] = set()
        while True:
            data = self._request(action, token, limit=PAGE_SIZE, offset=offset)
            rows = data.get(key)
            if not isinstance(rows, list):
                raise AmpacheError(f"Ampache {action} did not return the {key} collection.")
            checksum = data.get("md5")
            if offset == 0:
                first_checksum = checksum
            elif first_checksum and checksum and first_checksum != checksum:
                raise AmpacheError(f"The Ampache {action} collection changed while paging. Retry the scan.")
            for row in rows:
                if not isinstance(row, dict):
                    raise AmpacheError(f"Ampache {action} returned an invalid record.")
                record_id = str(row.get("id", ""))
                if not record_id.isascii() or not record_id.isdigit():
                    raise AmpacheError(f"Ampache {action} returned an invalid record ID.")
                if record_id in seen:
                    raise AmpacheError(f"Ampache {action} returned a repeated ID while paging. Retry the scan.")
                seen.add(record_id)
                yield row

            offset += len(rows)
            total = data.get("total_count")
            if not rows or (isinstance(total, int) and offset >= total):
                return

    def artists(self) -> list[AmpacheArtist]:
        """Read dedicated artist records and flag names also used as genre tags."""
        session = self._request("handshake", self._api_key).get("auth")
        if not isinstance(session, str) or not session or any(character.isspace() for character in session):
            raise AmpacheError("Ampache handshake did not return a valid session token.")

        try:
            return _artist_records(
                self.base_url,
                self._records("artists", session),
                self._records("genres", session),
            )
        finally:
            try:
                self._request("goodbye", session)
            except AmpacheError:
                LOG.debug("Ampache session cleanup failed. The server will expire the session.")


class DockerAmpacheClient:
    """Read the catalog from the database through the Ampache container."""

    def __init__(
        self,
        base_url: str,
        container: str = "ampache",
        ssh_target: str | None = None,
        *,
        timeout: float = 60,
    ):
        self.base_url = _base_url(base_url)
        if not _CONTAINER_NAME.fullmatch(container):
            raise AmpacheError("Ampache Docker mode requires a valid container name.")
        command = [
            "docker", "exec", "--user", "www-data", "-i", "--", container,
            "php", "-d", "display_errors=0", "-d", "log_errors=0",
        ]
        if ssh_target:
            if not _SSH_TARGET.fullmatch(ssh_target):
                raise AmpacheError("Ampache Docker mode expects an SSH alias or user@host.")
            command = [
                "ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8",
                "-o", "StrictHostKeyChecking=yes", "--", ssh_target, shlex.join(command),
            ]

        self._command = command
        self._timeout = timeout

    def artists(self) -> list[AmpacheArtist]:
        source = Path(__file__).with_name("ampache_catalog.php")
        try:
            result = subprocess.run(
                self._command,
                input=source.read_bytes(),
                capture_output=True,
                timeout=self._timeout,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            raise AmpacheError("Ampache Docker catalog command failed to start or timed out.") from None

        payload = next(
            (line.removeprefix(_DOCKER_CATALOG_PREFIX) for line in result.stdout.splitlines()
             if line.startswith(_DOCKER_CATALOG_PREFIX)),
            None,
        )
        if payload is None:
            raise AmpacheError(
                f"Ampache Docker catalog command returned no data (exit {result.returncode}). "
                "Check SSH, Docker and container access."
            )
        try:
            data = json.loads(payload)
            if result.returncode or "error" in data:
                raise AmpacheError(
                    "Ampache Docker catalog query failed. Check the in-container configuration and PHP PDO MySQL."
                )
            artists = data["artist"]
            genres = data["genre"]
            if not isinstance(artists, list) or not isinstance(genres, list):
                raise ValueError
            return _artist_records(self.base_url, artists, genres)
        except (ValueError, KeyError, AttributeError, TypeError):
            raise AmpacheError("Ampache Docker catalog command returned malformed data.") from None
