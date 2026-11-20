import io
import json
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit

from concert_radar.ampache import AmpacheArtist
from concert_radar.origin import Origin, OriginError, OriginResolver


_MBID = "549d2be3-5fc4-433c-848e-804d4fb2e49b"
_OTHER_MBID = "2588b04d-a68c-4e93-a27e-c906d84bc5fc"


def artist(name, *, mbid=None, matches_genre=False):
    return AmpacheArtist(
        "12", name, mbid, "https://ampache.example/artists.php?action=show&artist=12", matches_genre,
    )


def musicbrainz_artist(name, *, mbid=_MBID, country=None, **fields):
    return {"id": mbid, "name": name, "country": country, "type": "Group", **fields}


class OriginResolverTests(unittest.TestCase):
    def setUp(self):
        self.resolver = OriginResolver("ConcertRadar/1.0 (radar@example.org)")

    def test_verified_country_and_spanish_flag(self):
        for country, is_spanish in (("ES", True), ("AR", False), (None, None)):
            with self.subTest(country=country):
                entries = [musicbrainz_artist("Niña del Sur", country=country)]
                with patch.object(self.resolver, "_get", return_value={"count": 1, "artists": entries}):
                    result = self.resolver.resolve(artist("Nin\u0303a del Sur"))
                self.assertEqual(result.country, country)
                self.assertIs(result.is_spanish, is_spanish)
                self.assertEqual(result.mbid, _MBID)
                self.assertEqual(result.status, "verified" if country else "unknown_country")

    def test_homonyms_and_unseen_results_stay_ambiguous(self):
        entries = [
            musicbrainz_artist("Los Acantos", country="ES"),
            musicbrainz_artist("Los Acantos", mbid=_OTHER_MBID, country="AR"),
        ]
        with patch.object(self.resolver, "_get", return_value={"count": 2, "artists": entries}):
            self.assertEqual(self.resolver.resolve(artist("Los Acantos")), Origin(None, None, "ambiguous"))
        with patch.object(self.resolver, "_get", return_value={"count": 101, "artists": entries[:1]}):
            self.assertEqual(self.resolver.resolve(artist("Los Acantos")), Origin(None, None, "ambiguous"))

    def test_recognizes_exact_artist_alias_and_keeps_canonical_name(self):
        entries = [musicbrainz_artist(
            "Niña del Sur", country="ES", aliases=[{"name": "Nina del Sur", "type": "Artist name"}],
        )]
        with patch.object(self.resolver, "_get", return_value={"count": 1, "artists": entries}):
            result = self.resolver.resolve(artist("Nina del Sur"), {"aliases": ["NDS", "nds"]})
        self.assertEqual(result, Origin("ES", _MBID, "verified", ("NDS", "Niña del Sur")))

    def test_genre_collision_requires_an_explicit_identity(self):
        entry = musicbrainz_artist("Jazz", country="GB")
        with patch.object(self.resolver, "_get", return_value=entry) as request:
            self.assertEqual(self.resolver.resolve(artist("Jazz", matches_genre=True)).status, "unresolved")
            request.assert_not_called()
            result = self.resolver.resolve(artist("Jazz", mbid=_MBID, matches_genre=True))
        self.assertEqual(result.status, "verified")
        request.assert_called_once_with(f"artist/{_MBID}", missing_ok=True)

    def test_overrides_use_no_network_when_country_is_explicit(self):
        with patch.object(self.resolver, "_get") as request:
            result = self.resolver.resolve(artist("Unknown"), {"country": "es", "aliases": ["The Unknowns"]})
            self.assertEqual(result, Origin("ES", None, "verified", ("The Unknowns",)))
            excluded = self.resolver.resolve(artist("Various Artists"), {"exclude": True})
            self.assertEqual(excluded.status, "excluded")
            request.assert_not_called()

    def test_invalid_manual_overrides_raise(self):
        for override in ({"country": "AA"}, {"mbid": "invalid"}, {"exclude": "false"}, {"aliases": "a"}):
            with self.subTest(override=override), self.assertRaises(ValueError):
                self.resolver.resolve(artist("Test"), override)

    def test_explicit_mbid_takes_precedence_and_uses_a_country_area(self):
        entry = musicbrainz_artist("Los Acantos", mbid=_OTHER_MBID, area={"iso-3166-1-codes": ["ES"]})
        with patch.object(self.resolver, "_get", return_value=entry) as request:
            result = self.resolver.resolve(artist("Los Acantos", mbid=_MBID), {"mbid": _OTHER_MBID})
        self.assertEqual(result, Origin("ES", _OTHER_MBID, "verified"))
        request.assert_called_once_with(f"artist/{_OTHER_MBID}", missing_ok=True)

    def test_missing_lookup_and_service_outage_have_distinct_results(self):
        def failed_request(request, *, timeout):
            error = HTTPError(request.full_url, status, "Failure", {}, io.BytesIO())
            raise error

        with (
            patch("concert_radar.origin.urlopen", side_effect=failed_request),
            patch("concert_radar.origin.time.sleep"),
        ):
            status = 404
            self.assertEqual(self.resolver.resolve(artist("Entry", mbid=_MBID)).status, "unresolved")
            status = 503
            with self.assertRaisesRegex(OriginError, "HTTP 503"):
                self.resolver.resolve(artist("Entry", mbid=_MBID))

    def test_retries_throttling_and_stays_below_the_slowed_rate(self):
        entry = musicbrainz_artist("Entry", country="ES")
        replies = [
            HTTPError("", 429, "Limited", {"Retry-After": "4"}, io.BytesIO()),
            HTTPError("", 503, "Limited", {}, io.BytesIO()),
            io.BytesIO(json.dumps(entry).encode()),
            io.BytesIO(json.dumps(entry).encode()),
        ]
        with (
            patch("concert_radar.origin.urlopen", side_effect=replies) as request,
            patch("concert_radar.origin.time.monotonic", return_value=100),
            patch("concert_radar.origin.time.sleep") as sleep,
        ):
            for _ in range(2):
                self.assertEqual(self.resolver.resolve(artist("Entry", mbid=_MBID)).country, "ES")
        self.assertEqual(request.call_count, 4)
        waits = [round(call.args[0], 1) for call in sleep.call_args_list]
        self.assertEqual(waits, [4.0, 4.4, 2.2])

    def test_a_long_retry_after_pauses_future_requests_for_this_run(self):
        response = HTTPError("", 429, "Limited", {"Retry-After": "3600"}, io.BytesIO())
        with (
            patch("concert_radar.origin.urlopen", side_effect=response) as request,
            patch("concert_radar.origin.time.sleep") as sleep,
        ):
            with self.assertRaisesRegex(OriginError, "HTTP 429"):
                self.resolver.resolve(artist("Entry", mbid=_MBID))
            with self.assertRaisesRegex(OriginError, "asked the client to wait"):
                self.resolver.resolve(artist("Other Entry", mbid=_OTHER_MBID))
        request.assert_called_once()
        sleep.assert_not_called()

    def test_search_escapes_quotes_and_identifies_the_application(self):
        response = io.BytesIO(json.dumps({"count": 0, "artists": []}).encode())
        with patch("concert_radar.origin.urlopen", return_value=response) as request:
            result = self.resolver.resolve(artist('Act "One"'))
        self.assertEqual(result.status, "unresolved")
        requested = request.call_args.args[0]
        query = parse_qs(urlsplit(requested.full_url).query)
        self.assertEqual(query["query"], ['artistaccent:"Act \\"One\\"" OR alias:"Act \\"One\\""'])
        self.assertEqual(requested.get_header("User-agent"), "ConcertRadar/1.0 (radar@example.org)")


if __name__ == "__main__":
    unittest.main()
