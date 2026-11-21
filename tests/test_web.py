"""Apollo dashboard data and HTTP boundaries, without a live server."""

import io
import json
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from zoneinfo import ZoneInfo

from apollo.artist_inventory import save_inventory
from apollo.matching import TrackedArtist
from apollo.sources import Event, SourceArtist
from apollo.state import mark_delivered, open_state, pending_concerts, save_scan, set_setting, source_overrides, upcoming_concerts
from apollo.tour_locations import event_location
from apollo.tours import tour_cache_key
from apollo.web import RefreshJobs, dashboard_data, make_handler, read_dashboard, write_tour_snapshot


class MemorySocket:
    """Run one standard-library HTTP request without opening a socket."""

    def __init__(self, request):
        self.request = io.BytesIO(request.encode("ascii"))
        self.response = bytearray()

    def makefile(self, mode, *args):
        if mode == "rb":
            return self.request
        raise AssertionError(f"Unexpected socket mode {mode}")

    def sendall(self, data):
        self.response.extend(data)

    def settimeout(self, timeout):
        pass


class DashboardTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.state = self.root / "apollo.sqlite3"
        self.tour_report = self.root / "tour-report.json"
        self.now = datetime(2027, 2, 1, 12, tzinfo=ZoneInfo("Europe/Madrid"))
        self.today = self.now.date()

    def test_reads_delivered_and_pending_concerts_without_consuming_notification(self):
        artist = TrackedArtist(SourceArtist("9001", "Example Artist", (), None), "ES")

        def event(key, offset, ends_on=None):
            return Event(
                "Example listings", key, self.today + timedelta(days=offset), "Example Concert", (),
                "Example Venue", "Bilbao", "ES", "Bizkaia", f"https://example.org/{key}", ends_on=ends_on,
            )

        stats = {
            "successful_sources": 1, "failed_sources": 1, "tracked_artists": 7, "origin_errors": 0,
            "sources": [{"name": "Example listings", "listings": 3, "error": None}],
        }
        with open_state(self.state) as db:
            save_scan(db, self.today, [
                (artist, event("past", -2)),
                (artist, event("ongoing", -1, ends_on=self.today)),
                (artist, event("upcoming", 1)),
            ], stats)
            mark_delivered(db, (upcoming_concerts(db, self.today)[0]["id"],), self.today)
            with db:
                set_setting(db, "internal_note", "dashboard-private-test-sentinel")
            data = dashboard_data(db, self.today, self.tour_report, self.now)

            self.assertEqual([row["date"] for row in data["concerts"]], ["2027-01-31", "2027-02-02"])
            self.assertEqual(data["concerts"][0]["links"], {"https://example.org/ongoing": "Example listings"})
            self.assertEqual(data["scan"]["successful_sources"], 1)
            self.assertFalse(data["tours"]["available"])
            self.assertNotIn("dashboard-private-test-sentinel", json.dumps(data))
            self.assertNotIn("artist_id", data["concerts"][0])
            self.assertEqual([row["date"] for row in pending_concerts(db, self.today)], ["2027-02-02"])

    def test_snapshot_only_exposes_confirmed_current_or_future_dates(self):
        def event(day, end=None):
            return {"date": day, "ends_on": end, "city": "Porto", "country": "Portugal",
                    "venue": "Example Venue", "url": "https://example.org/show"}

        last_check = (self.now - timedelta(hours=25)).isoformat()
        self.tour_report.write_text(json.dumps({
            "cache_hours": 24,
            "artists": [
                {"artist": "Example Artist", "status": "dates", "checked_at": last_check,
                 "profile_url": "https://example.org/artist", "ampache_ids": ["9001"], "dates": [
                     event("2027-01-29"), event("2027-01-31", "2027-02-01"), event("2027-03-01"),
                 ]},
                {"artist": "Past Artist", "status": "dates", "checked_at": last_check,
                 "dates": [event("2027-01-02")]},
                {"artist": "Unverified Artist", "status": "unavailable", "checked_at": last_check,
                 "dates": [event("2027-03-01")]},
            ],
        }))
        with open_state(self.state) as db:
            tours = dashboard_data(db, self.today, self.tour_report, self.now)["tours"]

        self.assertTrue(tours["available"])
        self.assertTrue(tours["stale"])
        self.assertEqual(datetime.fromisoformat(tours["checked_at"]), datetime.fromisoformat(last_check))
        self.assertEqual([row["artist"] for row in tours["artists"]], ["Example Artist"])
        self.assertNotIn("ampache_ids", tours["artists"][0])
        self.assertEqual([row["date"] for row in tours["artists"][0]["dates"]], ["2027-01-31", "2027-03-01"])

    def test_fresh_view_neither_creates_the_database_nor_requires_a_tour_snapshot(self):
        data = read_dashboard(self.state, self.tour_report)
        self.assertEqual(data["concerts"], [])
        self.assertIsNone(data["scan"])
        self.assertFalse(data["tours"]["available"])
        self.assertFalse(self.state.exists())

    def test_written_snapshot_keeps_display_fields_and_is_private(self):
        event = {"date": "2027-02-20", "ends_on": None, "city": "Porto", "country": "Portugal",
                 "venue": "Example Venue", "url": "https://example.org/show"}
        self.tour_report.write_text("old snapshot")
        self.tour_report.chmod(0o644)
        write_tour_snapshot(self.tour_report, {"cache_hours": 24, "artists": [{
            "artist": "Example Artist", "status": "dates", "checked_at": self.now.isoformat(),
            "profile_url": "https://example.org/artist", "dates": [event], "ampache_ids": ["9001"],
        }]})

        self.assertEqual(self.tour_report.stat().st_mode & 0o777, 0o600)
        snapshot = json.loads(self.tour_report.read_text())
        self.assertNotIn("ampache_ids", snapshot["artists"][0])
        tours = dashboard_data(None, self.today, self.tour_report, self.now)["tours"]
        self.assertTrue(tours["available"])
        self.assertFalse(tours["stale"])
        [artist] = tours["artists"]
        [date] = artist["dates"]
        self.assertEqual({key: date[key] for key in event}, event)
        self.assertEqual(date["location_precision"], "city")
        latitude, longitude = date["coordinates"]
        self.assertAlmostEqual(latitude, 41.15, places=1)
        self.assertAlmostEqual(longitude, -8.61, places=1)

    def test_tour_location_uses_publisher_coordinates_and_leaves_ambiguous_cities_unmapped(self):
        event = {"city": "Roswell", "country": "US"}
        self.assertEqual(event_location(event), {})
        self.assertEqual(event_location({**event, "coordinates": [91, "nan"]}), {})
        self.assertEqual(
            event_location({**event, "coordinates": ["33.4", -104.5]}),
            {"coordinates": (33.4, -104.5), "location_precision": "venue"},
        )
        location = event_location({**event, "region": "New Mexico"})
        self.assertEqual(location["location_precision"], "city")
        self.assertAlmostEqual(location["coordinates"][1], -104.5, places=1)

    def request(self, path, host="localhost:8765", method="GET", *, jobs=None, headers="", config=None):
        socket = MemorySocket(f"{method} {path} HTTP/1.1\r\nHost: {host}\r\nConnection: close\r\n{headers}\r\n")
        handler = make_handler(self.state, self.tour_report, jobs, config)
        server = SimpleNamespace(server_address=("127.0.0.1", 8765), server_port=8765)
        handler(socket, ("127.0.0.1", 58000), server)
        headers, _, body = bytes(socket.response).partition(b"\r\n\r\n")
        return int(headers.splitlines()[0].split()[1]), headers.lower(), body

    def test_http_exposes_a_projected_noncacheable_json_response(self):
        status, headers, body = self.request("/api/dashboard")
        self.assertEqual(status, 200)
        self.assertIn(b"content-type: application/json", headers)
        self.assertIn(b"cache-control: no-store", headers)
        self.assertEqual(json.loads(body)["concerts"], [])

    def test_http_does_not_serve_private_paths_or_unexpected_hosts(self):
        self.assertEqual(self.request("/private/tour-report.json")[0], 404)
        self.assertEqual(self.request("/state/apollo.sqlite3")[0], 404)
        self.assertGreaterEqual(self.request("/api/dashboard", host="example.org:8765")[0], 400)
        self.assertGreaterEqual(self.request("/api/dashboard", method="POST")[0], 400)

    def test_ignore_persists_for_one_concert_and_can_be_undone(self):
        today = datetime.now(ZoneInfo("Europe/Madrid")).date()
        artist = TrackedArtist(SourceArtist("7", "Example Artist", (), None), "ES")
        matches = [
            (artist, Event("Example listings", str(offset), today + timedelta(days=offset), "Example Concert", (),
                           "Example Venue", "Bilbao", "ES", "Bizkaia", f"https://example.org/{offset}"))
            for offset in (-1, 1, 2)
        ]
        stats = {"successful_sources": 1, "failed_sources": 0}
        with open_state(self.state) as db:
            save_scan(db, today, matches, stats)
            first, second = upcoming_concerts(db, today)

        route = f"/api/concerts/{first['id']}/ignore"
        ignore = "X-Apollo-Concert-Ignored: true\r\n"
        self.assertEqual(self.request(route, method="POST")[0], 403)
        self.assertEqual(self.request(route, method="POST", headers=ignore + "Sec-Fetch-Site: cross-site\r\n")[0], 403)
        self.assertEqual(self.request("/api/concerts/9999999999999999999/ignore", method="POST", headers=ignore)[0], 404)
        self.assertEqual(self.request("/api/concerts/1/ignore", method="POST", headers=ignore)[0], 404)
        self.assertEqual(self.request(route)[0], 404)
        before = json.loads(self.request("/api/dashboard")[2])["concerts"]
        self.assertTrue(all(not concert["ignored"] for concert in before))

        for _ in range(2):
            code, _, body = self.request(route, method="POST", headers=ignore)
            self.assertEqual(code, 200)
            self.assertEqual(json.loads(body), {"id": first["id"], "ignored": True})
        with open_state(self.state) as db:
            self.assertEqual(save_scan(db, today, matches, stats), 0)

        after = json.loads(self.request("/api/dashboard")[2])["concerts"]
        self.assertEqual([(row["id"], row["ignored"]) for row in after], [(first["id"], True), (second["id"], False)])
        undo = "X-Apollo-Concert-Ignored: false\r\n"
        self.assertEqual(self.request(route, method="POST", headers=undo)[0], 200)
        self.assertEqual(json.loads(self.request("/api/dashboard")[2])["concerts"], before)

    def test_artist_country_can_be_corrected_cleared_and_restored(self):
        base = {"ampache_id": "7", "name": "Example Artist", "country": "ES", "status": "verified",
                "musicbrainz_id": None}
        other = {**base, "ampache_id": "8", "country": None, "status": "pending_lookup"}
        today = datetime.now(ZoneInfo("Europe/Madrid")).date()
        with open_state(self.state) as db:
            save_inventory(db, [base, other], self.now)
            with db:
                set_setting(db, tour_cache_key("example artist:ES"), {
                    "checked_at": self.now.isoformat(), "result": {
                        "status": "dates", "dates": [{"date": (today + timedelta(days=1)).isoformat()}],
                    },
                })
        route = "/api/artists/7/country"
        self.assertEqual(self.request(route, method="POST")[0], 403)
        self.assertEqual(self.request(route, method="POST", headers="X-Apollo-Artist-Country: XX\r\n")[0], 400)

        def artists():
            return json.loads(self.request("/api/dashboard")[2])["catalog"]["artists"]

        self.assertEqual([(a["country"], a["tour"]) for a in artists()], [("ES", "dates"), (None, "unconfirmed")])
        for selection, expected in (("GB", "GB"), ("none", None), ("auto", "ES")):
            header = f"X-Apollo-Artist-Country: {selection}\r\n"
            code, _, _ = self.request(route, method="POST", headers=header)
            self.assertEqual(code, 200)
            changed = artists()[0]
            self.assertEqual(changed["country"], expected)
            self.assertEqual(changed["catalog_country"], "ES")
            self.assertEqual(changed["country_corrected"], selection != "auto")
            self.assertEqual(changed["tour"], "dates")

    def test_sources_can_be_managed_individually_independent_of_last_scan(self):
        config = self.root / "config.toml"
        config.write_text("[sources]\nlocal_agendas = true\n")
        with open_state(self.state) as db, db:
            set_setting(db, "latest_scan", {
                "day": self.today.isoformat(),
                "sources": [{"name": "Kultura Live / Fever", "listings": 13, "error": None}],
            })
        route = "/api/sources/kultura_live"
        toggled_off = "X-Apollo-Source-Enabled: false\r\n"
        self.assertEqual(self.request(route, method="POST", config=config)[0], 403)
        self.assertEqual(self.request(route, method="POST", config=config,
                                      headers=toggled_off + "Sec-Fetch-Site: cross-site\r\n")[0], 403)
        self.assertEqual(self.request("/api/sources/missing", method="POST", config=config, headers=toggled_off)[0], 404)
        self.assertEqual(self.request(route, config=config)[0], 404)
        with open_state(self.state) as db:
            self.assertEqual(source_overrides(db), {})

        self.assertEqual(self.request(route, method="POST", config=config, headers=toggled_off)[0], 200)
        enabled = "X-Apollo-Source-Enabled: true\r\n"
        self.assertEqual(self.request("/api/sources/resident_advisor", method="POST", config=config, headers=enabled)[0], 200)
        payload = json.loads(self.request("/api/dashboard", config=config)[2])
        choices = {source["key"]: source for source in payload["sources"]}
        self.assertEqual(len(choices), 15)
        self.assertFalse(choices["kultura_live"]["enabled"])
        self.assertEqual(choices["kultura_live"]["listings"], 13)
        self.assertTrue(choices["eh_teknoa_sonora"]["enabled"])
        self.assertTrue(choices["resident_advisor"]["enabled"])
        self.assertIsNone(choices["resident_advisor"]["listings"])
        self.assertEqual(self.request(route, method="POST", config=config, headers=enabled)[0], 200)
        with open_state(self.state) as db:
            self.assertEqual(source_overrides(db), {"kultura_live": True, "resident_advisor": True})

    def test_refresh_requires_a_same_origin_post_and_coalesces_running_jobs(self):
        jobs = RefreshJobs(self.root / "config.toml", self.state, self.tour_report)
        route = "/api/refresh/scan"
        marker = "X-Apollo-Refresh: 1\r\n"
        with patch("apollo.web.Thread") as thread:
            self.assertEqual(json.loads(self.request(route, jobs=jobs)[2]), {"status": "idle"})
            self.assertEqual(self.request(route, method="POST", jobs=jobs)[0], 403)
            self.assertEqual(self.request(route, method="POST", jobs=jobs,
                                          headers=marker + "Sec-Fetch-Site: same-site\r\n")[0], 403)
            self.assertEqual(self.request(route, host="evil.example", method="POST", jobs=jobs, headers=marker)[0], 400)
            self.assertEqual(self.request("/api/refresh/send", method="POST", jobs=jobs, headers=marker)[0], 404)
            thread.assert_not_called()

            for _ in range(2):
                status, _, body = self.request(route, method="POST", jobs=jobs, headers=marker)
                self.assertEqual(status, 202)
                self.assertEqual(json.loads(body), {"status": "running"})
            thread.assert_called_once_with(target=jobs._run, args=("scan",), daemon=True)
            thread.return_value.start.assert_called_once()
            self.assertEqual(json.loads(self.request(route, jobs=jobs)[2]), {"status": "running"})

            self.assertEqual(self.request("/api/refresh/tour", method="POST", jobs=jobs, headers=marker)[0], 202)
            self.assertEqual(thread.call_args.kwargs["args"], ("tour",))

    def test_refresh_distinguishes_partial_results_from_an_unsuccessful_command(self):
        config = self.root / "config.toml"
        jobs = RefreshJobs(config, self.state, self.tour_report)
        checked_at = self.now.isoformat()

        def save_partial_scan(*args, **kwargs):
            with open_state(self.state) as db, db:
                set_setting(db, "latest_scan", {
                    "day": self.today.isoformat(), "checked_at": checked_at,
                    "successful_sources": 1, "failed_sources": 1,
                })
            return SimpleNamespace(returncode=1)

        with patch("apollo.web.subprocess.run", side_effect=save_partial_scan) as run:
            jobs._run("scan")
            self.assertEqual(jobs.status("scan"), "partial")
            self.assertEqual(run.call_args.args[0][1:], ("--config", str(config), "scan"))
        self.assertEqual(read_dashboard(self.state, self.tour_report)["scan"]["checked_at"], checked_at)

        with patch("apollo.web.subprocess.run", return_value=SimpleNamespace(returncode=1)):
            jobs._run("scan")
            self.assertEqual(jobs.status("scan"), "failed")

        with patch("apollo.web.subprocess.run", return_value=SimpleNamespace(returncode=0)) as run:
            jobs._run("tour")
            self.assertEqual(jobs.status("tour"), "completed")
            self.assertEqual(run.call_args.args[0][1:], ("--config", str(config), "tour", "--refresh"))
