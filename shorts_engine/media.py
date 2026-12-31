import io
import json
import os
from pathlib import Path
import re
import subprocess
import textwrap
import urllib.request
import wave

from PIL import Image, ImageDraw, ImageFont

from .core import (EngineError, FPS, GateError, RENDER_HEIGHT, RENDER_WIDTH, VOICE_ID,
                   fingerprint, norm, required, sha_file, validate_footage)
from .services import stock_clip
from .pitch import ball_overlay, draw_scene


MODEL_REV = "b35e8d70c72a6e090b48d2886a80bce91d8a9593"
MODEL_FILES = {
    f"{VOICE_ID}.onnx": "9127a559e11603f10b366d1a20ac7426826081dbc521de4c2420c57728d73f0f",
    f"{VOICE_ID}.onnx.json": "2efdc6d7f954588b8180132cbd9b8001933fdd00932c92bc92fd0d2028a9eb3d",
}
W, H = RENDER_WIDTH, RENDER_HEIGHT


def json_file(path, data):
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def command(program, args, cwd):
    try:
        result = subprocess.run([program, *args], cwd=cwd, check=False, capture_output=True, timeout=360)
    except (OSError, subprocess.TimeoutExpired) as error:
        raise EngineError(f"{program} is unavailable or timed out") from error
    if result.returncode:
        (cwd / "media-error.log").write_bytes(result.stderr[-6000:])
        raise GateError("media", f"{program} failed. See the local media-error.log.")
    return result


def ffmpeg(args, cwd):
    return command("ffmpeg", ["-nostdin", "-hide_banner", "-loglevel", "error", "-y", "-filter_threads", "2", *args], cwd)


def install_voice(directory):
    directory.mkdir(parents=True, exist_ok=True)
    for name, digest in MODEL_FILES.items():
        path = directory / name
        if path.is_file() and sha_file(path) == digest:
            continue
        url = f"https://huggingface.co/rhasspy/piper-voices/resolve/{MODEL_REV}/en/en_US/libritts/high/{name}"
        temp = path.with_suffix(".tmp")
        try:
            with urllib.request.urlopen(url, timeout=90) as source, temp.open("wb") as output:
                while data := source.read(1024 * 1024):
                    output.write(data)
                    if output.tell() > 145_000_000:
                        raise EngineError("Unexpected Piper model size")
            if sha_file(temp) != digest:
                raise EngineError("Piper model checksum does not match the pinned revision")
            temp.replace(path)
        finally:
            temp.unlink(missing_ok=True)


class Narrator:
    def __init__(self, config):
        from piper_tts import PiperVoice, SynthesisConfig
        model = Path(config["model_dir"])
        for filename, digest in MODEL_FILES.items():
            path = model / filename
            if not path.is_file() or sha_file(path) != digest:
                raise EngineError("Run install-voice to install and verify the pinned Piper voice")
        self.voice = PiperVoice.load(model / f"{VOICE_ID}.onnx")
        self.settings = SynthesisConfig(speaker_id=config.get("speaker", 0), length_scale=0.94)
        self.pronunciations = config.get("pronunciations", {})

    def render(self, episode, directory):
        times = []
        for index, beat in enumerate(episode["beats"]):
            speech = beat["speech"]
            for old, new in self.pronunciations.items():
                speech = re.sub(rf"\b{re.escape(old)}\b", lambda _: new, speech, flags=re.IGNORECASE)
            name = f"voice-{index:02}.wav"
            with wave.open(str(directory / name), "wb") as file:
                self.voice.synthesize_wav(speech, file, self.settings)
            with wave.open(str(directory / name), "rb") as file:
                times.append(file.getnframes() / file.getframerate())
        required(0 < times[0] <= 2.25, "hook", "First spoken hook is too long for the two-second opening")
        required(5 <= sum(times) <= 59.5, "duration", "Narrated cut exceeds the supported length")
        json_file(directory / "timing.json", times)
        return times


def silent_timing(episode, directory):
    durations = []
    for index, beat in enumerate(episode["beats"]):
        seconds = max(2.3, 0.6 + len(beat["speech"].split()) * 0.35)
        name = directory / f"voice-{index:02}.wav"
        with wave.open(str(name), "wb") as file:
            file.setparams((1, 2, 24000, 0, "NONE", "not compressed"))
            file.writeframes(bytes(round(seconds * 24000) * 2))
        durations.append(seconds)
    required(5 <= sum(durations) < 59.5, "duration", "Caption reading time exceeds the cut length")
    json_file(directory / "timing.json", durations)
    return durations


def font(size, bold=False):
    names = ["DejaVuSans-Bold.ttf" if bold else "DejaVuSans.ttf", "arialbd.ttf" if bold else "arial.ttf"]
    for name in names:
        try:
            return ImageFont.truetype(name, size)
        except OSError:
            continue
    windows = Path(os.environ.get("SystemRoot", "C:/Windows")) / "Fonts" / names[-1]
    try:
        return ImageFont.truetype(str(windows), size)
    except OSError as error:
        raise EngineError("Install DejaVu Sans or Arial to render the diagrams") from error


def wrapped(draw, words, face, width, lines):
    rows = [""]
    for word in words.split():
        test = f"{rows[-1]} {word}".strip()
        if draw.textlength(word, font=face) > width:
            raise GateError("visual", "One word exceeds the diagram's safe width")
        if draw.textlength(test, font=face) > width:
            rows.append(word)
        else:
            rows[-1] = test
    if len(rows) > lines:
        raise GateError("visual", "Visual text would overflow the safe area")
    return "\n".join(rows)


def diagram(episode, beat, index, count, path, stock=False):
    palettes = [
        ("#f3efdf", "#162d27", "#d8ef9c", "#315d45"),
        ("#f9eadb", "#4e261e", "#f4bc9d", "#8a4438"),
        ("#e8edf8", "#1e2d50", "#b8c9f1", "#415d9e"),
    ]
    palette = palettes[(index + len(episode["topic"])) % len(palettes)]
    paper, ink, accent, secondary = palette
    image = Image.new("RGB", (W, H), paper)
    draw = ImageDraw.Draw(image)
    draw.rectangle((0, 0, W, 27), fill=ink)
    draw.rounded_rectangle((76, 181, 876, 1200), radius=47, fill=ink)
    draw.rounded_rectangle((125, 247, 450, 309), radius=30, fill=accent)
    show = "THE QUESTION" if index == 0 else ("THE RESULT" if index == count - 1 else "THE EXAMPLE")
    draw.text((151, 259), show, font=font(29, True), fill=ink)
    headline = font(66, True)
    draw.multiline_text((125, 358), wrapped(draw, beat["heading"], headline, 650, 3),
                        font=headline, fill=paper, spacing=12)
    details = font(49)
    draw.multiline_text((125, 654), wrapped(draw, beat["detail"], details, 655, 3),
                        font=details, fill=accent, spacing=12)
    items = beat.get("items", [])
    required(isinstance(items, list) and len(items) <= 3 and all(isinstance(item, str) for item in items),
             "visual", "Use up to three textual values in a diagram")
    if not stock:
        for i, item in enumerate(items):
            top = 873 + 87 * i
            draw.rounded_rectangle((123, top, 821, top + 70), radius=20, fill=paper)
            face = font(37, True)
            draw.text((151, top + 13), wrapped(draw, item, face, 630, 1), font=face, fill=secondary)
    draw.line((88, 1252, 865, 1252), fill=secondary, width=4)
    draw.line((88, 1252, 88 + round(777 * (index + 1) / count), 1252), fill=ink, width=9)
    image.save(path)


def difference_hash(image):
    pixels = list(image.convert("L").resize((9, 8), Image.Resampling.LANCZOS).getdata())
    return f"{sum((pixels[row * 9 + col] > pixels[row * 9 + col + 1]) << (row * 8 + col) for row in range(8) for col in range(8)):016x}"


def video_fingerprints(path):
    directory = path.parent
    data = command("ffprobe", ["-v", "error", "-show_entries", "format=duration", "-of", "json", path.name],
                   directory).stdout
    try:
        duration = float(json.loads(data)["format"]["duration"])
    except (TypeError, ValueError, KeyError) as error:
        raise GateError("visual", "Footage duration is unavailable") from error
    required(duration > .3, "visual", "Stock footage is too short")
    frames = []
    for share in (.18, .5, .82):
        frame = ffmpeg(["-ss", str(duration * share), "-i", path.name, "-frames:v", "1",
                        "-vf", "scale=90:80", "-f", "image2pipe", "-vcodec", "png", "-"], directory).stdout
        with Image.open(io.BytesIO(frame)) as image:
            frames.append(difference_hash(image))
    return frames


def visuals(episode, directory, recent, http=None):
    footage = []
    motions = []
    if any("pitch" in beat for beat in episode["beats"]):
        ball_overlay(directory / "pitch-ball.png")
    for index, beat in enumerate(episode["beats"]):
        name = f"visual-{index:02}"
        stock = bool(http is not None and index and beat.get("stock_query"))
        if stock:
            path = directory / f"{name}.mp4"
            provenance = stock_clip(http, beat["stock_query"], path)
            provenance.update(kind="stock", sha256=sha_file(path), frames=video_fingerprints(path))
            validate_footage([provenance], recent + [{"footage": footage}])
            footage.append(provenance)
        picture = directory / f"{name}.png"
        if "pitch" in beat:
            required(not stock, "pitch", "Pitch diagrams must use original assets")
            try:
                frame, motion = draw_scene(beat, index, len(episode["beats"]), episode["format"], font)
            except (KeyError, TypeError, ValueError) as error:
                raise GateError("pitch", "Pitch layout is missing required fields") from error
            frame.save(picture)
            motions.append(motion)
        else:
            diagram(episode, beat, index, len(episode["beats"]), picture, stock)
            motions.append(None)
        details = fingerprint([norm(beat["heading"]), norm(beat["detail"]),
                               beat.get("pitch", beat.get("items", []))])
        with Image.open(picture) as image:
            generated = {"id": f"diagram:{details}", "source": "engine-generated",
                         "license": "original diagram", "kind": "diagram",
                         "sha256": sha_file(picture), "frames": [difference_hash(image)]}
        validate_footage([generated], recent + [{"footage": footage}])
        footage.append(generated)
    episode["signature"]["footage"] = footage
    json_file(directory / "provenance.json", footage)
    json_file(directory / "motion.json", motions)
    return footage


def ass_time(seconds):
    ticks = max(0, round(seconds * 100))
    whole, fraction = divmod(ticks, 100)
    minutes, second = divmod(whole, 60)
    return f"{minutes // 60}:{minutes % 60:02}:{second:02}.{fraction:02}"


def caption_groups(text):
    groups = []
    for word in text.split():
        if not groups or len(groups[-1]) + len(word) > 27 or len(groups[-1].split()) == 6:
            groups.append(word)
        else:
            groups[-1] += " " + word
    return groups


def captions(episode, times, directory, *, voiced=True):
    ass = """[Script Info]
ScriptType: v4.00+
PlayResX: 1080
PlayResY: 1920
WrapStyle: 2
ScaledBorderAndShadow: yes

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Caption,Arial,57,&H00FFFFFF,&H00FFFFFF,&H000F1812,&H000F1812,-1,0,0,0,100,100,0,0,3,15,0,7,90,230,0,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""
    if not voiced:
        ass = ass.replace("Caption,Arial,57", "Caption,Arial,48")
    start = 0
    cues = []
    baseline = 1452 if any("pitch" in beat for beat in episode["beats"]) else 1350
    for beat, duration in zip(episode["beats"], times, strict=True):
        if voiced:
            lines = [[group] for group in caption_groups(beat["speech"])]
        else:
            lines = []
            for sentence in re.split(r"(?<=[.!?])\s+", beat["speech"]):
                wrapped = textwrap.wrap(sentence, 30, break_long_words=False, break_on_hyphens=False)
                lines.extend(wrapped[offset:offset + 2] for offset in range(0, len(wrapped), 2))
        groups = [" ".join(group) for group in lines]
        weights = [len(group) for group in groups]
        position = start
        for group, display, weight in zip(groups, lines, weights, strict=True):
            end = position + duration * weight / sum(weights)
            escaped = "\\N".join(line.replace("\\", "＼").replace("{", "｛").replace("}", "｝")
                                 for line in display)
            cues.append({"text": group, "start": round(position, 3), "end": round(end, 3)})
            ass += ("Dialogue: 0," + ass_time(position) + "," + ass_time(end)
                    + f",Caption,,0,0,0,,{{\\pos(112,{baseline})}}" + escaped + "\n")
            position = end
        start += duration
    required(" ".join(cue["text"] for cue in cues) == " ".join(
        word for beat in episode["beats"] for word in beat["speech"].split()), "captions", "Caption text differs from narration")
    (directory / "captions.ass").write_text(ass, encoding="utf-8")
    json_file(directory / "captions.json", cues)


def render(times, directory):
    paths = []
    motion_path = directory / "motion.json"
    motion = json.loads(motion_path.read_text(encoding="utf-8")) if motion_path.is_file() else [None] * len(times)
    for index, length in enumerate(times):
        name, audio, out = f"visual-{index:02}", f"voice-{index:02}.wav", f"beat-{index:02}.mp4"
        args = ["-loop", "1", "-framerate", str(FPS), "-i", f"{name}.png", "-i", audio]
        if (directory / f"{name}.mp4").exists():
            args.extend(["-stream_loop", "-1", "-i", f"{name}.mp4", "-filter_complex_threads", "2",
                         "-filter_complex", "[2:v]scale=635:325:force_original_aspect_ratio=increase,crop=635:325[b];[0:v][b]overlay=125:850[v]",
                         "-map", "[v]", "-map", "1:a:0"])
        elif motion[index]:
            (x1, y1), (x2, y2) = motion[index]
            animate_x = f"{x1 - 21:.2f}+({x2 - x1:.2f})*clip((t-0.35)/1.05,0,1)"
            animate_y = f"{y1 - 21:.2f}+({y2 - y1:.2f})*clip((t-0.35)/1.05,0,1)"
            args.extend(["-i", "pitch-ball.png", "-filter_complex_threads", "2",
                         "-filter_complex",
                         f"[0:v][2:v]overlay=x='{animate_x}':y='{animate_y}':enable='between(t,0.35,1.4)'[v]",
                         "-map", "[v]", "-map", "1:a:0"])
        else:
            args.extend(["-map", "0:v:0", "-map", "1:a:0"])
        ffmpeg(args + ["-t", f"{length:.4f}", "-r", str(FPS), "-c:v", "libx264", "-threads", "3",
                       "-preset", "ultrafast", "-crf", "18", "-pix_fmt", "yuv420p", "-c:a", "aac", "-ar", "48000",
                       "-ac", "1", out], directory)
        paths.append(out)
    (directory / "concat.txt").write_text("".join(f"file '{path}'\n" for path in paths), encoding="utf-8")
    ffmpeg(["-f", "concat", "-safe", "1", "-i", "concat.txt", "-vf", "setsar=1,ass=captions.ass",
            "-af", "loudnorm=I=-14:TP=-1.5:LRA=11", "-c:v", "libx264", "-threads", "4", "-preset", "veryfast",
            "-crf", "20", "-pix_fmt", "yuv420p", "-r", str(FPS), "-c:a", "aac", "-ar", "48000", "-ac", "1",
            "-movflags", "+faststart", "short.mp4"], directory)


def thumbnail(directory):
    ffmpeg(["-ss", "0.5", "-i", "short.mp4", "-frames:v", "1", "-q:v", "3", "-threads", "1",
            "-update", "1", "thumbnail.jpg"], directory)


def verify_media(directory, *, voiced=True):
    import math
    raw = command("ffprobe", ["-v", "error", "-show_format", "-show_streams", "-of", "json", "short.mp4"],
                  directory).stdout
    data = json.loads(raw)
    duration = float(data["format"]["duration"])
    video = next((stream for stream in data["streams"] if stream["codec_type"] == "video"), None)
    audio = next((stream for stream in data["streams"] if stream["codec_type"] == "audio"), None)
    required(video and audio and video["codec_name"] == "h264" and audio["codec_name"] == "aac",
             "render", "Expected H.264 video and AAC narration")
    required((video["width"], video["height"], video["r_frame_rate"], video.get("sample_aspect_ratio")) ==
             (W, H, f"{FPS}/1", "1:1"), "render", "Output dimensions, frame rate or pixel aspect are wrong")
    required(math.isfinite(duration) and 5 <= duration <= 60, "duration", "Final video must run for at most 60 seconds")
    inspect = command("ffmpeg", ["-nostdin", "-hide_banner", "-i", "short.mp4", "-af",
                                 "silencedetect=noise=-42dB:d=0.12,volumedetect",
                                 "-vf", "blackdetect=d=0.15:pix_th=0.10", "-f", "null", "-"], directory)
    diagnostics = inspect.stderr.decode(errors="replace")
    silence = re.search(r"silence_start: ([\d.]+).*?silence_end: ([\d.]+)", diagnostics, re.S)
    onset = float(silence.group(2)) if silence and float(silence.group(1)) < .12 else 0
    mean = re.search(r"mean_volume: (-?[\d.]+)", diagnostics)
    required(mean, "audio", "Could not measure the audio track")
    if voiced:
        required(float(mean.group(1)) > -38 and onset < 2, "audio", "Narration is too quiet or starts too late")
    else:
        required(float(mean.group(1)) <= -65, "audio", "The caption-led export must remain silent")
    required("black_start:" not in diagnostics, "visual", "Render contains black frames")
    with Image.open(directory / "thumbnail.jpg") as image:
        required(image.size == (W, H), "thumbnail", "Thumbnail is missing or the aspect is wrong")
    metrics = {"duration_seconds": duration, "width": W, "height": H, "fps": FPS,
               "audio_mean_db": float(mean.group(1)), "audio_mode": "narration" if voiced else "silent",
               "opening_silence_seconds": onset if voiced else None,
               "video_sha": sha_file(directory / "short.mp4"), "thumb_sha": sha_file(directory / "thumbnail.jpg")}
    json_file(directory / "validation.json", metrics)
    return metrics
