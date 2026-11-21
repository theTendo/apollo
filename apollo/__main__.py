"""Command-line orchestration for Apollo."""

import argparse
import json
import logging
import smtplib
import sqlite3
import sys
import tomllib
from contextlib import nullcontext
from datetime import date, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .ampache import AmpacheClient, AmpacheError, DockerAmpacheClient
from .artist_inventory import apply_country, country_overrides, save_inventory
from .config import ConfigError, environment, load_config, setting_int, setting_text
from .mail import prepare_notification, send_notification
from .matching import TrackedArtist, match_events
from .origin import Origin, OriginError, OriginResolver
from .sources import SourceArtist, collect_sources, source_jobs
from .tours import collect_tours, print_tours
from .state import (
    StateBusy, get_origin, get_setting, mark_delivered, open_state, put_origin,
    run_lock, save_scan, source_overrides, upcoming_concerts
)
from .web import serve, write_tour_snapshot

_LOG = logging.getLogger("apollo")
_SEND_AT = time(9)


def ampache_client(settings: dict):
    url = environment(settings, "url_env", "AMPACHE_URL")
    mode = setting_text(settings, "mode", "api")
    if mode == "api":
        return AmpacheClient(url, environment(settings, "api_key_env", "AMPACHE_API_KEY"))
    if mode != "docker":
        raise ConfigError("ampache.mode must be api or docker.")
    target = setting_text(settings, "ssh_target") if "ssh_target" in settings else None
    return DockerAmpacheClient(
        url, container=setting_text(settings, "container", "ampache"), ssh_target=target
    )


def refresh_artists(config: dict, db, today: date, *, inventory: bool = False):
    musicbrainz = config["musicbrainz"]
    cache_days = setting_int(musicbrainz, "cache_days", 90, 1, 3650)
    contact = "" if inventory else environment(
        musicbrainz, "contact_env", "MUSICBRAINZ_CONTACT", required=False
    )
    if contact and (not contact.strip().isascii() or "\n" in contact or "\r" in contact):
        raise ConfigError("The MusicBrainz contact must be an ASCII email address or URL.")
    agent = f"Apollo/1.0 ({contact.strip()})" if contact.strip() else "Apollo/1.0"
    resolver = OriginResolver(agent)
    prefixes = config["ampache"].get("exclude_name_prefixes", [])
    if not isinstance(prefixes, list) or any(
        not isinstance(prefix, str) or not prefix.strip() for prefix in prefixes
    ):
        raise ConfigError("ampache.exclude_name_prefixes must be a list of nonempty strings.")
    rows = []
    errors = 0
    missing_contact = False
    artists = ampache_client(config["ampache"]).artists()
    checked_at = datetime.now(ZoneInfo("UTC"))
    corrections = country_overrides(db)
    for artist in artists:
        override = config["artists"].get(artist.id, {})
        if prefixes and artist.name.startswith(tuple(prefixes)) and not override:
            override = {"exclude": True}
        signature = json.dumps(
            ["v1", artist.name, artist.mbid, artist.matches_genre, override], sort_keys=True
        )
        cached = get_origin(db, artist.id, signature)
        cache_age = min(7, cache_days)
        if cached and cached[0].status == "verified":
            cache_age = cache_days
        elif cached and cached[0].status == "lookup_error":
            cache_age = 0
        corrected = artist.id in corrections
        if cached and (inventory or corrected or (today - cached[1]).days < cache_age):
            origin = cached[0]
        elif (inventory or corrected or not contact.strip()) and not (
            "country" in override or override.get("exclude") is True
        ):
            origin = cached[0] if cached else Origin(None, artist.mbid, "pending_lookup")
            if not inventory and not corrected:
                errors += 1
                missing_contact = True
        else:
            try:
                origin = resolver.resolve(artist, override)
            except OriginError as exc:
                _LOG.warning("Origin lookup for Ampache artist %s failed. %s", artist.id, exc)
                origin = cached[0] if cached else Origin(None, artist.mbid, "lookup_error")
                if not cached:
                    put_origin(db, artist.id, signature, today, origin)
                errors += 1
            except ValueError as exc:
                raise ConfigError(f"Ampache artist {artist.id}: {exc}") from None
            else:
                put_origin(db, artist.id, signature, today, origin)

        rows.append({
            "ampache_id": artist.id,
            "name": artist.name,
            "ampache_page": artist.page_url,
            "country": origin.country,
            "is_spanish": origin.is_spanish,
            "musicbrainz_id": origin.mbid,
            "origin_source": ("manual" if "country" in override else "MusicBrainz") if origin.country else None,
            "status": origin.status,
            "matches_genre": artist.matches_genre,
            "aliases": origin.aliases,
        })
    save_inventory(db, rows, checked_at)
    rows = [apply_country(row, corrections) for row in rows]
    tracked = [
        TrackedArtist(SourceArtist(row["ampache_id"], row["name"], row["aliases"], row["musicbrainz_id"]), row["country"])
        for row in rows if row["country"] and row["status"] == "verified"
    ]
    if missing_contact:
        _LOG.warning(
            "Set %s to look up artist identities and countries on MusicBrainz.",
            musicbrainz.get("contact_env", "MUSICBRAINZ_CONTACT"),
        )
    return rows, tracked, errors


def scan(config: dict, db, today: date) -> int:
    horizon = setting_int(config["apollo"], "lookahead_days", 365, 1, 730)
    until = today + timedelta(days=horizon)
    settings = config["sources"]
    overrides = source_overrides(db)
    if not any(job.enabled(overrides) for job in source_jobs(settings, today, until)):
        if overrides:
            _LOG.info("All concert sources are disabled.")
            return 0
        _LOG.error("Enable at least one concert source in [sources] or the dashboard.")
        return 1
    rows, artists, origin_errors = refresh_artists(config, db, today)
    _LOG.info("Ampache returned %d artist pages. Verified performers with known origin: %d.",
              len(rows), len(artists))
    sources = collect_sources(settings, [artist.source_artist for artist in artists], today, until,
                              overrides=overrides)
    failed = 0
    events = []
    for source in sources:
        events.extend(source.events)
        if source.error:
            failed += 1
            _LOG.warning("%s returned %d listings. %s", source.name, len(source.events), source.error)
        else:
            _LOG.info("%s returned %d listings.", source.name, len(source.events))
    matches = match_events(artists, events, today, until)
    stats = {
        "checked_at": datetime.now(ZoneInfo("Europe/Madrid")).isoformat(),
        "successful_sources": len(sources) - failed,
        "failed_sources": failed,
        "tracked_artists": len(artists),
        "origin_errors": origin_errors,
        "sources": [{"key": source.key, "name": source.name, "listings": len(source.events), "error": source.error}
                    for source in sources],
    }
    added = save_scan(db, today, matches, stats)
    _LOG.info("%d new matching concerts queued.", added)
    return int(bool(failed or origin_errors))


def deliver(config: dict, db, now: datetime, *, dry_run: bool) -> int:
    if now.time() < _SEND_AT and not dry_run:
        _LOG.info("Delivery opens at 09:00 Europe/Madrid.")
        return 0
    today = now.date()
    heartbeat_days = setting_int(config["apollo"], "heartbeat_days", 30, 1, 365)
    notification = prepare_notification(db, today, heartbeat_days)
    if notification is None:
        _LOG.info("No email is due.")
        return 0
    if dry_run:
        print(f"Subject: {notification.subject}\n\n{notification.body}", end="")
        return 0
    try:
        send_notification(notification, config["smtp"], today)
    except (OSError, smtplib.SMTPException) as exc:
        code = f" (SMTP {exc.smtp_code})" if isinstance(exc, smtplib.SMTPResponseException) else ""
        _LOG.error("Email delivery failed: %s%s. The notification is still pending.",
                   type(exc).__name__, code)
        return 1
    mark_delivered(db, notification.ids, today)
    _LOG.info("Email delivered. %d concerts recorded.", len(notification.ids))
    return 0


def list_concerts(db, today: date, *, as_json: bool = False):
    """List all upcoming stored matches without changing their delivery state."""
    concerts = upcoming_concerts(db, today)
    if as_json:
        json.dump(concerts, sys.stdout, indent=2, ensure_ascii=False)
        print()
        return
    print(f"Upcoming matching concerts: {len(concerts)}")
    latest = get_setting(db, "latest_scan")
    if latest:
        print(f"Last scan: {latest['day']} | "
              f"{latest['successful_sources']} successful sources | "
              f"{latest['failed_sources']} source failures | "
              f"{latest['origin_errors']} artist lookup failures")
        for source in latest.get("sources", []):
            if source.get("error"):
                print(f"  Unavailable: {source['name']} ({source['error']})")
    else:
        print("No scan recorded. Run apollo scan to fetch concert listings.")
    for concert in concerts:
        when = concert["date"]
        if concert["ends_on"] and concert["ends_on"] != when:
            when += f" to {concert['ends_on']}"
        where = ", ".join(part for part in (concert["venue"], concert["city"]) if part)
        print(f"\n{when} | {concert['artist']} | {where}")
        for url, source in concert["links"].items():
            print(f"  {source}: {url}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="apollo", description="Track upcoming concerts for Ampache artists with Apollo.")
    parser.add_argument("--config", type=Path, default=Path("config.toml"), help="TOML configuration path")
    parser.add_argument("--tour", action="store_true", help="Find followed artists with upcoming dates anywhere in the world")
    parser.add_argument("--refresh", action="store_true", help="Refresh concert or worldwide tour results")
    parser.add_argument("--json", dest="as_json", action="store_true", help="Print concert or worldwide tour results as JSON")
    commands = parser.add_subparsers(dest="command")
    parser.set_defaults(command="list", refresh=False, as_json=False)
    listing = commands.add_parser("list", help="List all upcoming matches, including emailed concerts (default)")
    listing.add_argument("--refresh", action="store_true", default=argparse.SUPPRESS, help="Scan sources before listing concerts")
    listing.add_argument("--json", dest="as_json", action="store_true", default=argparse.SUPPRESS, help="Print concerts as JSON")
    tour = commands.add_parser("tour", help="Find followed artists with upcoming live dates worldwide")
    tour.add_argument("--refresh", action="store_true", default=argparse.SUPPRESS, help="Refresh all worldwide artist calendars")
    tour.add_argument("--json", dest="as_json", action="store_true", default=argparse.SUPPRESS, help="Print worldwide tour results as JSON")
    artists = commands.add_parser("artists", help="Print the artist inventory as JSON")
    artists.add_argument("--review", action="store_true", help="Show performers awaiting verification")
    artists.add_argument("--inventory", action="store_true", help="Use existing metadata without MusicBrainz requests")
    commands.add_parser("scan", help="Scan concert sources and queue new matches")
    web = commands.add_parser("web", help="Serve the private web dashboard on localhost")
    web.add_argument("--port", type=int, default=8787, help="Listening port (default: 8787)")
    send = commands.add_parser("send", help="Deliver a queued digest or quiet-period email")
    send.add_argument("--dry-run", action="store_true", help="Preview the next email without sending it")
    args = parser.parse_args(argv)
    if args.tour:
        if args.command != "list":
            parser.error("Use --tour without another command, or use the tour subcommand.")
        args.command = "tour"
    if (args.refresh or args.as_json) and args.command not in {"list", "tour"}:
        parser.error("--refresh and --json apply to concert listings or worldwide tour lookups.")
    logging.basicConfig(format="%(asctime)s %(levelname)s %(message)s", level=logging.INFO)
    try:
        config = load_config(args.config)
        path = args.config.resolve().parent / setting_text(config["apollo"], "state_path", "state/apollo.sqlite3")
        tour_snapshot = path.with_suffix(".tour.json")
        if args.command == "web":
            if not 1 <= args.port <= 65535:
                parser.error("--port must be between 1 and 65535.")
            serve(path, tour_snapshot, args.port, args.config)
            return 0
        operation = args.command if args.command in {"send", "tour"} else "scan"
        now = datetime.now(ZoneInfo("Europe/Madrid"))
        lock = nullcontext() if args.command == "list" and not args.refresh else run_lock(path, operation)
        with lock, open_state(path) as db:
            if args.command == "tour":
                rows, _, _ = refresh_artists(config, db, now.date(), inventory=True)
                contact = environment(config["musicbrainz"], "contact_env", "MUSICBRAINZ_CONTACT", required=False)
                report = collect_tours(rows, config["tour"], db, now, refresh=args.refresh, contact=contact)
                write_tour_snapshot(tour_snapshot, report)
                if args.as_json:
                    json.dump(report, sys.stdout, indent=2, ensure_ascii=False)
                    print()
                else:
                    print_tours(report)
                return int(any(row["status"] == "unavailable" for row in report["artists"]))
            if args.command == "list":
                result = scan(config, db, now.date()) if args.refresh else 0
                list_concerts(db, now.date(), as_json=args.as_json)
                return result
            if args.command == "scan":
                return scan(config, db, now.date())
            if args.command == "send":
                return deliver(config, db, now, dry_run=args.dry_run)
            rows, _, errors = refresh_artists(config, db, now.date(), inventory=args.inventory)
            if args.review:
                rows = [row for row in rows if row["status"] not in {"verified", "excluded"}]
            json.dump(rows, sys.stdout, indent=2, ensure_ascii=False)
            print()
            return int(bool(errors))
    except (ConfigError, AmpacheError, StateBusy, OSError, sqlite3.Error,
            tomllib.TOMLDecodeError, ZoneInfoNotFoundError) as exc:
        _LOG.error("%s", exc)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
