"""Worldwide tour evidence, identity matching, caching, and CLI behavior."""

import io
import json
import tempfile
from contextlib import redirect_stdout
from datetime import datetime, timedelta
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch
from zoneinfo import ZoneInfo

from apollo.__main__ import main
from apollo.sources import SourceError
from apollo.state import get_setting, open_state, set_setting
from apollo.tours import SongkickClient, _profile_id, collect_tours, parse_profile, print_tours

NOW = datetime(2027, 1, 1, 12, tzinfo=ZoneInfo("Europe/Madrid"))
TODAY, UNTIL = NOW.date(), NOW.date() + timedelta(days=730)
PROFILE = "https://www.songkick.com/artists/123-example-artist"
MBID = "11111111-1111-4111-8111-111111111111"


def artist(**extra):
    return {"ampache_id": "1", "name": "Example Artist", "aliases": [], "country": "ES",
            "musicbrainz_id": MBID, "status": "verified", **extra}


def event(**extra):
    return {"@type": "MusicEvent", "name": "Example Artist live", "startDate": "2027-01-02T00:30:00+09:00",
            "url": "https://www.songkick.com/concerts/1-example?utm_source=microformat",
            "performer": [{"@type": "MusicGroup", "name": "Example Artist", "sameAs": PROFILE}],
            "location": {"@type": "Place", "name": "Hall", "address": {
                "addressLocality": "Tokyo", "addressCountry": "Japan",
            }}, **extra}


def profile(*events, status="on_tour", identity=True):
    nodes = [{"@type": "MusicGroup", "name": "Example Artist", "url": PROFILE}] if identity else []
    return (f'<link rel="canonical" href="{PROFILE}">'
            f'<div data-analytics-tour-status="{status}"></div>'
            f'<script type="application/ld+json">{json.dumps(nodes + list(events))}</script>')


def lookup_result(status="dates", **extra):
    return {"status": status, "profile_url": PROFILE, "dates": [{
        "date": "2027-01-02", "ends_on": None, "city": "Tokyo", "country": "Japan", "venue": "Hall",
        "url": "https://www.songkick.com/concerts/1", "source": "Songkick",
    }] if status == "dates" else [], "error": None, **extra}


class ProfileTests(TestCase):
    def test_spanish_performers_can_have_japanese_dates_on_the_venue_calendar_day(self):
        result = parse_profile(profile(event()), "123", {"example artist"}, TODAY, UNTIL)
        self.assertEqual(result["status"], "dates")
        self.assertEqual(result["dates"][0]["country"], "Japan")
        self.assertEqual(result["dates"][0]["date"], "2027-01-02")
        self.assertNotIn("utm_", result["dates"][0]["url"])

    def test_past_cancelled_online_tribute_and_different_identity_dates_do_not_count(self):
        html = profile(
            event(startDate="2026-12-01"),
            event(eventStatus="https://schema.org/EventCancelled"),
            event(eventAttendanceMode="https://schema.org/OnlineEventAttendanceMode"),
            event(name="Example Artist tribute"),
            event(performer=[{"name": "Example Artist", "sameAs": "https://www.songkick.com/artists/999-other"}]),
            status="off_tour",
        )
        result = parse_profile(html, "123", {"example artist"}, TODAY, UNTIL)
        self.assertEqual(result["status"], "no_dates")
        self.assertEqual(result["dates"], [])

    def test_festival_ranges_and_duplicate_tickets_are_preserved_as_one_date(self):
        first = event(startDate="2026-12-31", endDate="2027-01-03")
        second = {**first, "url": "https://www.songkick.com/festivals/another-ticket"}
        result = parse_profile(profile(first, second), "123", {"example artist"}, TODAY, UNTIL)
        self.assertEqual(len(result["dates"]), 1)
        self.assertEqual(result["dates"][0]["ends_on"], "2027-01-03")

    def test_missing_calendar_is_unknown_rather_than_a_negative_result(self):
        with self.assertRaisesRegex(SourceError, "absence of dates could not be confirmed"):
            parse_profile(profile(status="on_tour"), "123", {"example artist"}, TODAY, UNTIL)
        with self.assertRaisesRegex(SourceError, "identity metadata"):
            parse_profile(profile(event(), identity=False), "123", {"example artist"}, TODAY, UNTIL)

    def test_profile_redirect_to_a_different_identity_is_rejected(self):
        with self.assertRaisesRegex(SourceError, "different artist"):
            parse_profile(profile(event()), "999", {"example artist"}, TODAY, UNTIL)
        self.assertIsNone(_profile_id("https://unrelated.example/artists/123"))
        self.assertIsNone(_profile_id("https://user:secret@www.songkick.com/artists/123"))


class ClientTests(TestCase):
    def test_musicbrainz_links_resolve_artist_identity_without_a_name_search(self):
        client = SongkickClient("https://example.org", 1)
        with patch.object(client.resolver, "_get", return_value={"relations": [
            {"url": {"resource": PROFILE}}, {"url": {"resource": "https://unrelated.example/artists/999"}},
        ]}), patch.object(client, "read", side_effect=AssertionError("No name search")):
            self.assertEqual(client.resolve({"songkick_id": None, "mbid": MBID, "name": "Example Artist", "aliases": []}), ("123", None))

    def test_same_name_search_results_are_ambiguous_and_popular_navigation_is_ignored(self):
        page = '''<a href="/artists/55" class="popular">Example Artist</a><div class="component search">
        <a href="/artists/123-example" data-resource-name="artist" class="search-link"><strong>Example Artist</strong></a>
        <a href="/artists/456-example" data-resource-name="artist" class="search-link">Example Artist</a></div>'''
        with patch("apollo.tours._read", return_value=page):
            identifier, reason = SongkickClient("", 1).resolve({"songkick_id": None, "mbid": None, "name": "Example Artist", "aliases": []})
        self.assertIsNone(identifier)
        self.assertIn("Multiple", reason)

    def test_access_block_stops_further_requests_including_identity_requests(self):
        client = SongkickClient("https://example.org", 1)
        item = {"songkick_id": "123", "mbid": MBID, "name": "Example Artist", "aliases": []}
        with patch.object(client.resolver, "_get", return_value={"type": "Person", "relations": []}), \
                patch("apollo.tours._read", side_effect=SourceError("HTTP 429")) as request:
            self.assertEqual(client.lookup(item, TODAY, UNTIL)["status"], "unavailable")
            with self.assertRaisesRegex(SourceError, "paused"):
                client.lookup(item, TODAY, UNTIL)
        self.assertEqual(request.call_count, 1)

    def test_deceased_person_is_excluded_even_when_a_known_profile_has_future_attributions(self):
        client = SongkickClient("https://example.org", 1)
        item = {"songkick_id": None, "mbid": MBID, "name": "Example Artist", "aliases": []}
        with patch.object(client.resolver, "_get", return_value={
            "type": "Person", "life-span": {"ended": True}, "relations": [{"url": {"resource": PROFILE}}],
        }), patch.object(client, "read", side_effect=AssertionError("No deceased-person tour requests")):
            result = client.lookup(item, TODAY, UNTIL, known_url=PROFILE)
        self.assertEqual(result["status"], "deceased")
        self.assertEqual(result["dates"], [])


class TourCacheTests(TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "apollo.sqlite3"

    def test_cache_skips_provider_requests_and_force_refresh_overrides_it(self):
        with open_state(self.path) as db:
            with patch.object(SongkickClient, "lookup", return_value=lookup_result()) as provider:
                first = collect_tours([artist()], {}, db, NOW)
                second = collect_tours([artist()], {}, db, NOW + timedelta(hours=1))
                third = collect_tours([artist()], {}, db, NOW + timedelta(hours=2), refresh=True)
            self.assertEqual(provider.call_count, 2)
            self.assertFalse(first["artists"][0]["cached"])
            self.assertTrue(second["artists"][0]["cached"])
            self.assertFalse(third["artists"][0]["cached"])

    def test_failed_refresh_retains_old_evidence_but_excludes_it_from_confirmed_dates(self):
        with open_state(self.path) as db:
            with patch.object(SongkickClient, "lookup", return_value=lookup_result()):
                collect_tours([artist()], {}, db, NOW)
            with patch.object(SongkickClient, "lookup", return_value=lookup_result("unavailable", error="HTTP 403")):
                report = collect_tours([artist()], {}, db, NOW + timedelta(hours=1), refresh=True)
            result = report["artists"][0]
            self.assertTrue(result["stale"])
            self.assertEqual(len(result["dates"]), 1)
            self.assertEqual(result["status"], "unavailable")
            output = io.StringIO()
            with redirect_stdout(output):
                print_tours(report)
            self.assertIn("Artists with upcoming dates worldwide: 0", output.getvalue())
            self.assertIn("Previously published dates", output.getvalue())

    def test_unknown_country_is_eligible_duplicates_are_combined_and_genres_are_excluded(self):
        rows = [artist(country=None, status="unknown_country"), artist(ampache_id="2"),
                artist(ampache_id="3", musicbrainz_id=None, status="excluded"),
                artist(ampache_id="4", musicbrainz_id=None, status="unresolved")]
        with open_state(self.path) as db, patch.object(SongkickClient, "lookup", return_value=lookup_result()) as provider:
            report = collect_tours(rows, {}, db, NOW)
        self.assertEqual(provider.call_count, 1)
        self.assertEqual(report["artists"][0]["ampache_ids"], ["1", "2"])
        self.assertEqual(len(report["skipped"]), 1)

    def test_worldwide_queries_leave_geographic_scan_and_delivery_state_unchanged(self):
        with open_state(self.path) as db:
            with db:
                set_setting(db, "latest_scan", {"day": "2027-01-01", "successful_sources": 1})
                set_setting(db, "last_match", "2027-01-01")
            with patch.object(SongkickClient, "lookup", return_value=lookup_result()):
                collect_tours([artist()], {}, db, NOW)
            self.assertEqual(db.execute("SELECT count(*) FROM concerts").fetchone()[0], 0)
            self.assertEqual(get_setting(db, "last_match"), "2027-01-01")
            self.assertEqual(get_setting(db, "latest_scan")["successful_sources"], 1)


class TourCliTests(TestCase):
    def test_tour_flag_subcommand_refresh_and_json_reach_the_worldwide_query(self):
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "config.toml"
            config.write_text('[apollo]\nstate_path = "apollo.sqlite3"\n')
            for arguments, force in [(["--tour"], False), (["tour"], False),
                                     (["--tour", "--refresh", "--json"], True), (["tour", "--refresh", "--json"], True)]:
                output = io.StringIO()
                with redirect_stdout(output), patch("apollo.__main__.refresh_artists", return_value=([], [], 0)), \
                        patch("apollo.__main__.collect_tours", return_value={
                            "from": "2027-01-01", "until": "2029-01-01", "cache_hours": 24,
                            "source": "Songkick", "artists": [], "skipped": [],
                        }) as provider:
                    self.assertEqual(main(["--config", str(config), *arguments]), 0)
                self.assertEqual(provider.call_args.kwargs["refresh"], force)
                if "--json" in arguments:
                    self.assertEqual(json.loads(output.getvalue())["source"], "Songkick")
                else:
                    self.assertIn("Artists with upcoming dates worldwide: 0", output.getvalue())
