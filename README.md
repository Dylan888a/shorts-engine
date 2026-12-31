# shorts-engine

A Python pipeline for original faceless Shorts. The offline fixture runs without keys, posts or email. The configured niche is **Football rules and tactics**, with **PAUSE = true** and caption-led output. An editable private batch approval controls what the dedicated channel will publish.

```mermaid
flowchart LR
    A[Approved source cards] --> B[Groq or Gemini script]
    B --> C[Timed captions and original diagrams]
    C --> D[FFmpeg captions and render]
    D --> E{Quality gates}
    E -->|Pass| F[Private Sheet and Drive review]
    E -->|Hold| G[Gate log and digest]
    F -->|Owner approves revision| H[YouTube scheduled private upload]
    H --> I[Native Analytics and Monday digest]
```

## Verify locally

Install [FFmpeg and ffprobe](https://ffmpeg.org/download.html) with libass, [uv](https://docs.astral.sh/uv/getting-started/installation/) and Arial or DejaVu Sans. On Windows, `uv` can find its own Python even if the Windows Store alias is first in PATH.

```sh
uv sync --locked --python 3.13
uv run --locked python -m unittest discover -s tests -v
uv run --locked shorts-engine install-voice
uv run --locked shorts-engine run-all --dry-run
```

`install-voice` downloads checksummed public model files once. Skip it while `VOICE.enabled` is false. The offline fixture writes `output/fixture/short.mp4`, `thumbnail.jpg`, `captions.ass`, `metadata.json`, `gates.json` and `dry-run.json`. The shorter QA command `uv run --locked shorts-engine upload --dry-run` checks the upload stage's offline boundary. Use `--config` and `--out` before the subcommand to override the paths.

Render a hand-authored review batch from a local JSON file:

```sh
uv run --locked shorts-engine --out output/football-batch preview --input /path/to/private-batch.json
```

The top-level JSON object contains an `episodes` array. Each entry contains its `id`, an `episode` and `metadata`. Pitch scenes use percentage coordinates from the top-left, with labelled players, the ball position and optional motion arrows, offside lines and marked areas. The output keeps source links and the gate report beside each local MP4. `preview` never starts a publishing or email client.

Stages are `ideas`, `script`, `voice`, `visuals`, `captions`, `render`, `metadata`, `thumbnail`, `check`, `prepare`, `upload`, `analytics`, `feedback`, `report`, `pause` and `run-all`. Use `--dry-run` to run an individual stage against local fixture files. Run predecessor stages first. `prepare --live` and `run-all --live` prepare a new private weekly batch for review.

## Connect the dedicated channel

1. Create the new Google account and channel, separate from Lifestyle. Enable two-step verification. Use a Google Cloud project with Personal mode and enable YouTube Data API v3, YouTube Analytics API, Drive API and Sheets API. Create a desktop OAuth client. Use the new channel's count-independent `UC…` ID in the next step.
2. With GitHub CLI signed in to the repo owner, run the command below using the downloaded desktop client file kept outside the repository. The binding confirms the channel before creating a queue or preview folder. It sets six repository Secrets via standard input. Use `--gmail-api` if you will use OAuth mail and enable Gmail API first.
3. Add `GROQ_API_KEY` to GitHub Actions Secrets, or add `GEMINI_API_KEY` and set the matching provider and model in config. Add `PEXELS_API_KEY` and `PIXABAY_API_KEY` when enabling stock. Add `GMAIL_SENDER` and `REPORT_TO` as Secrets. Add `GMAIL_APP_PASSWORD` for Gmail SMTP, or use the Gmail OAuth option from step 2.

```sh
uv run --locked shorts-engine bootstrap --client /path/to/client_secret.json --channel UCxxxxxxxxxxxxxxxxxxxxxx --repo OWNER/shorts-engine
```

GitHub Actions waits for `GOOGLE_REFRESH_TOKEN` before starting production. Do not rerun bootstrap casually, because it creates another private Sheet and Drive folder. Use the current queue and folder IDs if replacing an OAuth token or moving the app. Keep the folder and Sheet private. Scope the app to files it created. Protect the default branch and keep fork activities on the offline workflow.

## Configure and review

- Set the niche and 3–10 distinct weekly slots in `config.yaml`, with no more than two per day. Configure `SOURCE_DOMAINS` and `SOURCES` with a unique `id`, an official HTTPS `url` and an `evidence` excerpt or a description of your own reproducible test. These cards are the model's evidence. Keep customer and private information out of the public config and model prompts.
- Preparation defaults to **Sunday 20:17 Sydney**. The default mix is two referee calls and two tactics. Each approved episode needs a specific takeaway, varied hook and original demonstration. Checks hold duplicate wording, ideas, source footage, invalid calculations, bad renders and missing provenance. Compare the last 50 published clips and queued reservations. Human review covers the exact rule and its diagram, rights and visual accuracy.
- In the private Sheet, preview each clip. Paste the **revision** into **approval** to accept that version or use `REJECT`. Changes to title, description, hashtags or a disclosure invalidate the old revision. After a metadata edit the dispatcher refreshes the revision, then you can approve it. Use filter views rather than moving rows while Actions runs. Visuals are labelled original diagrams. Optional stock is an inset with a source record. The standard renderer does not capture authenticated app screens.
- Dispatch checks at **:23 and :53** in Sydney and schedules an eligible approved clip before its configured time. Past slots expire. The workflow uses a single concurrency group and persists a reservation before sending video. It never blindly reinserts an ambiguous upload. Check the private queue and Studio if a reservation needs attention.
- **Monday 08:17 Sydney** sends the designated recipient the native views, subscribers, top and bottom clips, engine quota estimates, gate failures and format changes. Keep the Analytics cache private. Native metric reporting starts before any derived-metric approval. The scored loop requires `DERIVED_METRICS_APPROVED: true` after written approval covers the use case. At that point it weighs views, average view duration and subscribers gained and records decisions in Changelog.

## Pause and operational checks

Set `PAUSE: true` on the default branch. Dispatch checks the latest config before upload or thumbnail writes. The pause operation reconciles already scheduled engine clips and confirms they stay private. If a clip is already with YouTube and release is imminent, cancel it in Studio as well. GitHub cron is best effort. If a public repository is inactive for 60 days, GitHub can disable scheduled workflows.

Before activating, check the private queue, the dedicated channel binding, an owner-authorised controlled private scheduling and cancellation test, and the digest destination. Keep the raw video private until the agreed production slot. The API's November 2026 changes removed the old unverified-project private-only rule and added Shorts thumbnails after processing. Custom composite scores require the separate [derived metrics approval](https://developers.google.com/youtube/terms/derived-metrics-policy).

The shipped offline fixture uses fictional job data. If narration is enabled, it uses the pinned LibriTTS Piper voice. Model data credit [LibriTTS, CC BY 4.0](https://huggingface.co/rhasspy/piper-voices/blob/b35e8d70c72a6e090b48d2886a80bce91d8a9593/en/en_US/libritts/high/MODEL_CARD). The repo contains the scripts to build media and fetch the voice model, with generated previews and credentials excluded by default.

[YouTube uploads](https://developers.google.com/youtube/data/reference/rest/v3/videos/insert) · [Quota](https://developers.google.com/youtube/data/determine_quota_cost) · [API change log](https://developers.google.com/youtube/data/revision_history) · [AI disclosure](https://support.google.com/youtube/answer/14328491?hl=en-AU)
