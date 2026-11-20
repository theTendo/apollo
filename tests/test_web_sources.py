"""Regression checks for additional publisher formats and partial failures."""

import json
import tempfile
from datetime import date
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from apollo import sources, web_sources
from apollo.matching import TrackedArtist, match_events
from apollo.state import open_state, save_scan, upcoming_concerts


def schema_page(*events, next_url=""):
    return (f'<script type="application/ld+json">{json.dumps(events)}</script>'
            f'<a rel="next" href="{next_url}">Next</a>' if next_url else
            f'<script type="application/ld+json">{json.dumps(events)}</script>')


def festival(url="https://fanmusicfest.com/content/example-2027", **extra):
    return {
        "@type": "Festival", "@id": url + "#event", "url": url, "name": "Example Festival",
        "startDate": "2027-01-03", "endDate": "2027-01-05",
        "location": {"name": "Park", "address": {
            "addressLocality": "Madrid", "addressRegion": "Madrid", "addressCountry": "ES",
        }}, **extra,
    }


def jackson_page(rows, total=None):
    data = {"props": {"conciertos": rows, "total": len(rows) if total is None else total}}
    return f'<script data-page="app" type="application/json">{json.dumps(data)}</script>'


class AdditionalSourceTests(TestCase):
    today = date(2027, 1, 1)
    until = date(2027, 1, 31)

    def jackson_concert(self, **extra):
        return {
            "id": 1, "nombre": "Live show", "hora": "2027-01-03 22:00:00", "category": "concierto",
            "path": "https://www.jacksonlive.es/concierto/example",
            "spot": {"nombre": "Hall", "municipio": "Bilbao", "provincia": "Vizcaya"},
            "artistas": [{"nombre": "Example Artist"}], **extra,
        }

    def test_bizkaianow_uses_a_bounded_weekend_music_query_and_preserves_attribution(self):
        row = {
            "id": 1, "title": "Example Artist", "category": "concierto",
            "start_at": "2027-01-01T23:30:00Z", "municipality": "Bilbao", "herrialde": "bizkaia",
            "venue": {"name": "Hall"}, "permalink": "/evento/example",
        }
        with patch.object(web_sources, "_read", return_value=json.dumps([
            row, {**row, "category": "teatro"},
            {**row, "municipality": "Donostia", "herrialde": "gipuzkoa"},
        ])) as request:
            result, = sources.collect_sources({"bizkaianow": True}, [], self.today, self.until)
        self.assertIsNone(result.error)
        event, = result.events
        self.assertEqual(event.date, date(2027, 1, 2))
        self.assertEqual(event.url, "https://euskadinow.com/evento/example")
        query = parse_qs(urlsplit(request.call_args.args[0]).query)
        self.assertEqual(query["category"], ["concierto", "ocio_nocturno"])
        self.assertEqual(query["from"], ["2027-01-01T00:00:00+01:00"])
        self.assertEqual(query["to"], ["2027-01-04T00:00:00+01:00"])

    def test_jacksonlive_imports_embedded_performers_and_reports_a_truncated_inventory(self):
        rows = [self.jackson_concert(), self.jackson_concert(id=2, eventStatus="https://schema.org/EventCancelled")]
        with patch.object(web_sources, "_read", return_value=jackson_page(rows, total=3)):
            result, = sources.collect_sources({"jacksonlive": True}, [], self.today, self.until)
        event, = result.events
        self.assertEqual(event.performers, ("Example Artist",))
        self.assertEqual(event.province, "Vizcaya")
        self.assertIn("2 of 3", result.error)

    def test_wegow_follows_pagination_deduplicates_and_filters_cancelled_and_foreign_events(self):
        item = {
            "id": 1, "title": "Example Artist", "start_date": "2027-01-01T23:30:00Z",
            "permalink": "https://www.wegow.com/es/conciertos/example",
            "artists": [{"name": "Example Artist"}], "venue": {"name": "Hall"},
            "city": {"name": "Bilbao", "iso_code": "ES", "administrative_division": "Vizcaya"},
        }
        with patch.object(web_sources, "_json", side_effect=[
            {"events": [item, {**item, "id": 2, "cancelation_status": 1}], "next_page": 2},
            {"events": [item, {**item, "id": 3, "city": {"name": "Paris", "iso_code": "FR"}}], "next_page": None},
        ]) as request:
            result, = sources.collect_sources({"wegow": True}, [], self.today, self.until)
        event, = result.events
        self.assertIsNone(result.error)
        self.assertEqual(event.date, date(2027, 1, 2))
        self.assertEqual(event.performers, ("Example Artist",))
        self.assertEqual([call.kwargs["page"] for call in request.call_args_list], [1, 2])
        self.assertTrue(all(call.kwargs["cities"] == 3128026 for call in request.call_args_list))

    def test_fanmusicfest_reads_current_edition_lineup_and_keeps_its_date_range(self):
        current = festival()
        older = festival(url="https://fanmusicfest.com/content/example-2026",
                         startDate="2026-01-03", performer=[{"name": "Wrong Artist"}])
        detailed = {**current, "performer": [{"name": "Example Artist"}, {"name": "Other Artist"}]}
        pages = {
            web_sources.FANMUSICFEST: schema_page(current),
            current["url"]: schema_page(older, detailed),
        }
        with patch.object(web_sources, "_read", side_effect=pages.__getitem__):
            result, = sources.collect_sources({"fanmusicfest": True}, [], self.today, self.until)
        event, = result.events
        self.assertIsNone(result.error)
        self.assertEqual(event.performers, ("Example Artist", "Other Artist"))
        self.assertEqual(event.ends_on, date(2027, 1, 5))
        self.assertEqual(event.city, "Madrid")

    def test_fanmusicfest_keeps_valid_events_when_one_detail_page_fails(self):
        with patch.object(web_sources, "_read", side_effect=[
            schema_page(festival()), sources.SourceError("HTTP 503"),
        ]):
            result, = sources.collect_sources({"fanmusicfest": True}, [], self.today, self.until)
        self.assertEqual(len(result.events), 1)
        self.assertEqual(result.events[0].performers, ())
        self.assertIn("1 festival detail", result.error)

    def test_festival_cancellation_on_the_detail_page_overrides_a_stale_calendar(self):
        with patch.object(web_sources, "_read", side_effect=[
            schema_page(festival()),
            schema_page(festival(eventStatus="https://schema.org/EventCancelled")),
        ]):
            result, = sources.collect_sources({"fanmusicfest": True}, [], self.today, self.until)
        self.assertEqual(result.events, [])
        self.assertIsNone(result.error)

    def test_fanmusicfest_rejects_cross_host_pagination_without_discarding_valid_events(self):
        item = festival(performer=[{"name": "Example Artist"}])
        with patch.object(web_sources, "_read", return_value=schema_page(
            item, next_url="https://unrelated.example.org/page2",
        )) as request:
            result, = sources.collect_sources({"fanmusicfest": True}, [], self.today, self.until)
        self.assertEqual(request.call_count, 1)
        self.assertEqual(len(result.events), 1)
        self.assertIn("next-page", result.error)

    def test_fever_handles_year_rollover_sold_out_labels_and_removes_tracking(self):
        page = '''<a href="https://tickets.example.org/31-12-2026?utm_source=web&amp;ticket=1"><img src="poster.jpg"></a>
        <strong>J31 <strong>DICIEMBRE</strong> SOLD OUT</strong><br><strong>Example Artist</strong>
        <a href="https://tickets.example.org/next"><img src="poster.jpg"></a>
        <strong>V01 ENERO</strong><br><strong>Other Artist</strong>'''
        with patch.object(web_sources, "_read", return_value=page):
            result = sources._collect("Fever / Official", lambda: web_sources._fever_official(date(2026, 12, 30)),
                                      date(2026, 12, 30), self.until)
        first, second = result.events
        self.assertIsNone(result.error)
        self.assertEqual(first.date, date(2026, 12, 31))
        self.assertEqual(second.date, self.today)
        self.assertEqual(first.url, "https://tickets.example.org/31-12-2026?ticket=1")
        self.assertIsNone(web_sources._fever_day("X01 ENERO", "https://example.org", date(2026, 12, 30)))

    def test_blocked_city_and_venue_pages_report_independent_source_failures(self):
        with patch.object(sources, "_read", side_effect=sources.SourceError("HTTP 403")):
            results = sources.collect_sources({
                "bandsintown_bilbao": True, "resident_advisor": True, "fourvenues_sonora": True,
            }, [], self.today, self.until)
        self.assertEqual({result.name for result in results}, {
            "Bandsintown / Bilbao", "Resident Advisor / Bilbao", "Fourvenues / Sala Sonora",
        })
        self.assertTrue(all(result.error == "HTTP 403" for result in results))

    def test_one_blocked_publisher_does_not_stop_a_healthy_agenda(self):
        with patch.object(web_sources, "_read", return_value=jackson_page([self.jackson_concert()])), \
                patch.object(sources, "_read", side_effect=sources.SourceError("HTTP 403")):
            results = sources.collect_sources({"jacksonlive": True, "resident_advisor": True}, [], self.today, self.until)
        healthy, blocked = results
        self.assertEqual(len(healthy.events), 1)
        self.assertIsNone(healthy.error)
        self.assertEqual(blocked.error, "HTTP 403")

    def test_nearby_schema_locations_override_defaults_and_keep_geographic_artist_rules(self):
        item = festival(
            startDate="2027-01-01T23:30:00Z", endDate="2027-01-02T02:00:00Z",
            location={"name": "Hall", "address": {
                "addressLocality": "Donostia", "addressRegion": "Gipuzkoa", "addressCountry": "ES",
            }}, performer=[{"name": "Spanish Artist"}, {"name": "International Artist"}],
        )
        event = sources._schema_event(item, item["url"], {"name": "Example", "province": "Bizkaia"})
        self.assertEqual(event.date, date(2027, 1, 2))
        self.assertEqual(event.province, "Gipuzkoa")
        artists = [TrackedArtist(sources.SourceArtist("1", "Spanish Artist", (), None), "ES"),
                   TrackedArtist(sources.SourceArtist("2", "International Artist", (), None), "GB")]
        matches = match_events(artists, [event], self.today, self.until)
        self.assertEqual([artist.source_artist.id for artist, _ in matches], ["2"])
        self.assertIsNone(sources._schema_event({**item, "eventAttendanceMode": "https://schema.org/OnlineEventAttendanceMode"},
                                              item["url"], {"name": "Example"}))

    def test_new_publisher_venue_spellings_attach_links_without_duplicate_alerts(self):
        artist = TrackedArtist(sources.SourceArtist("1", "Example Artist", (), None), "ES")
        stats = {"successful_sources": 1, "failed_sources": 0, "tracked_artists": 1, "origin_errors": 0}
        venue_names = [
            ("Bilbao Arena - Miribilla", "Palacio de los Deportes Bilbao Arena Miribilla"),
            ("Santana 27 - Fever", "Sala Santana 27 - Fever Club"),
        ]
        def concert(source, identifier, venue):
            return sources.Event(source, identifier, date(2027, 1, 3), "Example Artist", ("Example Artist",),
                                 venue, "Bilbao", "ES", "Bizkaia", f"https://example.org/{source}/{identifier}")
        with tempfile.TemporaryDirectory() as directory, open_state(Path(directory) / "apollo.sqlite3") as db:
            original = [(artist, concert("original", str(i), names[0])) for i, names in enumerate(venue_names)]
            additional = [(artist, concert("additional", str(i), names[1])) for i, names in enumerate(venue_names)]
            self.assertEqual(save_scan(db, self.today, original, stats), 2)
            self.assertEqual(save_scan(db, self.today, additional, stats), 0)
            self.assertEqual([len(event["links"]) for event in upcoming_concerts(db, self.today)], [2, 2])
