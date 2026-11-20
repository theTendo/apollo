"""Regression checks for matching, staging, and scheduled delivery."""

import sqlite3
import tempfile
import unittest
from contextlib import closing
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

from concert_radar.__main__ import deliver
from concert_radar.geography import is_in_bizkaia
from concert_radar.mail import Notification, prepare_notification, send_notification
from concert_radar.matching import TrackedArtist, match_events
from concert_radar.sources import Event, SourceArtist
from concert_radar.state import open_state, save_scan

TODAY = date(2026, 11, 20)
SHOW_DAY = date(2027, 2, 15)
STATS = {"successful_sources": 2, "failed_sources": 0, "tracked_artists": 2, "origin_errors": 0}
SPANISH = TrackedArtist(SourceArtist("1", "Example DJ", ("Example Alias",), None), "ES")
INTERNATIONAL = TrackedArtist(SourceArtist("2", "Example Band", (), None), "GB")


def make_event(source, performer, city, *, venue="Fever", country="ES", province=None, **kwargs):
    return Event(source, "event-1", SHOW_DAY, kwargs.pop("title", performer or "Festival"),
                 (performer,) if performer else (), venue, city, country, province,
                 "https://example.com/" + source, **kwargs)


class MatchingTests(unittest.TestCase):
    def test_geographic_rules_and_aliases(self):
        events = [
            make_event("one", "Example Alias", "Bilbo", province="Basque Country"),
            make_event("two", "Example DJ", "Donostia", province="Gipuzkoa"),
            make_event("three", "Example DJ", "Madrid"),
            make_event("four", "Example Band", "Santa Cruz de Tenerife"),
            make_event("five", "Example Band", "Porto", country="PT"),
        ]
        results = match_events([SPANISH, INTERNATIONAL], events, TODAY, SHOW_DAY)
        self.assertEqual([event.source for _, event in results], ["one", "four"])
        self.assertTrue(is_in_bizkaia("Usansolo", None))
        self.assertFalse(is_in_bizkaia("Bilbao", "Gipuzkoa"))

    def test_credited_artist_takes_precedence_and_tributes_are_ignored(self):
        events = [
            make_event("bill", "", "Bilbao", title="Entradas Example DJ + Example Band (Bilbao - 15 febrero)"),
            make_event("credits", "Guest", "Bilbao", title="Example DJ"),
            make_event("tribute", "Example DJ", "Bilbao", title="Example DJ - Tribute night"),
            make_event("provider", "", "Bilbao", title="Festival", artist_id="2"),
        ]
        results = match_events([SPANISH, INTERNATIONAL], events, TODAY, SHOW_DAY)
        self.assertEqual([(artist.source_artist.id, event.source) for artist, event in results],
                         [("1", "bill"), ("2", "bill"), ("2", "provider")])

    def test_ambiguous_names_skip_unless_provider_identifies_the_performer(self):
        namesake = TrackedArtist(SourceArtist("3", SPANISH.source_artist.name, (), None), "US")
        events = [
            make_event("generic", "Example DJ", "Madrid"),
            make_event("verified", "Example DJ", "Madrid", artist_id="3"),
        ]
        results = match_events([SPANISH, namesake], events, TODAY, SHOW_DAY)
        self.assertEqual(results, [(namesake, events[1])])


class DeliveryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.state = Path(self.temp.name) / "radar.sqlite3"

    def test_concert_is_deduplicated_and_delivery_waits_until_nine(self):
        listings = [
            (SPANISH, make_event("first", "Example DJ", "Bilbo", venue="Fever")),
            (SPANISH, make_event("second", "Example DJ", "Bilbao", venue="Santana 27")),
        ]
        with open_state(self.state) as db:
            self.assertEqual(save_scan(db, TODAY, listings, STATS), 1)
            self.assertEqual(save_scan(db, TODAY, listings, STATS), 0)
            with patch("concert_radar.__main__.send_notification") as send:
                madrid = ZoneInfo("Europe/Madrid")
                self.assertEqual(deliver({"radar": {}, "smtp": {}}, db,
                                         datetime(2026, 11, 20, 8, 59, tzinfo=madrid), dry_run=False), 0)
                send.assert_not_called()
                pending = prepare_notification(db, TODAY, 30)
                self.assertIn("first: https://example.com/first", pending.body)
                self.assertIn("second: https://example.com/second", pending.body)
                self.assertEqual(deliver({"radar": {}, "smtp": {}}, db,
                                         datetime(2026, 11, 20, 9, tzinfo=madrid), dry_run=False), 0)
                send.assert_called_once()
                self.assertIsNone(prepare_notification(db, TODAY, 30))

    def test_failed_delivery_remains_pending(self):
        with open_state(self.state) as db:
            save_scan(db, TODAY, [(SPANISH, make_event("first", "Example DJ", "Bilbao"))], STATS)
            with patch("concert_radar.__main__.send_notification", side_effect=OSError):
                now = datetime(2026, 11, 20, 9, tzinfo=ZoneInfo("Europe/Madrid"))
                with self.assertLogs("concert-radar", level="ERROR"):
                    self.assertEqual(deliver({"radar": {}, "smtp": {}}, db, now, dry_run=False), 1)
            self.assertIsNotNone(prepare_notification(db, TODAY, 30))

    def test_heartbeat_requires_more_than_thirty_days_and_a_same_day_scan(self):
        with open_state(self.state) as db:
            save_scan(db, TODAY, [], STATS)
            thirty = TODAY + timedelta(days=30)
            thirty_one = TODAY + timedelta(days=31)
            save_scan(db, thirty, [], STATS)
            self.assertIsNone(prepare_notification(db, thirty, 30))
            self.assertIsNone(prepare_notification(db, thirty_one, 30))
            save_scan(db, thirty_one, [], {**STATS, "successful_sources": 0, "failed_sources": 2})
            self.assertIsNone(prepare_notification(db, thirty_one, 30))
            save_scan(db, thirty_one, [], STATS)
            notification = prepare_notification(db, thirty_one, 30)
            self.assertEqual(notification.subject, "Concert Radar is active")
            self.assertIn("last 31 days", notification.body)

    def test_state_persists_in_a_real_sqlite_file(self):
        with open_state(self.state) as db:
            save_scan(db, TODAY, [(SPANISH, make_event("first", "Example DJ", "Bilbao"))], STATS)
        with closing(sqlite3.connect(self.state)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM concerts").fetchone()[0], 1)

    def test_starttls_sends_an_english_message_to_the_single_configured_recipient(self):
        smtp = {"host": "smtp.example.com"}
        env = {
            "SMTP_USERNAME": "radar",
            "SMTP_PASSWORD": "example-password",
            "SMTP_FROM": "radar@example.com",
            "SMTP_TO": "listener@example.com",
        }
        notice = Notification("Concert Radar: 1 new concert", "Example Band in Madrid", (1,))
        with patch.dict("os.environ", env, clear=True), patch("concert_radar.mail.smtplib.SMTP") as factory:
            send_notification(notice, smtp, TODAY)
        factory.assert_called_once_with("smtp.example.com", 587, timeout=25)
        connection = factory.return_value
        connection.starttls.assert_called_once()
        connection.login.assert_called_once_with("radar", "example-password")
        message = connection.send_message.call_args.args[0]
        self.assertEqual(message["To"], "listener@example.com")
        self.assertEqual(message["Subject"], notice.subject)
        self.assertIn(notice.body, message.get_content())
        connection.close.assert_called_once()
