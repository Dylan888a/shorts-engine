import copy
from datetime import UTC, datetime, timedelta
from importlib.resources import files
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import yaml

from shorts_engine.cli import main
from shorts_engine.core import (EngineError, GateError, approval_revision, batch_slots,
                                load_config, local_time_rule, validate_config, validate_episode, validate_footage)
from shorts_engine.live import youtube_payload
from shorts_engine.media import captions
from shorts_engine.pitch import coordinate


class GateTests(unittest.TestCase):
    def setUp(self):
        self.fixture = json.loads(files("shorts_engine").joinpath("fixture.json").read_text())
        self.source = {"fixture": self.fixture["source"]}
        self.config = {**load_config(Path("config.yaml")), "PAUSE": True, "NICHE": "TBC",
                       "VIDEOS_PER_WEEK": 4, "DAILY_CAP": 2,
                       "POSTING_TIMES": [{"day": day, "time": "18:30"} for day in ("Tue", "Thu", "Sat", "Sun")]}

    def test_boolean_pause_required(self):
        with self.assertRaises(EngineError):
            validate_config({**self.config, "PAUSE": "false"})

    def test_duplicate_scripts_are_held_even_with_a_changed_hook(self):
        episode = self.fixture["episode"]
        validate_episode(episode, self.source, [])
        previous = copy.deepcopy(episode)
        episode["hook_style"] = "challenge"
        with self.assertRaisesRegex(GateError, "Narration repeats"):
            validate_episode(episode, self.source, [previous["signature"]])

    def test_incorrect_calculation_is_held(self):
        self.fixture["episode"]["contribution"]["calculation"]["expected"] = 51
        with self.assertRaisesRegex(GateError, "incorrect result"):
            validate_episode(self.fixture["episode"], self.source, [])

    def test_repeated_stock_across_providers_is_held(self):
        old = {"id": "a:2", "sha256": "abc", "frames": ["100", "1af", "2c2"], "kind": "stock"}
        new = {"id": "b:3", "sha256": "def", "frames": ["000", "1ae", "2c0"], "kind": "stock",
               "source": "https://example.org", "license": "provided"}
        with self.assertRaisesRegex(GateError, "resembles"):
            validate_footage([new], [{"footage": [old]}])

    def test_approval_binding_and_scheduled_private_payload(self):
        row = {"id": "2027-01-04-01", "target": "2027-01-05T07:30:00Z", "video_sha": "a", "thumb_sha": "b"}
        metadata = self.fixture["metadata"]
        self.assertNotEqual(approval_revision(row, metadata), approval_revision(row, {**metadata, "synthetic": True}))
        self.assertNotEqual(approval_revision(row, metadata), approval_revision({**row, "video_sha": "x"}, metadata))
        payload = youtube_payload(row, {**metadata, "synthetic": True})
        self.assertEqual(payload["status"]["privacyStatus"], "private")
        self.assertEqual(payload["status"]["publishAt"], row["target"])
        self.assertTrue(payload["status"]["containsSyntheticMedia"])

    def test_sydney_dates_and_past_upload_rejected(self):
        start = datetime(2027, 1, 4).date()
        targets = batch_slots(self.config, start)
        self.assertEqual(targets[0].astimezone(UTC).hour, 7)
        target = targets[0]
        self.assertFalse(local_time_rule(target + timedelta(minutes=1), target))
        self.assertTrue(local_time_rule(target - timedelta(minutes=30), target))

    def test_silent_pitch_caption_keeps_the_full_opening_question(self):
        episode = {"beats": [{"speech": "Penalty or indirect free kick?", "pitch": {}}]}
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            captions(episode, [3.2], path, voiced=False)
            cues = json.loads((path / "captions.json").read_text())
            self.assertEqual(cues, [{"text": "Penalty or indirect free kick?", "start": 0, "end": 3.2}])
            self.assertIn(r"{\pos(112,1452)}", (path / "captions.ass").read_text())

    def test_pitch_coordinates_hold_off_field_input(self):
        self.assertEqual(coordinate([50, 50]), (502, 825))
        with self.assertRaisesRegex(GateError, "Pitch coordinates"):
            coordinate([0, 101])

    @patch.dict("os.environ", {"GOOGLE_REFRESH_TOKEN": ""})
    @patch("shorts_engine.cli.Live", side_effect=AssertionError("An external client was started"))
    def test_dry_run_and_default_pause_do_not_open_live_client(self, live):
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "config.yaml"
            config.write_text(yaml.safe_dump(self.config))
            common = ["--config", str(config), "--out", directory]
            self.assertEqual(main([*common, "upload", "--dry-run"]), 0)
            proof = json.loads((Path(directory) / "fixture/upload-dry-run.json").read_text())
            self.assertEqual(proof["uploads"], 0)
            self.assertEqual(proof["network_calls"], 0)
            self.assertEqual(main([*common, "upload", "--live"]), 0)
        live.assert_not_called()


if __name__ == "__main__":
    unittest.main()
