<!-- checkpoint-read-first -->
# Checkpoint: read this first

Every AI tool reads this block before any work, and updates it before finishing. Do not assume the machine, paths or settings: check them.

This repository is public. Never put secrets, client details or private paths in this file.

- **Updated:** 1 January 2027 (Sydney), by Claude on Frank.
- **Machine and path:**
  - Runs in GitHub Actions (`.github/workflows/production.yml`), not on a PC.
  - Frank: no local clone found (Windows profile searched). WSL on Frank was not searched this session.
  - Main: not used, all work runs on Frank.
- **Key settings:**
  - `config.yaml`: `PAUSE: true`, `VOICE.enabled: false` (voice off), niche "Football rules and tactics", 4 videos a week, script provider Groq.
  - GitHub secrets needed (names only): `GROQ_API_KEY`, `GEMINI_API_KEY`, `PEXELS_API_KEY`, `PIXABAY_API_KEY`, `GOOGLE_CLIENT_ID`, `GOOGLE_CLIENT_SECRET`, `GOOGLE_REFRESH_TOKEN`, `GOOGLE_DRIVE_FOLDER_ID`, `GOOGLE_SHEET_ID`, `YOUTUBE_CHANNEL_ID`, `GMAIL_SENDER`, `GMAIL_APP_PASSWORD`, `REPORT_TO`.
  - Output goes to a private Sheet and Drive folder for review first.
- **Live:**
  - "Shorts production" workflow passed on its last four runs. Paused, so nothing is posted.
- **Broken or blocked:**
  - Four faults (approvals, weekly report, batch preparation, lost uploads) are fixed in pull request 1, which is open. 17 tests pass. Not tested against live YouTube, Google or Groq.
- **Next step:** The owner merges pull request 1, then decides when to set `PAUSE: false`.
- **Owner tool:** Not recorded. Confirm with the owner before starting work.

Anything marked "recorded" or "not checked" comes from earlier notes, not from a check on the date above.
