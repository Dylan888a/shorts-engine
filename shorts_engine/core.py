from collections import Counter
from datetime import UTC, datetime, time, timedelta
from decimal import Decimal, DecimalException
from difflib import SequenceMatcher
from hashlib import sha256
import json
from pathlib import Path
import re
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

import yaml


SYDNEY = ZoneInfo("Australia/Sydney")
PACIFIC = ZoneInfo("America/Los_Angeles")
DAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
HOOKS = ("result", "mistake", "question", "comparison", "challenge")
RENDER_WIDTH = 1080
RENDER_HEIGHT = 1920
FPS = 30
VOICE_ID = "en_US-libritts-high"


class EngineError(Exception):
    pass


class GateError(EngineError):
    def __init__(self, gate, reason):
        self.gate = gate
        super().__init__(reason)


def utcnow():
    return datetime.now(UTC)


def timestamp(value):
    return value.astimezone(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def parse_time(value):
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        raise ValueError("Timestamp must include an offset")
    return parsed


def sha_file(path):
    with Path(path).open("rb") as file:
        from hashlib import file_digest
        return file_digest(file, "sha256").hexdigest()


def fingerprint(value):
    return sha256(json.dumps(value, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def norm(text):
    return " ".join(re.findall(r"[^\W_]+", text.lower()))


def required(condition, gate, message):
    if not condition:
        raise GateError(gate, message)


def load_config(path):
    with Path(path).open(encoding="utf-8") as file:
        return validate_config(yaml.safe_load(file))


def validate_config(config):
    if not isinstance(config, dict) or type(config.get("PAUSE")) is not bool:
        raise EngineError("config.yaml must contain a boolean PAUSE")
    target = config.get("VIDEOS_PER_WEEK")
    cap = config.get("DAILY_CAP")
    slots = config.get("POSTING_TIMES")
    if config.get("TIMEZONE") != SYDNEY.key or not isinstance(config.get("NICHE"), str):
        raise EngineError("Set TIMEZONE to Australia/Sydney and supply a NICHE string")
    if type(target) is not int or not 3 <= target <= 10 or type(cap) is not int or not 1 <= cap <= 2:
        raise EngineError("Set VIDEOS_PER_WEEK to 3–10 and DAILY_CAP to 1 or 2")
    if not isinstance(slots, list) or len(slots) < target or len(slots) > 14:
        raise EngineError("Supply at least one unique posting slot per weekly video")
    times = []
    for slot in slots:
        if not isinstance(slot, dict) or slot.get("day") not in DAYS:
            raise EngineError("Each slot needs a three-letter weekday")
        clock = slot.get("time")
        if not isinstance(clock, str) or not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", clock):
            raise EngineError("Posting slots use HH:MM local time")
        if "02:00" <= clock < "03:00" and slot["day"] == "Sun":
            raise EngineError("Sunday 02:00–02:59 is ambiguous during Sydney clock changes")
        times.append((slot["day"], clock))
    counts = Counter(day for day, _ in times)
    if len(set(times)) != len(times) or max(counts.values()) > cap:
        raise EngineError("Posting slots must be unique and obey DAILY_CAP")
    voice = config.get("VOICE", {})
    if type(voice.get("enabled", True)) is not bool:
        raise EngineError("VOICE.enabled must be true or false")
    if voice.get("model") != VOICE_ID or not 0 <= int(voice.get("speaker", 0)) < 904:
        raise EngineError("Choose a speaker from the bundled LibriTTS high voice model")
    if config.get("VIDEO_STYLE", "default") not in ("default", "football_pitch"):
        raise EngineError("VIDEO_STYLE must be default or football_pitch")
    if not re.fullmatch(r"[1-9]\d?", str(config.get("YOUTUBE_CATEGORY_ID", "27"))):
        raise EngineError("YOUTUBE_CATEGORY_ID must be a YouTube category number")
    return config


def batch_slots(config, monday):
    return [
        datetime.combine(monday + timedelta(days=DAYS.index(slot["day"])),
                         time.fromisoformat(slot["time"]), SYDNEY)
        for slot in sorted(config["POSTING_TIMES"], key=lambda s: (DAYS.index(s["day"]), s["time"]))
    ][:config["VIDEOS_PER_WEEK"]]


def next_batch(now):
    day = now.astimezone(SYDNEY).date()
    return day + timedelta(days=7 - day.weekday())


def source_map(config):
    domains = {s.lower() for s in config.get("SOURCE_DOMAINS", [])}
    sources = {}
    for item in config.get("SOURCES", []):
        source = urlsplit(item["url"])
        if (source.scheme != "https" or source.hostname not in domains or source.username
                or source.password or not item.get("evidence") or item["id"] in sources):
            raise EngineError("Supply unique sources with HTTPS allowlisted URLs and evidence excerpts")
        sources[item["id"]] = item
    return sources


def validate_metadata(metadata):
    title = metadata.get("title", "")
    description = metadata.get("description", "")
    tags = metadata.get("hashtags", [])
    required(isinstance(title, str) and 5 <= len(title) <= 100 and not re.search(r"[<>\r\n]", title),
             "metadata", "Title must be specific and 5–100 characters")
    required(isinstance(description, str) and 10 <= len(description.encode()) <= 4500 and not re.search(r"[<>]", description),
             "metadata", "Description must be between 10 and 4500 UTF-8 bytes")
    required(isinstance(tags, list) and len(tags) <= 5 and len(set(tags)) == len(tags)
             and all(re.fullmatch(r"#[\w]{1,35}", tag) for tag in tags),
             "metadata", "Use up to five unique, relevant hashtags")
    required(all(type(metadata.get(k)) is bool for k in ("synthetic", "kids", "paid")),
             "disclosure", "Synthetic media, audience and paid-promotion decisions must be explicit")
    return metadata


def duplicate(text, previous, floor):
    candidate, past = norm(text), norm(previous)
    if not past or not candidate:
        return False
    if candidate == past or SequenceMatcher(None, candidate, past, autojunk=False).ratio() >= floor:
        return True
    words, old_words = set(candidate.split()), set(past.split())
    return len(words) >= 5 and len(words & old_words) / len(words | old_words) >= floor


def validate_episode(episode, sources, recent):
    required(episode.get("hook_style") in HOOKS, "hook", "Use a recognised hook format")
    beats = episode.get("beats", [])
    required(isinstance(beats, list) and 3 <= len(beats) <= 7, "script", "Use three to seven spoken beats")
    for beat in beats:
        required(all(isinstance(beat.get(k), str) and beat[k].strip() for k in ("speech", "heading", "detail")),
                 "script", "Each beat needs narration and a distinct visual instruction")
        required(len(beat["heading"]) <= 68 and len(beat["detail"]) <= 108 and len(beat["speech"].split()) <= 25,
                 "script", "Beat text does not fit the visual or caption bounds")
        refs = beat.get("source_ids", [])
        required(isinstance(refs, list) and all(ref in sources for ref in refs), "sources", "Unknown source reference")
    words = episode["beats"][0]["speech"].split()
    required(1 <= len(words) <= 6, "hook", "Keep the spoken hook to six words or fewer")
    script = " ".join(beat["speech"] for beat in beats)
    required(25 <= len(script.split()) <= 145, "script", "Script word count is outside safe narration bounds")
    contribution = episode.get("contribution", {})
    required(contribution.get("kind") in {"worked_example", "fact", "comparison", "opinion"},
             "originality", "State the original contribution")
    element = contribution.get("angle", "")
    required(len(norm(element).split()) >= 5 and len(norm(episode.get("takeaway", "")).split()) >= 4,
             "originality", "Include a specific original angle and conclusion")
    refs = contribution.get("source_ids", [])
    required(isinstance(refs, list) and bool(refs) and all(ref in sources for ref in refs),
             "sources", "The original angle needs evidence from the supplied source cards")
    required(set(refs).issubset({ref for beat in beats for ref in beat.get("source_ids", [])}),
             "sources", "Link the evidence to the actual spoken beats")
    check = contribution.get("calculation")
    if check is not None:
        try:
            a, b, expected = (Decimal(str(check[key])) for key in ("a", "b", "expected"))
            operation = check["op"]
            result = {"+": Decimal.__add__, "-": Decimal.__sub__, "*": Decimal.__mul__, "/": Decimal.__truediv__}[operation](a, b)
        except (KeyError, TypeError, DecimalException) as error:
            raise GateError("originality", "Worked example cannot be calculated") from error
        required(expected.is_finite() and abs(result - expected) <= Decimal("0.0001"),
                 "originality", "Worked example has an incorrect result")
    signatures = recent
    if signatures:
        required(episode["hook_style"] != signatures[-1].get("hook"), "hook", "Adjacent hook style repeats")
    for previous in signatures:
        required(not duplicate(script, previous.get("script", ""), .78), "repeated script", "Narration repeats a recent episode")
        required(not duplicate(element, previous.get("angle", ""), .72), "repeated angle", "Episode angle repeats a recent lesson")
        required(not duplicate(episode["takeaway"], previous.get("takeaway", ""), .78),
                 "repeated takeaway", "Conclusion repeats a recent lesson")
    episode["signature"] = {"script": script, "angle": element, "takeaway": episode["takeaway"],
                            "hook": episode["hook_style"], "footage": []}


def validate_footage(footage, recent):
    for unit in footage:
        required(unit.get("id") and unit.get("license") and unit.get("source") and unit.get("sha256")
                 and unit.get("frames"), "rights", "Footage is missing provenance or fingerprints")
        for previous in recent:
            for old in previous.get("footage", []):
                same_image = unit.get("kind") != "diagram" and old.get("kind") != "diagram" and len(
                    old.get("frames", [])) == len(unit["frames"]) and all(
                    (int(a, 16) ^ int(b, 16)).bit_count() <= 4
                    for a, b in zip(unit["frames"], old["frames"]))
                required(not (unit["id"] == old["id"] or unit["sha256"] == old["sha256"] or same_image),
                         "repeated footage", "Footage resembles an asset from a recent episode")


def approval_revision(row, metadata):
    values = [row["id"], row["target"], row["video_sha"], row["thumb_sha"]]
    if "category_id" in row:
        values.append(row["category_id"])
    return fingerprint([*values, metadata])[:20]


def local_time_rule(now, target, ahead=75):
    delta = (target.astimezone(UTC) - now.astimezone(UTC)).total_seconds()
    return 60 < delta <= ahead * 60
