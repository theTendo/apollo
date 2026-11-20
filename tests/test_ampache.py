import io
import json
import subprocess
import unittest
from urllib.error import HTTPError
from urllib.parse import parse_qs
from unittest.mock import patch

from concert_radar.ampache import AmpacheClient, AmpacheError, DockerAmpacheClient


class JsonResponse(io.BytesIO):
    code = 200

    def __init__(self, data):
        super().__init__(json.dumps(data).encode())


class AmpacheApiTests(unittest.TestCase):
    def test_pages_artist_records_and_keeps_credentials_in_body(self):
        client = AmpacheClient("https://music.example/ampache/index.php", "test-key")
        requests = []
        responses = [
            {"auth": "test-session"},
            {"total_count": 1, "genre": [{"id": "7", "name": "jazz music"}]},
            {"total_count": 3, "md5": "same", "artist": [
                {"id": "1", "name": "Jazz  Music", "mbid": "malformed"},
                {"id": 2, "name": "Band &amp; Friends", "mbid": "ABCDEFFF-1111-2222-3333-444444444444"},
            ]},
            {"total_count": 3, "md5": "same", "artist": [
                {"id": "3", "name": "Another Band", "mbid": None},
            ]},
            {"success": "Session Deleted"},
        ]

        def respond(request, **kwargs):
            self.assertEqual(request.get_method(), "POST")
            self.assertEqual(request.full_url, "https://music.example/ampache/server/json.server.php")
            requests.append(parse_qs(request.data.decode()))
            return JsonResponse(responses[len(requests) - 1])

        with patch.object(client._opener, "open", side_effect=respond):
            artists = client.artists()

        self.assertEqual([request["action"][0] for request in requests], [
            "handshake", "genres", "artists", "artists", "goodbye",
        ])
        self.assertEqual(requests[0]["auth"], ["test-key"])
        self.assertTrue(all(request["auth"] == ["test-session"] for request in requests[1:]))
        self.assertEqual(requests[3]["offset"], ["2"])
        self.assertEqual([artist.id for artist in artists], ["1", "2", "3"])
        self.assertTrue(artists[0].matches_genre)
        self.assertIsNone(artists[0].mbid)
        self.assertEqual(artists[1].name, "Band & Friends")
        self.assertEqual(artists[1].mbid, "abcdefff-1111-2222-3333-444444444444")
        self.assertEqual(artists[1].page_url, "https://music.example/ampache/artists.php?action=show&artist=2")

    def test_accepts_structured_empty_results_if_ampache_forces_api8(self):
        client = AmpacheClient("https://music.example", "test-key")
        empty_genres = HTTPError(
            client.endpoint, 404, "Not Found", {}, JsonResponse({"total_count": 0, "genre": []})
        )
        empty_artists = HTTPError(
            client.endpoint, 404, "Not Found", {}, JsonResponse({"total_count": 0, "artist": []})
        )
        with patch.object(client._opener, "open", side_effect=[
            JsonResponse({"auth": "test-session"}), empty_genres, empty_artists, JsonResponse({}),
        ]):
            self.assertEqual(client.artists(), [])

    def test_failed_handshake_does_not_expose_server_echo(self):
        client = AmpacheClient("https://music.example", "test-key")
        with patch.object(client._opener, "open", return_value=JsonResponse({
            "error": {"errorCode": "4701", "errorMessage": "Invalid: test-key"},
        })):
            with self.assertRaises(AmpacheError) as caught:
                client.artists()
        self.assertIn("4701", str(caught.exception))
        self.assertNotIn("test-key", str(caught.exception))


class AmpacheDockerTests(unittest.TestCase):
    def test_accepts_result_after_shell_banner(self):
        client = DockerAmpacheClient("https://music.example", "ampache", "music@server")
        data = {"artist": [{"id": 5, "name": "Local Band", "mbid": None}], "genre": []}
        stdout = b"Server banner\nCONCERT_RADAR_CATALOG=" + json.dumps(data).encode() + b"\n"
        with patch("concert_radar.ampache.subprocess.run", return_value=subprocess.CompletedProcess(
            args=[], returncode=0, stdout=stdout, stderr=b"",
        )) as run:
            artist, = client.artists()
        self.assertEqual(artist.name, "Local Band")
        self.assertEqual(artist.page_url, "https://music.example/artists.php?action=show&artist=5")
        command = run.call_args.args[0]
        self.assertEqual(command[0], "ssh")
        self.assertIn("StrictHostKeyChecking=yes", command)
        self.assertEqual(command[-2], "music@server")
        self.assertIn("docker exec --user www-data -i -- ampache", command[-1])

    def test_refuses_shell_syntax_in_target_or_container(self):
        with self.assertRaises(AmpacheError):
            DockerAmpacheClient("https://music.example", "ampache; false")
        with self.assertRaises(AmpacheError):
            DockerAmpacheClient("https://music.example", "ampache", "-oProxyCommand=false")
