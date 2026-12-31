import argparse
import logging
import os
from pathlib import Path
import re
import subprocess

from google_auth_oauthlib.flow import InstalledAppFlow

from . import media
from .core import EngineError, GateError, load_config, utcnow, timestamp
from .live import Live, analytics, feedback, report
from .production import Builder, STAGES, prepare, read_json
from .services import Google, Http, SCOPES, Sheet


LOG = logging.getLogger("shorts-engine")


def parser():
    root = argparse.ArgumentParser(prog="shorts-engine", description="Review-first Shorts pipeline")
    root.add_argument("--config", default="config.yaml", type=Path)
    root.add_argument("--out", default="output", type=Path)
    subs = root.add_subparsers(dest="stage", required=True)
    for stage in (*STAGES, "run-all", "prepare", "upload", "analytics", "feedback", "report", "pause"):
        step = subs.add_parser(stage)
        mode = step.add_mutually_exclusive_group()
        mode.add_argument("--dry-run", action="store_true", help="Use only local fixture data and never call external APIs")
        mode.add_argument("--live", action="store_true", help="Explicitly allow the configured production operation")
        if stage in ("run-all", "prepare"):
            step.add_argument("--week", help="Batch Monday as YYYY-MM-DD")
    subs.add_parser("install-voice", help="Download the checksummed public Piper model")
    preview = subs.add_parser("preview", help="Render a local, hand-authored batch without external APIs")
    preview.add_argument("--input", type=Path, required=True)
    setup = subs.add_parser("bootstrap", help="Create a private queue and preview folder once")
    setup.add_argument("--client", type=Path, required=True, help="Local OAuth desktop client JSON")
    setup.add_argument("--channel", required=True, help="The new dedicated YouTube channel ID")
    setup.add_argument("--repo", required=True, help="GitHub owner/shorts-engine")
    setup.add_argument("--gmail-api", action="store_true", help="Also consent to the Gmail send scope")
    return root


def dry_run(args, config):
    directory = args.out / "fixture"
    directory.mkdir(parents=True, exist_ok=True)
    video_stages = set(STAGES) | {"run-all", "prepare"}
    if args.stage not in video_stages:
        media.json_file(directory / f"{args.stage}-dry-run.json",
                        {"skipped": True, "network_calls": 0, "uploads": 0, "email": 0})
        LOG.info("%s dry run completed locally. No external operations.", args.stage)
        return
    builder = Builder(config, directory, fixture=True)
    try:
        if args.stage in ("run-all", "prepare"):
            output = builder.run()
            LOG.info("Rendered %sx%s at %s fps, %.2fs, %s", output["width"], output["height"],
                     output["fps"], output["duration_seconds"], directory / "short.mp4")
        else:
            builder.steps(args.stage)
    except GateError as error:
        media.json_file(directory / "gates.json", {"passed": False, "gate": error.gate, "reason": str(error)})
        raise
    media.json_file(directory / "dry-run.json", {"mode": "offline-fixture", "stage": args.stage,
                                                "time": timestamp(utcnow()), "network_calls": 0,
                                                "uploads": 0, "email": 0})


def render_previews(args, config):
    drafts = read_json(args.input)["episodes"]
    recent, results = [], []
    ids = set()
    for draft in drafts:
        identity = draft["id"]
        if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,63}", identity) or identity in ids:
            raise EngineError("Preview IDs must be unique lowercase slugs")
        ids.add(identity)
        builder = Builder(config, args.out / identity, recent=recent)
        try:
            metrics, signature = builder.render_preview(draft["episode"], draft["metadata"])
        except GateError as failure:
            media.json_file(builder.directory / "gates.json", {"passed": False, "gate": failure.gate,
                                                                "reason": str(failure)})
            LOG.error("%s held by %s: %s", identity, failure.gate, failure)
            results.append({"id": identity, "passed": False, "gate": failure.gate, "reason": str(failure)})
            continue
        recent.append(signature)
        results.append({"id": identity, "passed": True, **metrics})
        LOG.info("%s rendered, %.2fs", identity, metrics["duration_seconds"])
    media.json_file(args.out / "preview-report.json",
                    {"mode": "offline-preview", "episodes": results, "network_calls": 0, "uploads": 0})
    if not results or not all(result["passed"] for result in results):
        raise EngineError("One or more previews need review")


def set_repo_secret(repo, name, value):
    command = ["gh", "secret", "set", name, "--repo", repo]
    result = subprocess.run(command, input=value, text=True, capture_output=True, check=False, timeout=45)
    if result.returncode:
        raise EngineError(f"GitHub did not accept secret {name}")


def bootstrap(args):
    if not args.channel.startswith("UC") or len(args.channel) != 24:
        raise EngineError("Supply the dedicated YouTube channel ID beginning UC")
    scopes = (*SCOPES, "https://www.googleapis.com/auth/gmail.send") if args.gmail_api else SCOPES
    flow = InstalledAppFlow.from_client_secrets_file(str(args.client), scopes)
    credentials = flow.run_local_server(port=0, access_type="offline", prompt="consent", authorization_prompt_message="")
    if not credentials.refresh_token:
        raise EngineError("Google did not return an offline refresh token")
    google = Google(Http(), credentials)
    result = google.call("YouTube Data API", "GET", "https://www.googleapis.com/youtube/v3/channels",
                         params={"part": "id", "mine": "true"}).json()
    if [item["id"] for item in result.get("items", [])] != [args.channel]:
        raise EngineError("Google OAuth is not for the new dedicated channel")
    sheet_file = google.create_file("shorts-engine private queue", "application/vnd.google-apps.spreadsheet")
    folder = google.create_file("shorts-engine private previews", "application/vnd.google-apps.folder")
    Sheet(google, sheet_file).setup()
    settings = {"GOOGLE_CLIENT_ID": credentials.client_id, "GOOGLE_CLIENT_SECRET": credentials.client_secret,
                "GOOGLE_REFRESH_TOKEN": credentials.refresh_token, "GOOGLE_SHEET_ID": sheet_file,
                "GOOGLE_DRIVE_FOLDER_ID": folder, "YOUTUBE_CHANNEL_ID": args.channel}
    for name, value in settings.items():
        set_repo_secret(args.repo, name, value)
    print(f"Private review queue https://docs.google.com/spreadsheets/d/{sheet_file}/edit")


def live_run(args, config):
    if args.stage == "upload" and config["PAUSE"]:
        LOG.info("Upload is paused.")
        if os.environ.get("GOOGLE_REFRESH_TOKEN"):
            Live(config, lambda: load_config(args.config)).reconcile_pause()
        return
    if args.stage in ("run-all", "prepare", "upload") and config["NICHE"].strip().upper() == "TBC":
        LOG.info("Production is idle. NICHE is TBC.")
        return
    args.out.mkdir(parents=True, exist_ok=True)
    if args.stage in STAGES:
        from .services import Http
        builder = Builder(config, args.out / "live-preview", http=Http())
        builder.steps(args.stage)
        return
    if args.stage == "feedback" and not config.get("DERIVED_METRICS_APPROVED"):
        LOG.info("Composite feedback is disabled pending approved derived-metrics use.")
        return
    if args.stage == "pause" and not os.environ.get("GOOGLE_REFRESH_TOKEN"):
        LOG.info("No configured YouTube channel to reconcile.")
        return
    live = Live(config, lambda: load_config(args.config))
    if args.stage in ("run-all", "prepare"):
        prepare(config, live, args.out, args.week)
    elif args.stage == "upload":
        live.dispatch(args.out)
    elif args.stage == "analytics":
        media.json_file(args.out / "analytics.json", analytics(live))
    elif args.stage == "feedback":
        for decision in feedback(live):
            LOG.info("%s", decision)
    elif args.stage == "report":
        stats = analytics(live)
        decisions = feedback(live)
        report(live, stats, decisions, args.out)
        live.clean_previews()
    elif args.stage == "pause":
        live.reconcile_pause()


def main(argv=None):
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    args = parser().parse_args(argv)
    try:
        if args.stage == "bootstrap":
            bootstrap(args)
            return 0
        config = load_config(args.config)
        if args.stage == "install-voice":
            media.install_voice(Path(config["VOICE"]["model_dir"]))
        elif args.stage == "preview":
            render_previews(args, config)
        elif args.dry_run or (not args.live and args.stage in STAGES):
            dry_run(args, config)
        elif args.live:
            live_run(args, config)
        else:
            raise EngineError("Pass --dry-run for the offline fixture or --live for the explicit production operation")
        return 0
    except GateError as failure:
        LOG.error("Gate %s: %s", failure.gate, failure)
    except EngineError as failure:
        LOG.error("%s", failure)
    except (ValueError, KeyError, OSError, TypeError) as failure:
        if not os.environ.get("GITHUB_ACTIONS"):
            LOG.error("Pipeline input or tooling error (%s). Check configuration and stage prerequisites.",
                      type(failure).__name__)
        else:
            LOG.error("Pipeline configuration or provider data could not be processed (%s).", type(failure).__name__)
    return 1
