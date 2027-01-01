from collections import Counter
from datetime import date, timedelta
import json
import logging
import re
from statistics import median

from .core import (EngineError, GateError, PACIFIC, SYDNEY, approval_revision, batch_slots, local_time_rule,
                   next_batch, parse_time, required, sha_file, timestamp, utcnow, validate_metadata)
from .services import APIError, Google, Http, Sheet, YouTube, latest_pause, send_mail


LOG = logging.getLogger(__name__)
BASE_METRICS = "views,averageViewDuration,subscribersGained"
RECONCILE_GRACE = timedelta(days=1)


class Live:
    def __init__(self, settings, load_settings):
        self.config, self.load_settings = settings, load_settings
        self.http = Http()
        self.google = Google(self.http)
        self.sheet = Sheet(self.google)
        self.youtube = YouTube(self.google, self.count)
        self.quota = None
        self.quota_date = None

    def log(self, event, identity, detail):
        self.sheet.append("Run log", [timestamp(utcnow()), event, identity, detail])
        LOG.info("%s %s", event, identity)

    def gate(self, identity, gate, reason, disposition):
        self.sheet.append("Gate failures", [timestamp(utcnow()), identity, gate, reason, disposition])
        self.log("gate", identity, f"{gate}: {disposition}")

    def count(self, bucket, units):
        day = utcnow().astimezone(PACIFIC).date()
        if self.quota is None or self.quota_date != day:
            self.quota = Counter()
            self.quota_date = day
            for row in self.sheet.rows("Run log"):
                if row["event"] == "quota" and parse_time(row["time"]).astimezone(PACIFIC).date() == day:
                    self.quota[row["id"]] += int(row["detail"])
        limit = 10000 if bucket == "general" else 100
        if self.quota[bucket] + units > limit:
            raise EngineError(f"Engine budget for YouTube's {bucket} quota reached")
        self.log("quota", bucket, units)
        self.quota[bucket] += units

    def ensure_live(self):
        if latest_pause(self.http, self.load_settings):
            raise EngineError("Publishing is paused by the latest configuration")

    def patch(self, row, **changes):
        if "record" in changes:
            changes["record"] = json.dumps(changes["record"])
        self.sheet.patch("Queue", row["_row"], changes)

    def confirm_row(self, row, record, video_id, expected_channel):
        item = self.youtube.list_video(video_id)
        if not item:
            return
        if item["snippet"]["channelId"] != expected_channel:
            raise EngineError("Uploaded video does not belong to the expected channel")
        status = item["status"]
        if status["privacyStatus"] == "public":
            if parse_time(row["target"]) > utcnow():
                self.youtube.unschedule(video_id, item)
                self.patch(row, state="held", reason="YouTube released the clip before its approved time", record=record)
                self.log("pause notice", row["id"], "Early release detected and privacy restored")
                return
            if not any(existing["id"] == row["id"] for existing in self.sheet.rows("History")):
                self.sheet.append("History", [row["id"], item["snippet"].get("publishedAt") or row["target"],
                                              video_id, record["format"], json.dumps(record["signature"]),
                                              record["duration_seconds"]])
            self.patch(row, state="published", record=record)
        elif status["privacyStatus"] == "private" and status.get("publishAt"):
            if parse_time(status["publishAt"]) != parse_time(row["target"]):
                self.youtube.unschedule(video_id, item)
                self.patch(row, state="held", reason="Unexpected YouTube release time was cancelled", record=record)
                self.log("missed slot", row["id"], "YouTube returned a schedule different from the approved time")
                return
        elif status["privacyStatus"] == "private" and not status.get("publishAt"):
            self.patch(row, state="held", reason="Upload is private and no publish time is visible", record=record)
        else:
            self.patch(row, state="held", reason="YouTube returned an unexpected visibility", record=record)
        return item

    def set_thumbnail(self, row, record, item, out):
        if record.get("thumb_set") or not item:
            return
        if item["status"]["privacyStatus"] != "private" or not item["status"].get("publishAt"):
            return
        if item.get("processingDetails", {}).get("processingStatus") != "succeeded" and item["status"].get("uploadStatus") != "processed":
            return
        path = out / (row["id"] + "-thumb.jpg")
        self.google.get_file(record["thumb"], path)
        required(sha_file(path) == record["thumb_sha"], "thumbnail", "Approved thumbnail file changed")
        self.ensure_live()
        try:
            self.youtube.thumbnail(record["video_id"], path)
        except APIError as error:
            if error.status in (400, 403):
                record["thumb_set"] = "studio"
                self.patch(row, reason="Thumbnail needs Studio follow-up", record=record)
                self.log("thumbnail", row["id"], "API rejected custom frame")
                return
            raise
        record["thumb_set"] = True
        self.patch(row, record=record)

    def fresh_approval(self, row):
        current = next((item for item in self.sheet.rows("Queue") if item["id"] == row["id"]), None)
        required(current and current["state"] == "review" and current["_row"] == row["_row"],
                 "approval", "Review queue row changed")
        return current

    def dispatch(self, out):
        self.ensure_live()
        channel = self.youtube.channel()
        playlist = channel["contentDetails"]["relatedPlaylists"]["uploads"]
        now = utcnow()
        rows = self.sheet.rows("Queue")
        active = Counter()
        releases = Counter()
        for row in rows:
            if not row["record"]:
                continue
            record = json.loads(row["record"])
            if record.get("upload_started") and parse_time(record["upload_started"]).astimezone(SYDNEY).date() == now.astimezone(SYDNEY).date():
                active["uploads"] += 1
            if row["state"] in ("reserved", "scheduled", "published", "ambiguous"):
                releases[parse_time(row["target"]).astimezone(SYDNEY).date()] += 1
        for row in rows:
            if not re.fullmatch(r"\d{4}-\d\d-\d\d-\d\d", row["id"]) or not row["record"]:
                continue
            record = json.loads(row["record"])
            try:
                if row["state"] in ("reserved", "ambiguous"):
                    found = self.youtube.reconcile_marker(playlist, "shorts-engine-" + row["id"])
                    if found:
                        record["video_id"] = found["id"]
                        self.patch(row, state="scheduled", record=record)
                        self.confirm_row(row, record, found["id"], channel["id"])
                    elif parse_time(row["target"]) + RECONCILE_GRACE < now:
                        self.patch(row, state="held", reason="No matching upload was found. Check Studio before any retry")
                        self.log("missed slot", row["id"], "Reserved upload was never found on the channel")
                    continue
                if row["state"] == "scheduled":
                    item = self.confirm_row(row, record, record["video_id"], channel["id"])
                    self.set_thumbnail(row, record, item, out)
                    continue
                if row["state"] != "review":
                    continue
                approved = metadata_from_row(row)
                revision = approval_revision({**row, **record}, approved)
                if revision != row["revision"]:
                    self.patch(row, revision=revision)
                    continue
                target = parse_time(row["target"])
                if target <= now:
                    self.patch(row, state="held", reason="The review or dispatch window has passed")
                    self.log("missed slot", row["id"], "Review or scheduling window elapsed")
                    continue
                approval = str(row["approval"]).strip()
                if approval.upper() == "REJECT":
                    self.patch(row, state="rejected", reason="Rejected during owner review")
                    continue
                if approval != revision or not local_time_rule(now, target):
                    continue
                slot_date = target.astimezone(SYDNEY).date()
                if active["uploads"] >= self.config["DAILY_CAP"] or releases[slot_date] >= self.config["DAILY_CAP"]:
                    continue
                configured = batch_slots(self.config, date.fromisoformat(row["batch"]))
                required(target in configured, "schedule", "Approved time is outside the configured posting schedule")
                path = out / (row["id"] + ".mp4")
                self.google.get_file(record["video"], path)
                required(sha_file(path) == record["video_sha"], "approval", "Approved video file changed")
                current = self.fresh_approval(row)
                required(str(current["approval"]).strip() == revision and metadata_from_row(current) == approved
                         and current["target"] == row["target"] and current["record"] == row["record"],
                         "approval", "Video or approval changed before dispatch")
                self.ensure_live()
                required(local_time_rule(utcnow(), target), "schedule", "Release window closed before upload")
                record["upload_started"] = timestamp(utcnow())
                record["attempts"] += 1
                self.patch(row, state="reserved", record=record)
                active["uploads"] += 1
                releases[slot_date] += 1
                payload = youtube_payload(row, approved, record.get("category_id", "27"))
                try:
                    video_id = self.youtube.upload(path, payload, self.ensure_live)
                except EngineError:
                    self.patch(row, state="ambiguous", reason="Upload needs reconciliation before any retry")
                    raise
                record["video_id"] = video_id
                self.patch(row, state="scheduled", record=record)
                self.log("scheduled", row["id"], "YouTube accepted a private scheduled upload")
                item = self.confirm_row(row, record, video_id, channel["id"])
                self.set_thumbnail(row, record, item, out)
            except GateError as failure:
                self.gate(row["id"], failure.gate, str(failure), "held")
                if row["state"] == "review" and not record.get("upload_started"):
                    self.patch(row, state="held", reason=str(failure))
            except APIError as failure:
                self.log("API error", row["id"], str(failure))

    def reconcile_pause(self):
        if not latest_pause(self.http, self.load_settings):
            return
        channel = self.youtube.channel()
        playlist = channel["contentDetails"]["relatedPlaylists"]["uploads"]
        for row in self.sheet.rows("Queue"):
            if row["state"] not in ("reserved", "ambiguous", "scheduled") or not row["record"]:
                continue
            record = json.loads(row["record"])
            identity = record.get("video_id")
            if not identity:
                found = self.youtube.reconcile_marker(playlist, "shorts-engine-" + row["id"])
                if not found:
                    continue
                identity = found["id"]
                record["video_id"] = identity
            item = self.youtube.list_video(identity)
            if not item or item["snippet"]["channelId"] != channel["id"]:
                continue
            if item["status"]["privacyStatus"] == "public":
                self.confirm_row(row, record, identity, channel["id"])
                self.log("pause notice", row["id"], "Already public at pause reconciliation")
                continue
            if item["status"]["privacyStatus"] != "private":
                continue
            if item["status"].get("publishAt"):
                self.youtube.unschedule(identity, item)
                checked = self.youtube.list_video(identity)
                if (not checked or checked["status"]["privacyStatus"] != "private" or checked["status"].get("publishAt")):
                    raise EngineError("Pause could not confirm cancellation. Check the scheduled videos in Studio.")
            self.patch(row, state="paused", record=record, reason="Scheduled release cancelled by PAUSE")
            self.log("paused", row["id"], "Verified private without a release time")

    def clean_previews(self):
        now = utcnow()
        for row in self.sheet.rows("Queue"):
            if row["state"] not in ("published", "rejected", "held", "paused") or not row["record"]:
                continue
            record = json.loads(row["record"])
            if record.get("expired") or parse_time(record["created"]) > now - timedelta(days=21):
                continue
            for field in ("video", "thumb"):
                if record.get(field):
                    self.google.trash(record[field])
            record["expired"] = True
            self.patch(row, record=record)


def metadata_from_row(row):
    record = {key: row[key] for key in ("title", "description", "synthetic", "kids", "paid")}
    record["hashtags"] = str(row["hashtags"]).split()
    return validate_metadata(record)


def youtube_payload(row, meta, category_id="27"):
    publish = parse_time(row["target"])
    description = meta["description"]
    if meta["hashtags"]:
        description += "\n\n" + " ".join(meta["hashtags"])
    return {
        "snippet": {"title": meta["title"], "description": description, "categoryId": category_id,
                    "defaultAudioLanguage": "en", "tags": ["shorts-engine-" + row["id"]]},
        "status": {"privacyStatus": "private", "publishAt": timestamp(publish),
                   "selfDeclaredMadeForKids": meta["kids"], "containsSyntheticMedia": meta["synthetic"],
                   "embeddable": True, "publicStatsViewable": True},
        "paidProductPlacementDetails": {"hasPaidProductPlacement": meta["paid"]},
    }


def shorts_totals(rows):
    """Add up daily Shorts rows. Average view duration is weighted by views."""
    if not rows:
        return {}
    totals = {key: sum(row[key] for row in rows) for key in ("views", "engagedViews", "subscribersGained")
              if key in rows[0]}
    watched = sum(row["views"] * row["averageViewDuration"] for row in rows)
    totals["averageViewDuration"] = round(watched / totals["views"]) if totals["views"] else 0
    return totals


def analytics(live):
    channel = live.youtube.channel()
    today = utcnow().astimezone(PACIFIC).date()
    end = today - timedelta(days=3)
    start = end - timedelta(days=6)
    results = {"start": str(start), "requested_through": str(end),
               "subscriber_total": channel["statistics"].get("subscriberCount", "hidden")}
    metrics = BASE_METRICS + ",engagedViews"
    # YouTube documents creatorContentType as a dimension, not a filter, so Shorts are picked out here.
    by_type = {"dimensions": "day,creatorContentType", "sort": "day"}
    try:
        daily = live.youtube.analytics(start, end, metrics, **by_type)
    except APIError as error:
        if error.status != 400:
            raise
        metrics = BASE_METRICS
        daily = live.youtube.analytics(start, end, metrics, **by_type)
    results["complete_through"] = daily[-1]["day"] if daily else None
    results["totals"] = {}
    results["top"], results["bottom"] = [], []
    if daily:
        through = date.fromisoformat(results["complete_through"])
        results["totals"] = shorts_totals(
            [row for row in daily if str(row["creatorContentType"]).upper() == "SHORTS"])
        history = [r for r in live.sheet.rows("History") if parse_time(r["published"]).astimezone(PACIFIC).date() < through]
        ids = {row["video_id"]: row["id"] for row in history[-100:]}
        if ids:
            # Top-video reports only sort from highest to lowest, so the lowest three come off the end.
            rows = live.youtube.analytics(start, through, metrics, dimensions="video", sort="-views",
                                          filters="video==" + ",".join(ids), maxResults=len(ids))
            ranked = [{**row, "episode": ids.get(row["video"], row["video"])} for row in rows]
            results["top"], results["bottom"] = ranked[:3], ranked[::-1][:3]
    live.sheet.clear("Analytics cache")
    live.sheet.append("Analytics cache", [str(today), json.dumps(results)])
    return results


def percentiles(values):
    return [sum((other < val) + .5 * (other == val) for other in values) / len(values)
            for val in values]


def feedback(live):
    if live.config.get("DERIVED_METRICS_APPROVED") is not True:
        return ["Native metrics only. Topic allocation remains owner-controlled."]
    week = str(next_batch(utcnow()))
    changelog = live.sheet.rows("Changelog")
    if any(row["week"] == week for row in changelog):
        return ["Feedback already applied for the next batch."]
    mix = dict(live.config["FORMAT_MIX"])
    for row in changelog:
        if row["format"] in mix:
            mix[row["format"]] = int(row["new"])
    current = utcnow().astimezone(PACIFIC).date()
    cohorts = {}
    for item in live.sheet.rows("History")[-60:]:
        if item["format"] not in mix or mix[item["format"]] <= 0:
            continue
        first = parse_time(item["published"]).astimezone(PACIFIC).date() + timedelta(days=1)
        last = first + timedelta(days=6)
        if last > current - timedelta(days=3) or first < current - timedelta(days=90):
            continue
        rows = live.youtube.analytics(first, last, BASE_METRICS, dimensions="day",
                                      filters="video==" + item["video_id"], sort="day")
        if not rows or rows[-1]["day"] != str(last):
            continue
        complete = live.youtube.analytics(first, last, BASE_METRICS, filters="video==" + item["video_id"])
        if complete:
            cohorts.setdefault(int(float(item["duration"]) // 10), []).append((item["format"], complete[0]))
    scores = {}
    for cohort in cohorts.values():
        if len(cohort) < 4 or len({name for name, _ in cohort}) < 2:
            continue
        columns = [percentiles([metrics[key] for _, metrics in cohort]) for key in BASE_METRICS.split(",")]
        for (name, _), measures in zip(cohort, zip(*columns)):
            score = sum(weight * value for weight, value in zip((.45, .35, .20), measures))
            scores.setdefault(name, []).append(score)
    mature = {name: median(values) for name, values in scores.items() if len(values) >= 5}
    if len(mature) < 2:
        return ["Insufficient mature clips in comparable length groups."]
    strongest, weakest = max(mature, key=mature.get), min(mature, key=mature.get)
    if strongest == weakest or mature[strongest] - mature[weakest] < .10:
        return ["No clear topic performance difference this week."]
    prior = sorted({row["week"] for row in changelog if row["format"] in mix})
    previous_week = str(date.fromisoformat(week) - timedelta(days=7))
    consecutive = bool(prior and prior[-1] == previous_week and any(
        row["week"] == previous_week and row["format"] == weakest and "weak" in row["reason"] for row in changelog))
    weak_weight = mix[weakest]
    low = max(0 if consecutive and len([w for w in mix.values() if w > 0]) > 2 else 1, weak_weight - 1)
    high = mix[strongest] + (weak_weight - low)
    reason = "Engine score for first seven complete reporting days, comparing similar lengths"
    low_reason = ("retired after consecutive weak evaluations" if low == 0 else "weak evaluation")
    live.sheet.append_many("Changelog", [
        [week, weakest, weak_weight, low, f"{reason}, {low_reason}"],
        [week, strongest, mix[strongest], high, f"{reason}, strongest format"],
    ])
    return [f"{weakest} {weak_weight} → {low} ({low_reason})", f"{strongest} {mix[strongest]} → {high}"]


def report(live, stats, decisions, out):
    now = utcnow()
    since = now - timedelta(days=7)
    period = now.astimezone(SYDNEY).date()
    period -= timedelta(days=period.weekday())
    log = [row for row in live.sheet.rows("Run log") if parse_time(row["time"]) >= since]
    failures = [row for row in live.sheet.rows("Gate failures") if parse_time(row["time"]) >= since]
    quota = Counter()
    for row in log:
        if row["event"] == "quota":
            quota[row["id"]] += int(row["detail"])
    totals = stats["totals"]
    lines = ["shorts-engine weekly digest", "",
             f"Native Analytics window {stats['start']} to {stats['complete_through'] or 'data pending'} (YouTube reporting dates)",
             f"Views {totals.get('views', 'pending')} | engaged views {totals.get('engagedViews', 'unavailable')} | "
             f"subscribers gained {totals.get('subscribersGained', 'pending')} | total subscribers {stats['subscriber_total']}",
             f"Engine quota estimates, past seven days {dict(quota)}", ""]
    for label in ("top", "bottom"):
        lines.append(f"{label.capitalize()} three Shorts by native views")
        lines.extend(f"- {row['episode']} | {row['views']} views | {row['averageViewDuration']}s average | "
                     f"{row['subscribersGained']} subscribers gained" for row in stats[label])
        if not stats[label]:
            lines.append("- No eligible data yet")
    lines.extend(["", "Gate failures", *[f"- {r['id']} | {r['gate']} | {r['reason']} | {r['disposition']}" for r in failures]])
    if not failures:
        lines.append("- None recorded")
    issues = [f"- {r['id']} | {r['event']} | {r['detail']}" for r in log
              if r["event"] in ("API error", "missed slot", "thumbnail", "pause notice")]
    lines.extend(["", "Publishing exceptions", *(issues or ["- None recorded"]), "",
                  "Topic mix", *[f"- {decision}" for decision in decisions], "",
                  "Review the private queue", f"https://docs.google.com/spreadsheets/d/{live.sheet.identity}/edit"])
    content = "\n".join(lines) + "\n"
    (out / "weekly-report.txt").write_text(content, encoding="utf-8")
    if any(row["event"] in ("report reserved", "report sent") and row["id"] == str(period) for row in log):
        return
    live.log("report reserved", str(period), "One email attempt per Sydney reporting week")
    try:
        send_mail(live.google, content, f"shorts-engine weekly digest · {period}")
    except EngineError:
        live.log("report uncertain", str(period), "Delivery failed or was ambiguous")
        raise
    live.log("report sent", str(period), "Gmail accepted the message")
