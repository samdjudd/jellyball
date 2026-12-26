"""Plex support: the HDHomeRun endpoints, saved channel numbers and tuning.

ffmpeg is replaced by small Python child processes; the real remux is covered
by the opt-in e2e tool (tools/e2e_failover.py --plex).
"""

import asyncio
import sys
import unittest
import xml.etree.ElementTree as ET
from unittest.mock import patch

import httpx

import epg
import ffmpeg_proc
import http_hardening
import main
import plex_tuner
import state
from state import new_channel_state

ENDLESS = "import sys,time\nwhile True:\n sys.stdout.buffer.write(b'G'*188); sys.stdout.flush(); time.sleep(0.01)"
SHORT = "import sys; sys.stdout.buffer.write(b'G'*188)"
FAILING = "import sys; sys.stderr.write('bad input'); sys.exit(1)"


async def _no_tvguide():
    return {}


class PlexTunerTests(unittest.TestCase):
    def setUp(self):
        self._backup = dict(state.stream_state)
        state.stream_state.clear()
        self.add_channel("nfl_buf", "Buffalo Bills")
        self.add_channel("espn", "ESPN", tvg_id="ESPN.us")
        self.settings = {}
        for patcher in (
            patch.object(plex_tuner, "get_setting", lambda key, default="": self.settings.get(key, default)),
            patch.object(plex_tuner, "set_setting", self.settings.__setitem__),
            patch.object(plex_tuner, "_channel_listed", return_value=True),
            patch.object(epg, "_channel_listed", return_value=True),
            patch.object(epg, "_fetch_tvguide_epg", _no_tvguide),
            patch.object(ffmpeg_proc, "FFMPEG_AVAILABLE", True),
            patch.object(ffmpeg_proc, "FFMPEG_PATH", sys.executable),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def tearDown(self):
        state.stream_state.clear()
        state.stream_state.update(self._backup)
        plex_tuner._Tune.active.clear()

    @staticmethod
    def add_channel(channel_id, name, **extra):
        state.stream_state[channel_id] = new_channel_state(name=name, query=name, category="nfl", **extra)

    def request(self, method, path):
        async def go():
            transport = httpx.ASGITransport(app=main.app)
            async with httpx.AsyncClient(transport=transport, base_url="http://192.168.1.10:8000") as client:
                response = await client.request(method, path)
            await self.settle()
            return response

        return asyncio.run(go())

    @staticmethod
    async def settle():
        """Let the background ffmpeg stops finish before the loop closes."""
        await asyncio.gather(*list(state._BACKGROUND_TASKS), return_exceptions=True)

    def numbers(self):
        return {c["GuideName"]: c["GuideNumber"] for c in self.request("GET", "/lineup.json").json()}

    def fake_ffmpeg(self, script):
        return patch.object(plex_tuner, "build_tune_args", return_value=["-c", script])

    def test_discovery_points_at_the_address_plex_used(self):
        first = self.request("GET", "/discover.json").json()
        self.assertEqual(first["BaseURL"], "http://192.168.1.10:8000")
        self.assertEqual(first["LineupURL"], "http://192.168.1.10:8000/lineup.json")
        self.assertEqual(first["TunerCount"], plex_tuner.PLEX_TUNER_COUNT)
        self.assertRegex(first["DeviceID"], r"^[0-9A-F]{8}$")
        self.assertEqual(self.request("GET", "/discover.json").json()["DeviceID"], first["DeviceID"])
        self.assertIn(first["DeviceID"], self.request("GET", "/device.xml").text)

    def test_channel_scan_is_accepted(self):
        self.assertEqual(self.request("GET", "/lineup_status.json").json()["ScanInProgress"], 0)
        self.assertEqual(self.request("POST", "/lineup.post?scan=start&source=Cable").status_code, 200)

    def test_numbers_survive_removal_and_are_never_reused(self):
        self.assertEqual(self.numbers(), {"Buffalo Bills": "1000", "ESPN": "1001"})
        del state.stream_state["nfl_buf"]
        self.add_channel("nfl_mia", "Miami Dolphins")
        self.assertEqual(self.numbers(), {"ESPN": "1001", "Miami Dolphins": "1002"})
        self.add_channel("nfl_buf", "Buffalo Bills")
        self.assertEqual(self.numbers()["Buffalo Bills"], "1000")

    def test_guide_ids_are_the_lineup_numbers(self):
        numbers = set(self.numbers().values())
        guide = ET.fromstring(self.request("GET", "/plex/epg.xml").text)
        self.assertEqual({c.get("id") for c in guide.findall("channel")}, numbers)
        self.assertEqual({p.get("channel") for p in guide.findall("programme")}, numbers)
        # The Jellyfin guide keeps its tvg-ids.
        jellyfin = ET.fromstring(self.request("GET", "/epg.xml").text)
        self.assertEqual({c.get("id") for c in jellyfin.findall("channel")}, {"nfl_buf", "ESPN.us"})

    def test_multiview_audio_channels_get_their_own_number_and_guide(self):
        self.add_channel("mv1", "Grid", type="multiview", layout="side_by_side_2",
                         member_team_ids=["nfl_buf", "espn"], active_audio_team_id="nfl_buf")
        with patch.object(epg, "MULTIVIEW_AUDIO_CHANNELS", True):
            numbers = set(self.numbers().values())
            guide = ET.fromstring(self.request("GET", "/plex/epg.xml").text)
        self.assertEqual(len(numbers), 5)
        self.assertEqual({c.get("id") for c in guide.findall("channel")}, numbers)
        self.assertEqual({p.get("channel") for p in guide.findall("programme")}, numbers)

    def test_tune_streams_the_channel_and_frees_the_tuner(self):
        self.numbers()
        with self.fake_ffmpeg(SHORT) as build:
            response = self.request("GET", "/auto/v1001")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["content-type"], "video/mp2t")
        self.assertEqual(response.content, b"G" * 188)
        self.assertTrue(build.call_args.args[0].endswith("/stream/espn.m3u8"))
        self.assertFalse(plex_tuner._Tune.active)

    def test_unplayable_unknown_and_busy(self):
        self.numbers()
        with self.fake_ffmpeg(FAILING):
            self.assertEqual(self.request("GET", "/auto/v1000").status_code, 503)
        self.assertFalse(plex_tuner._Tune.active)
        self.assertEqual(self.request("GET", "/auto/v9999").status_code, 404)
        with patch.object(plex_tuner, "PLEX_TUNER_COUNT", 1):
            plex_tuner._Tune(1, "someone else")
            busy = self.request("GET", "/auto/v1000")
        self.assertEqual(busy.status_code, 503)
        self.assertIn("All Tuners In Use", busy.headers["x-hdhomerun-error"])

    def test_plex_disconnecting_stops_ffmpeg(self):
        self.numbers()

        async def go():
            sent = asyncio.Event()

            async def receive():
                await sent.wait()
                return {"type": "http.disconnect"}

            async def send(message):
                if message["type"] == "http.response.body":
                    sent.set()

            scope = {
                "type": "http", "asgi": {"version": "3.0", "spec_version": "2.3"}, "http_version": "1.1",
                "method": "GET", "scheme": "http", "path": "/auto/v1000", "raw_path": b"/auto/v1000",
                "query_string": b"", "headers": [], "client": ("127.0.0.1", 1), "server": ("127.0.0.1", 8000),
            }
            started = []
            original = plex_tuner._Tune.start

            async def start(tune, url):
                started.append(tune)
                return await original(tune, url)

            with patch.object(plex_tuner._Tune, "start", start):
                await asyncio.wait_for(main.app(scope, receive, send), 15)
            self.assertFalse(plex_tuner._Tune.active)
            await self.settle()
            self.assertIsNotNone(started[0].process.returncode)

        with self.fake_ffmpeg(ENDLESS):
            asyncio.run(go())

    def test_tuner_paths_obey_the_playback_allow_list(self):
        for path in ("/discover.json", "/device.xml", "/lineup.json", "/lineup_status.json", "/lineup.post",
                     "/plex/epg.xml", "/auto/v1000"):
            with self.subTest(path=path):
                self.assertTrue(http_hardening.is_playback_path(path))


if __name__ == "__main__":
    unittest.main()
