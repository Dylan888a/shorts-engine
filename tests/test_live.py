from collections import Counter
from datetime import UTC, datetime, timedelta
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from shorts_engine.core import EngineError, GateError, approval_revision, load_config, timestamp
from shorts_engine.live import Live, analytics, metadata_from_row
from shorts_engine.production import prepare
from shorts_engine.services import APIError


NOW = datetime(2027, 1, 5, 7, 0, tzinfo=UTC)
CHANNEL = {"id": "UC1", "contentDetails": {"relatedPlaylists": {"uploads": "UU1"}},
           "statistics": {"subscriberCount": "5"}}


class FakeSheet:
    def __init__(self, **tabs):
        self.tabs = tabs

    def rows(self, tab):
        return [dict(row) for row in self.tabs.get(tab, [])]

    def patch(self, tab, index, values):
        next(row for row in self.tabs[tab] if row["_row"] == index).update(values)

    def append(self, tab, values):
        self.tabs.setdefault(tab + " appended", []).append(values)

    def clear(self, tab):
        pass


def make_live(**tabs):
    live = Live.__new__(Live)
    live.config = load_config(Path("config.yaml"))
    live.sheet = FakeSheet(**tabs)
    live.youtube, live.google, live.http = MagicMock(), MagicMock(), MagicMock()
    live.youtube.channel.return_value = CHANNEL
    live.ensure_live = lambda: None
    return live


def queue_row(**changes):
    record = {"video": "v", "thumb": "t", "video_sha": "a", "thumb_sha": "b", "attempts": 0, "format": "ref_call",
              "category_id": "17", "signature": {}, "duration_seconds": 20, "created": timestamp(NOW)}
    row = {"_row": 2, "id": "2027-01-04-01", "batch": "2027-01-04", "state": "review",
           "target": "2027-01-05T07:30:00Z", "title": "Offside at the pass", "description": "A clear description.",
           "hashtags": "#football", "synthetic": False, "kids": False, "paid": False, "approval": "", "reason": "",
           "record": json.dumps(record)}
    row["revision"] = approval_revision({**row, **record}, metadata_from_row(row))
    return {**row, **changes}


@patch("shorts_engine.live.utcnow", return_value=NOW)
class DispatchTests(unittest.TestCase):
    def dispatch(self, row):
        live = make_live(Queue=[row])
        live.youtube.upload.return_value = "vid"
        live.youtube.list_video.return_value = None
        live.youtube.reconcile_marker.return_value = None
        with tempfile.TemporaryDirectory() as directory, patch("shorts_engine.live.sha_file", return_value="a"):
            live.dispatch(Path(directory))
        return live, live.sheet.tabs["Queue"][0]

    def test_approval_pasted_with_spaces_still_schedules(self, _):
        row = queue_row()
        row["approval"] = f" {row['revision']}\n"
        live, saved = self.dispatch(row)
        live.youtube.upload.assert_called_once()
        self.assertEqual(saved["state"], "scheduled")

    def test_unapproved_or_wrong_revision_never_uploads(self, _):
        for approval in ("", "yes", "0" * 20):
            live, saved = self.dispatch(queue_row(approval=approval))
            live.youtube.upload.assert_not_called()
            self.assertEqual(saved["state"], "review")

    def test_reject_in_any_case_is_recorded(self, _):
        live, saved = self.dispatch(queue_row(approval="Reject "))
        live.youtube.upload.assert_not_called()
        self.assertEqual(saved["state"], "rejected")

    def test_lost_reservation_is_held_only_after_the_grace_period(self, _):
        recent = self.dispatch(queue_row(state="ambiguous", target=timestamp(NOW - timedelta(hours=20))))[1]
        self.assertEqual(recent["state"], "ambiguous")
        live, old = self.dispatch(queue_row(state="ambiguous", target=timestamp(NOW - timedelta(hours=25))))
        self.assertEqual(old["state"], "held")
        live.youtube.upload.assert_not_called()


class AnalyticsTests(unittest.TestCase):
    def test_report_uses_documented_queries_and_ignores_other_content(self):
        history = [{"_row": n, "id": f"e{n}", "published": "2026-12-20T00:00:00Z", "video_id": f"v{n}"}
                   for n in range(1, 6)]
        live = make_live(History=history)
        queries = []

        def answer(start, end, metrics, **params):
            queries.append(params)
            if params["dimensions"] == "video":
                return [{"video": f"v{n}", "views": 60 - n * 10} for n in range(1, 6)]
            base = {"engagedViews": 1, "subscribersGained": 1}
            return [{"day": "2027-01-01", "creatorContentType": "shorts", "views": 30, "averageViewDuration": 10, **base},
                    {"day": "2027-01-02", "creatorContentType": "SHORTS", "views": 10, "averageViewDuration": 20, **base},
                    {"day": "2027-01-02", "creatorContentType": "videoOnDemand", "views": 999, "averageViewDuration": 1, **base}]

        live.youtube.analytics.side_effect = answer
        result = analytics(live)
        self.assertEqual(result["totals"], {"views": 40, "engagedViews": 2, "subscribersGained": 2,
                                            "averageViewDuration": 12})
        self.assertEqual([row["episode"] for row in result["top"]], ["e1", "e2", "e3"])
        self.assertEqual([row["episode"] for row in result["bottom"]], ["e5", "e4", "e3"])
        for query in queries:
            self.assertNotIn("creatorContentType", query.get("filters", ""))
            if query["dimensions"] == "video":
                self.assertTrue(query["sort"].startswith("-"))

    def test_no_data_yet_is_reported_as_pending(self):
        live = make_live()
        live.youtube.analytics.return_value = []
        result = analytics(live)
        self.assertIsNone(result["complete_through"])
        self.assertEqual((result["totals"], result["top"], result["bottom"]), ({}, [], []))


class PrepareTests(unittest.TestCase):
    def run_prepare(self, outcomes):
        live = make_live()
        live.google.put_file.return_value = ("file", "https://drive.example/file")
        episode = {"signature": {"hook": "question", "footage": []}, "format": "ref_call"}
        metadata = {"title": "Offside at the pass", "description": "A clear description.", "hashtags": [],
                    "synthetic": False, "kids": False, "paid": False}
        metrics = {"video_sha": "a", "thumb_sha": "b", "duration_seconds": 20}
        calls = Counter()

        class FakeBuilder:
            def __init__(self, config, directory, **_):
                self.directory = directory

            def run(self, *_):
                calls[self.directory.name] += 1
                outcome = outcomes.get(self.directory.name)
                if outcome:
                    raise outcome
                return dict(metrics)

        with patch("shorts_engine.production.Builder", FakeBuilder), \
                patch("shorts_engine.production.read_json", side_effect=lambda p: episode if p.name == "script.json" else metadata), \
                patch("shorts_engine.production.secret", return_value="folder"), \
                patch("shorts_engine.production.time.sleep"), \
                patch("shorts_engine.production.utcnow", return_value=datetime(2027, 1, 3, tzinfo=UTC)):
            try:
                prepare(live.config, live, Path("unused"), "2027-01-04")
                error = None
            except EngineError as failure:
                error = failure
        return live, calls, error, [row[0] for row in live.sheet.tabs.get("Queue appended", [])]

    def test_one_service_error_does_not_cost_the_rest_of_the_week(self):
        _, calls, error, queued = self.run_prepare({"2027-01-04-02": APIError("Groq", 503)})
        self.assertEqual(queued, ["2027-01-04-01", "2027-01-04-03", "2027-01-04-04"])
        self.assertEqual(calls["2027-01-04-02"], 1)
        self.assertIn("2027-01-04-02", str(error))

    def test_gate_failure_is_retried_once_then_skipped(self):
        _, calls, error, queued = self.run_prepare({"2027-01-04-01": GateError("script", "held")})
        self.assertEqual(calls["2027-01-04-01"], 2)
        self.assertEqual(len(queued), 3)
        self.assertIsNone(error)


if __name__ == "__main__":
    unittest.main()
