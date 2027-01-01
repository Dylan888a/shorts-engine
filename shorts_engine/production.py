from collections import Counter
from datetime import date, timedelta
from importlib.resources import files
import json
from pathlib import Path
import time

from . import media
from .core import (EngineError, GateError, HOOKS, approval_revision, batch_slots, fingerprint,
                   next_batch, required, source_map, timestamp, utcnow, validate_episode,
                   validate_metadata)
from .services import APIError, ScriptProvider, TABS, secret


STAGES = ("ideas", "script", "voice", "visuals", "captions", "render", "metadata", "thumbnail", "check")
VOICE_CREDIT = "AI narration: Piper with the LibriTTS voice, based on LibriTTS (CC BY 4.0)."
PITCH_BRIEF = (
    "Every beat needs a pitch object. Use coordinates [x,y] from 0 to 100, 0 at top and left. "
    "Use players [{team:'a' or 'b', label, at, optional focus}], ball [x,y], "
    "optional orientation 'ATTACK ↑' or 'ATTACK ↓', and optional arrows "
    "[{from:[x,y],to:[x,y],kind:'pass' or 'run' or 'press'}]. "
    "An optional line {y,label} indicates the second-last defender, and an optional zone "
    "{from:[x1,y1],to:[x2,y2],label} highlights space. Design each beat as an original overhead football diagram. "
    "Make player numbers, positions and arrows agree with the lesson, and keep players within the pitch. "
    "Only use IFAB for the rules and FIFA Training Centre for tactics."
)


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


class Builder:
    def __init__(self, config, directory, *, fixture=False, http=None, recent=None):
        self.config, self.directory = config, directory
        self.directory.mkdir(parents=True, exist_ok=True)
        self.recent = recent or []
        self.fixture = json.loads(files("shorts_engine").joinpath("fixture.json").read_text()) if fixture else None
        self.sources = {"fixture": self.fixture["source"]} if fixture else source_map(config)
        self.http = http
        self.provider = None if fixture else ScriptProvider(http, config)
        self.narrator = None

    def idea(self, format_name="comparison", hook="question", excluded=None):
        if self.fixture:
            idea = self.fixture["idea"]
        else:
            required(self.sources, "sources", "Configure an approved evidence source before preparing live previews")
            supported = [{"id": key, "evidence": source["evidence"][:700]}
                         for key, source in list(self.sources.items())[:8]]
            idea = self.provider.generate(
                "Propose one original short lesson suitable for simple hand-drawn diagrams. "
                "Return topic and problem. Solve an actual viewer problem using only the supplied evidence. "
                "Avoid regulated advice, dangerous instructions, current news, real-person depictions and trivia lists.",
                {"niche": self.config["NICHE"], "format": format_name, "hook_style": hook, "sources": supported,
                 "recent_angles": [item["angle"] for item in self.recent[-12:]],
                 "excluded_attempts": excluded or []},
            )
            required(all(isinstance(idea.get(key), str) and len(idea[key]) >= 5
                         for key in ("topic", "problem")), "idea", "Candidate topic is missing its problem")
            idea.update(format=format_name, hook_style=hook)
        media.json_file(self.directory / "idea.json", idea)
        return idea

    def script(self):
        idea = read_json(self.directory / "idea.json")
        if self.fixture:
            episode = self.fixture["episode"]
        else:
            episode = self.provider.generate(
                "Write one short educational video. Aim for 60 to 95 words total. Output a JSON object with "
                "takeaway, contribution {kind, angle, source_ids, optional calculation {a,b,op,expected}}, "
                "and beats [{speech,heading,detail,items,source_ids,optional stock_query}]. "
                "Use 3 to 6 beats. The first spoken hook is at most six words, use four when possible. "
                "Put the hook in the first heading too. Each beat speech is at most 25 words, heading 68 characters, "
                "detail 108 characters, items at most three strings. Put the evidence IDs on all factual beats. "
                "Clearly label synthetic data and opinions, and balance brevity with a distinct, actionable takeaway. "
                "Only add stock_query for relevant non-identifiable supplementary footage. "
                "Use stylised diagrams, no imitation of actual app interfaces or synthetic real people/events. "
                + (PITCH_BRIEF if self.config.get("VIDEO_STYLE") == "football_pitch" else ""),
                {"idea": idea, "sources": {key: s["evidence"][:700] for key, s in list(self.sources.items())[:8]}},
            )
            episode.update(topic=idea["topic"], format=idea["format"], hook_style=idea["hook_style"])
        self.validate_script(episode)
        if not self.fixture:
            audit = self.provider.generate(
                "Check the script against the supplied evidence. Return {pass: boolean}. "
                "Fail any ungrounded claim, wrong calculation, shallow generic content, unsafe advice, "
                "invented real incident, or mismatch between visuals and the spoken lesson. "
                "Clearly labelled fictional worked examples are permitted.",
                {"script": episode, "sources": {key: s["evidence"][:700] for key, s in list(self.sources.items())[:8]}},
            )
            required(audit.get("pass") is True, "evidence review", "The evidence or originality check held this script")
        media.json_file(self.directory / "script.json", episode)
        return episode

    def validate_script(self, episode):
        try:
            validate_episode(episode, self.sources, self.recent)
            if not self.fixture and self.config.get("VIDEO_STYLE") == "football_pitch":
                required(all(isinstance(beat.get("pitch"), dict) for beat in episode["beats"]),
                         "pitch", "Each football beat needs an original pitch scene")
        except (TypeError, KeyError, AttributeError, ValueError) as error:
            raise GateError("script", "Structured script fields failed validation") from error

    def steps(self, stage):
        if stage == "ideas":
            return self.idea()
        if stage == "script":
            return self.script()
        if stage == "render":
            return media.render(read_json(self.directory / "timing.json"), self.directory)
        if stage == "thumbnail":
            return media.thumbnail(self.directory)
        if stage == "check":
            return self.check()
        episode = read_json(self.directory / "script.json")
        if stage == "voice":
            if not self.config["VOICE"].get("enabled", True):
                return media.silent_timing(episode, self.directory)
            self.narrator = self.narrator or media.Narrator(self.config["VOICE"])
            return self.narrator.render(episode, self.directory)
        if stage == "visuals":
            assets = media.visuals(episode, self.directory, self.recent,
                                   self.http if self.config.get("STOCK_FOOTAGE") else None)
            episode["signature"]["footage"] = assets
            media.json_file(self.directory / "script.json", episode)
            return assets
        if stage == "captions":
            return media.captions(episode, read_json(self.directory / "timing.json"), self.directory,
                                  voiced=self.config["VOICE"].get("enabled", True))
        if stage == "metadata":
            return self.metadata(episode)
        raise ValueError("Unknown production stage")

    def metadata(self, episode):
        if self.fixture:
            data = self.fixture["metadata"]
        else:
            data = self.provider.generate(
                "Make accurate YouTube metadata. Output title, description and hashtags (an array of up to four #strings). "
                "Use only the supplied script. Use a specific title under 85 characters and two concise description sentences.",
                {"topic": episode["topic"], "speech": episode["signature"]["script"]},
            )
            data.update(synthetic=False, kids=False, paid=False)
        return self.write_metadata(episode, data)

    def write_metadata(self, episode, data):
        data = dict(data)
        refs = {ref for beat in episode["beats"] for ref in beat.get("source_ids", [])}
        links = [self.sources[ref]["url"] for ref in sorted(refs) if self.sources[ref]["url"].startswith("https://")]
        credits = [f"{clip['author']} / {clip['source']}" for clip in episode["signature"]["footage"]
                   if clip.get("author")]
        description = data.get("description")
        required(isinstance(description, str), "metadata", "Description is missing")
        voice_credit = [VOICE_CREDIT] if self.config["VOICE"].get("enabled", True) else []
        data["description"] = "\n\n".join([description, *voice_credit, *links, *credits])
        validate_metadata(data)
        media.json_file(self.directory / "metadata.json", data)
        return data

    def check(self):
        validate_metadata(read_json(self.directory / "metadata.json"))
        result = media.verify_media(self.directory, voiced=self.config["VOICE"].get("enabled", True))
        media.json_file(self.directory / "gates.json", {"passed": True, "metrics": result})
        return result

    def run(self, format_name="comparison", hook="question", excluded=None):
        self.idea(format_name, hook, excluded)
        self.script()
        for stage in STAGES[2:-1]:
            self.steps(stage)
        return self.check()

    def render_preview(self, episode, metadata):
        self.validate_script(episode)
        media.json_file(self.directory / "script.json", episode)
        for stage in ("voice", "visuals", "captions", "render", "thumbnail"):
            self.steps(stage)
        final_episode = read_json(self.directory / "script.json")
        self.write_metadata(final_episode, metadata)
        return self.check(), final_episode["signature"]


def remember(sheet):
    history = sorted(sheet.rows("History"), key=lambda row: row["published"])[-50:]
    published = [json.loads(row["signature"]) for row in history]
    queue = sheet.rows("Queue")
    active = []
    for row in sorted(queue, key=lambda row: row["target"]):
        if row["state"] in ("review", "reserved", "scheduled", "ambiguous", "paused") and row["record"]:
            active.append(json.loads(row["record"])["signature"])
    return published + active, queue


def formats_for(config, sheet):
    mix = dict(config["FORMAT_MIX"])
    for row in sheet.rows("Changelog"):
        if row["format"] in mix and row["new"] != "":
            mix[row["format"]] = int(row["new"])
    if not mix or all(weight <= 0 for weight in mix.values()):
        raise GateError("configuration", "At least one format must have a positive weight")
    total = sum(max(0, weight) for weight in mix.values())
    used = Counter()
    selection = []
    for slot in range(config["VIDEOS_PER_WEEK"]):
        choice = max((name for name in mix if mix[name] > 0),
                     key=lambda name: (slot + 1) * mix[name] / total - used[name])
        selection.append(choice)
        used[choice] += 1
    return selection


def prepare(config, live, out, week=None):
    week = date.fromisoformat(week) if week else next_batch(utcnow())
    if week.weekday() != 0:
        raise GateError("schedule", "Batch week must begin on a Sydney Monday")
    recent, queue = remember(live.sheet)
    existing = {row["id"] for row in queue}
    formats = formats_for(config, live.sheet)
    folder = secret("GOOGLE_DRIVE_FOLDER_ID")
    hook_counts = Counter()
    unfinished = []
    used_hooks = [json.loads(row["record"])["signature"]["hook"] for row in queue
                  if row["batch"] == str(week) and row["record"]]
    hook_counts.update(used_hooks)
    for index, target in enumerate(batch_slots(config, week)):
        identity = f"{week}-{index + 1:02}"
        if identity in existing or target <= utcnow():
            continue
        previous = recent[-1].get("hook") if recent else None
        hook = min((hook for hook in HOOKS if hook != previous), key=lambda hook: hook_counts[hook])
        builder = Builder(config, out / identity, http=live.http, recent=recent)
        metrics = None
        for attempt in range(2):
            try:
                if attempt:
                    time.sleep(7)
                metrics = builder.run(formats[index], hook)
                break
            except GateError as failure:
                live.gate(identity, failure.gate, str(failure), "retry" if not attempt else "skipped")
            except APIError as failure:
                # One provider outage must not cost the rest of the week's episodes.
                live.log("API error", identity, str(failure))
                unfinished.append(identity)
                break
        if metrics is None:
            continue
        episode = read_json(builder.directory / "script.json")
        metadata = read_json(builder.directory / "metadata.json")
        try:
            video, video_url = live.google.put_file(folder, builder.directory / "short.mp4", "video/mp4")
            thumb, thumb_url = live.google.put_file(folder, builder.directory / "thumbnail.jpg", "image/jpeg")
        except APIError as failure:
            live.log("API error", identity, str(failure))
            unfinished.append(identity)
            continue
        target_string = timestamp(target)
        record = {**metrics, "signature": episode["signature"], "format": episode["format"],
                  "category_id": str(config.get("YOUTUBE_CATEGORY_ID", "27")),
                  "video": video, "thumb": thumb, "created": timestamp(utcnow()), "attempts": 0}
        row = {"id": identity, "target": target_string, **record}
        revision = approval_revision(row, metadata)
        fields = {"id": identity, "batch": str(week), "state": "review", "target": target_string,
                  "preview": video_url, "thumbnail": thumb_url, **metadata,
                  "hashtags": " ".join(metadata["hashtags"]), "revision": revision, "record": json.dumps(record)}
        live.sheet.append("Queue", [fields.get(key, "") for key in TABS["Queue"]])
        recent.append(episode["signature"])
        hook_counts[hook] += 1
        live.log("prepared", identity, "Private preview ready")
    if unfinished:
        raise EngineError("Run prepare again for episodes stopped by a service error: " + ", ".join(unfinished))
