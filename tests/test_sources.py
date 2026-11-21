import json
from datetime import date
from urllib.error import URLError
from unittest import TestCase
from unittest.mock import MagicMock, patch

from apollo import sources


class SourceTests(TestCase):
    def setUp(self):
        self.today = date(2027, 1, 1)
        self.until = date(2027, 1, 31)

    def test_individual_overrides_can_disable_and_enable_members_of_a_group(self):
        settings = {"local_agendas": True}
        keys = ["kultura_live", "eh_teknoa_sonora", "futura_mytho", "crystal_bilbao", "bilbao_bbk_live"]
        overrides = dict.fromkeys(keys, False)
        overrides["kulturklik"] = True
        with patch.object(sources, "_kulturklik", return_value=iter(())) as kulturklik:
            with patch.object(sources, "_read") as read:
                result, = sources.collect_sources(settings, [], self.today, self.until,
                                                  overrides=overrides)
        self.assertEqual(result.key, "kulturklik")
        kulturklik.assert_called_once()
        read.assert_not_called()

    def test_configured_connectors_keep_their_ids_when_reordered(self):
        first = {"name": "First calendar", "url": "https://example.org/one"}
        second = {"name": "Second calendar", "url": "https://example.org/two"}
        original = sources.source_jobs({"jsonld": [first, second]}, self.today, self.until)
        reordered = sources.source_jobs({"jsonld": [second, first]}, self.today, self.until)
        self.assertEqual({job.name: job.key for job in original}, {job.name: job.key for job in reordered})
        self.assertEqual(len({job.key for job in original}), len(original))

    def test_read_retries_a_timeout_once(self):
        request = MagicMock()
        response = request.__enter__.return_value
        response.read.return_value = b"agenda"
        response.headers.get_content_charset.return_value = "utf-8"
        with patch.object(sources, "urlopen", side_effect=[URLError(TimeoutError()), request]) as read:
            with patch.object(sources.time, "sleep"):
                self.assertEqual(sources._read(sources.FEVER), "agenda")
        self.assertEqual(read.call_count, 2)

    def test_kultura_live_falls_back_to_the_filtered_agenda(self):
        def row(key, venue):
            return f'''<li class="agenda-row" data-event-id="{key}">
              <time datetime="2027-01-15T21:00:00+01:00"></time>
              <h3 class="agenda-row__title"><a href="/es/eventos/{key}">Example Band</a></h3>
              <p class="agenda-row__venue"><a href="/es/salas/{venue}">Venue</a></p>
            </li>'''

        agenda = row("santana-event", "santana-27-fever") + row("other-event", "other-venue")
        with patch.object(sources, "_read", side_effect=[sources.SourceError("HTTP 502"), agenda]) as read:
            event, = list(sources._fever())
        self.assertEqual([call.args[0] for call in read.call_args_list], [sources.FEVER, sources.FEVER_AGENDA])
        self.assertEqual((event.source_id, event.venue, event.city), ("santana-event", "Santana 27", "Bilbao"))

    def test_kulturklik_retains_city_province_and_running_dates(self):
        item = {
            "documentName": "Example Band",
            "eventType": "Concierto",
            "eventStartDate": "31/12/2026",
            "eventEndDate": "01/01/2027",
            "eventCountryName": "España",
            "eventTerritoryName": "Bizkaia",
            "eventTownName": "Barakaldo",
            "placename": "Bizkaia Arena",
            "friendlyUrl": "https://example.org/concert",
        }
        with patch.object(sources, "_json", return_value=[
            item,
            {**item, "eventCountryName": "Francia"},
            {**item, "eventOnLine": "Sí"},
            {**item, "eventType": "Teatro"},
        ]):
            result, = sources.collect_sources({"kulturklik": True}, [], self.today, self.until)

        event, = result.events
        self.assertIsNone(result.error)
        self.assertEqual(event.city, "Barakaldo")
        self.assertEqual(event.province, "Bizkaia")
        self.assertEqual(event.ends_on, self.today)

    def test_ticketmaster_uses_artist_credits_and_splits_overflowing_date_range(self):
        item = {
            "id": "123", "name": "Live at the Arena", "url": "https://example.org/concert",
            "dates": {"start": {"localDate": "2027-01-01"}},
            "_embedded": {
                "attractions": [{"name": "Example Band"}],
                "venues": [{"name": "Arena", "city": {"name": "Madrid"}, "country": {"countryCode": "ES"}}],
            },
        }
        with patch.dict("os.environ", {"TEST_TICKETMASTER": "test-secret"}):
            with patch.object(sources, "_json", side_effect=[
                {"page": {"totalPages": 6}},
                {"page": {"totalPages": 1}, "_embedded": {"events": [
                    item, {**item, "id": "456", "_embedded": {"venues": item["_embedded"]["venues"]}},
                ]}},
                {"page": {"totalPages": 1}, "_embedded": {"events": [item]}},
            ]) as request:
                result, = sources.collect_sources(
                    {"ticketmaster_api_key_env": "TEST_TICKETMASTER"}, [], self.today, self.until,
                )
        event, = result.events
        self.assertIsNone(result.error)
        self.assertEqual(event.performers, ("Example Band",))
        self.assertEqual(event.city, "Madrid")
        self.assertEqual(request.call_count, 3)
        self.assertTrue(all(call.kwargs["countryCode"] == "ES" for call in request.call_args_list))
        self.assertNotIn("test-secret", event.url)

    def test_bandsintown_explicit_mapping_and_partial_provider_failure(self):
        mapping = {"artist_id": "7", "artist": "id_42", "app_id_env": "TEST_BANDSINTOWN"}
        artist = sources.SourceArtist("7", "Example Artist", (), None)
        result_payload = [{
            "id": 35, "datetime": "2027-01-13T20:00:00",
            "venue": {"name": "Arena", "city": "Madrid", "country": "Spain"},
            "url": "https://example.org/concert",
        }]
        with patch.dict("os.environ", {"TEST_BANDSINTOWN": "test-secret"}):
            with patch.object(sources, "_json", return_value=result_payload) as request:
                [good, missing] = sources.collect_sources(
                    {"bandsintown": [mapping, {**mapping, "artist_id": "8"}]},
                    [artist], self.today, self.until,
                )
        self.assertIn("id_42/events/", request.call_args.args[0])
        self.assertEqual(good.events[0].artist_id, "7")
        self.assertIsNotNone(missing.error)
        self.assertNotIn("test-secret", str(missing))

    def test_jsonld_listing_follows_same_host_and_ignores_cancelled_events(self):
        listing = "https://example.org/agenda"
        event_url = "https://example.org/concert"
        event = {
            "@type": ["MusicEvent"],
            "name": "Festival",
            "startDate": "2027-01-04",
            "endDate": "2027-01-06",
            "performer": [{"name": "Example Band"}, "Other Artist"],
            "location": {
                "name": "Concert Hall",
                "address": {"addressCountry": {"name": "Spain"}, "addressLocality": "Galdakao"},
            },
        }
        rows = {
            listing: {
                "@type": "ItemList",
                "itemListElement": [
                    {"@type": "ListItem", "url": "/concert"},
                    {"@type": "ListItem", "url": "https://elsewhere.example/other"},
                ],
            },
            event_url: {"@graph": [
                event, {**event, "eventStatus": "https://schema.org/EventCancelled"},
            ]},
        }

        def read(url):
            return f'<html><script type="application/ld+json">{json.dumps(rows[url])}</script></html>'

        with patch.object(sources, "_read", side_effect=read) as request:
            [result] = sources.collect_sources({
                "jsonld": [{"name": "Venue", "url": listing, "province": "Bizkaia", "listing": True}],
            }, [], self.today, self.until)
        self.assertEqual([call.args[0] for call in request.call_args_list], [listing, event_url])
        self.assertIsNone(result.error)
        [matched] = result.events
        self.assertEqual(matched.country, "ES")
        self.assertEqual(matched.province, "Bizkaia")
        self.assertEqual(matched.performers, ("Example Band", "Other Artist"))
        self.assertEqual(matched.ends_on, date(2027, 1, 6))

    def test_festival_lineup_uses_published_range_without_guessing_the_day(self):
        page = """
        <script type="application/ld+json">
        {"@type": "WebSite", "description": "Kobetamendi 8/9/10 - 07 - 2027"}
        </script>
        <h2 class="artist"><a href="/en/line_up/one/">First Act</a></h2>
        <h2 class="artist"><a href="/en/line_up/two/">Second Act</a></h2>
        """
        with patch.object(sources, "_read", return_value=page):
            first, second = list(sources._bbk())
        self.assertEqual(first.date, date(2027, 7, 8))
        self.assertEqual(first.ends_on, date(2027, 7, 10))
        self.assertEqual(second.performers, ("Second Act",))

    def test_crystal_infers_the_year_from_the_public_weekday_and_schedule_date(self):
        today = date(2026, 12, 30)
        self.assertEqual(sources._crystal_day("Viernes 1 Enero", today), date(2027, 1, 1))
        self.assertIsNone(sources._crystal_day("Miércoles 1 Enero", today))
        self.assertIsNone(sources._crystal_day("Viernes 5 Marzo", today))

    def test_national_agenda_confirms_spanish_city_and_preserves_festival_dates(self):
        def card(city, day, category="", title="Example<br>Band"):
            return f'''<article class="list-item-event scroll-animation">
            <header><span class="type">{category}</span>
            <h2 class="name" lang="es"><a href="/es/agenda/example/">{title}</a></h2></header>
            <span class="date">{day}</span><span class="city">{city}</span>
            <span class="venue">Concert Hall</span></article>'''

        date_label = "sábado 16 de enero 2027"
        page = "".join([
            card("Madrid", date_label),
            card("Bilbao", "sa 16/01/2027 - do 17/01/2027", "Festival"),
            card("León (MEX)", date_label),
            card("Porto", date_label),
            card("Málaga", date_label, "Comedia"),
            card("Valencia", date_label, title="Example Band - Cancelado"),
        ])

        with patch.object(sources, "_read", return_value=page):
            result, = sources.collect_sources({"national_agendas": True}, [], self.today, self.until)

        madrid, bilbao = result.events
        self.assertIsNone(result.error)
        self.assertEqual((madrid.city, madrid.title, madrid.country), ("Madrid", "Example Band", "ES"))
        self.assertIsNone(madrid.province)
        self.assertEqual(bilbao.province, "Bizkaia")
        self.assertEqual(bilbao.ends_on, date(2027, 1, 17))
