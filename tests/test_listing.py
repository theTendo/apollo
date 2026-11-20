"""Upcoming concert queries and the default offline listing command."""

import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

from apollo.__main__ import main
from apollo.matching import TrackedArtist
from apollo.sources import Event, SourceArtist
from apollo.state import (
    mark_delivered, open_state, pending_concerts, save_scan, upcoming_concerts,
)


class ListingTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.path = self.root / "apollo.sqlite3"
        self.config = self.root / "config.toml"
        self.config.write_text('[apollo]\nstate_path = "apollo.sqlite3"\n')
        self.today = datetime.now(ZoneInfo("Europe/Madrid")).date()
        self.artist = TrackedArtist(SourceArtist("1", "Example Artist", (), None), "GB")
        self.stats = {
            "successful_sources": 2, "failed_sources": 0,
            "tracked_artists": 1, "origin_errors": 0,
        }

    def event(self, key, day, *, source="first", ends_on=None):
        return Event(
            source, key, day, "Example Artist", ("Example Artist",),
            "Example Venue", "Bilbao", "ES", "Bizkaia",
            f"https://example.org/{source}/{key}", ends_on=ends_on,
        )

    def test_listing_keeps_delivered_future_and_ongoing_events_and_merges_links(self):
        with open_state(self.path) as db:
            save_scan(db, self.today, [
                (self.artist, self.event("past", self.today - timedelta(days=3))),
                (self.artist, self.event("ongoing", self.today - timedelta(days=1),
                                         ends_on=self.today + timedelta(days=1))),
                (self.artist, self.event("future", self.today + timedelta(days=10))),
                (self.artist, self.event("same", self.today + timedelta(days=10), source="second")),
            ], self.stats)
            upcoming = upcoming_concerts(db, self.today)
            self.assertEqual(len(upcoming), 2)
            mark_delivered(db, (upcoming[1]["id"],), self.today)
            self.assertEqual(len(upcoming_concerts(db, self.today)), 2)
            self.assertEqual(len(pending_concerts(db, self.today)), 1)
            self.assertEqual(len(upcoming[1]["links"]), 2)

    def test_default_command_works_offline_and_does_not_consume_notifications(self):
        with open_state(self.path) as db:
            save_scan(db, self.today, [
                (self.artist, self.event("future", self.today + timedelta(days=1))),
            ], self.stats)
        output = io.StringIO()
        with redirect_stdout(output), patch(
            "apollo.__main__.refresh_artists", side_effect=AssertionError("Offline listing")
        ):
            self.assertEqual(main(["--config", str(self.config)]), 0)
        self.assertIn("Upcoming matching concerts: 1", output.getvalue())
        self.assertIn("Example Artist | Example Venue, Bilbao", output.getvalue())
        self.assertIn("https://example.org/first/future", output.getvalue())
        with open_state(self.path) as db:
            self.assertEqual(len(pending_concerts(db, self.today)), 1)

    def test_json_lists_concerts_already_sent_by_email(self):
        with open_state(self.path) as db:
            save_scan(db, self.today, [
                (self.artist, self.event("future", self.today + timedelta(days=1))),
            ], self.stats)
            mark_delivered(db, (upcoming_concerts(db, self.today)[0]["id"],), self.today)
        output = io.StringIO()
        with redirect_stdout(output):
            self.assertEqual(main(["--config", str(self.config), "list", "--json"]), 0)
        self.assertEqual(json.loads(output.getvalue())[0]["artist"], "Example Artist")

    def test_refresh_reports_partial_failure_and_still_lists_available_matches(self):
        def partial_scan(config, db, today):
            save_scan(db, today, [
                (self.artist, self.event("fresh", today + timedelta(days=1))),
            ], {**self.stats, "failed_sources": 1, "sources": [
                {"name": "Example Calendar", "listings": 0, "error": "HTTP 403"},
            ]})
            return 1

        output = io.StringIO()
        with redirect_stdout(output), patch("apollo.__main__.scan", side_effect=partial_scan):
            self.assertEqual(main(["--config", str(self.config), "list", "--refresh"]), 1)
        self.assertIn("Upcoming matching concerts: 1", output.getvalue())
        self.assertIn("1 source failures", output.getvalue())
        self.assertIn("Unavailable: Example Calendar (HTTP 403)", output.getvalue())


if __name__ == "__main__":
    unittest.main()
