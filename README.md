# AnotherMe Diary

An independent, single-user diary. It owns its data in `/data/diary.db` (SQLite, WAL)
with audio under `/data/audio`, and speaks to Core only through the AnotherMe App SDK
contract. It never imports Core or sees provider credentials.

## Privacy model

A private entry is quarantined from future external processing: it makes zero
transcription, LLM, MCP, notification or ordinary-search calls. Private entries have
their own FTS index and are reachable only through the explicit private area
(`GET /api/v1/entries?private=true` and `GET /api/v1/private/search`). Marking an entry
private after it was processed cannot retract that disclosure; the timestamp is kept and
the API/UI reports it instead of pretending it was retroactively deleted. Un-marking an
entry never starts external processing by itself - a transcription must be queued
explicitly.

## Transcription

`TranscriptionProvider` is the only external boundary for audio. The default adapter sends the
stored recording to Core's internal transcription gateway, where the model and provider key live;
when Core has no transcription model configured the call is refused and the transcript is entered
manually. The deterministic fake
provider is used only when both `DIARY_FAKE_TRANSCRIPT` and the explicit
`DIARY_ALLOW_FAKE_TRANSCRIPT=1` opt-in are set (development/test and E2E only).

Jobs are DB rows with a unique `job_key = sha256(entry_id + revision + model)`, leased
with an expiry so a restart recovers work instead of duplicating revisions, and applied
exactly once. The worker runs in-process and stops gracefully with the app.

## API

- `POST /api/v1/entries` (multipart: `title`, `recorded_at`, `timezone`, `private`,
  `transcript`, `audio`, `audio_retained`), `GET /api/v1/entries?q=&private=&state=`,
  `GET|PATCH|DELETE /api/v1/entries/{id}`
- `POST /api/v1/entries/{id}/transcript`, `GET /api/v1/entries/{id}/revisions`
- `POST /api/v1/entries/{id}/retranscribe|retry|privacy`, `GET /api/v1/entries/{id}/audio`
  (Range supported)
- `GET /api/v1/private/search`, `GET /api/v1/extractions`,
  `POST /api/v1/extractions/{id}/accept|edit|reject|private`
- `POST /api/v1/entries/{id}/extract`,
  `POST /api/v1/entries/{id}/handoff`, `GET /api/v1/runs/{run_id}`
- `GET /api/v1/export.json`, `GET /api/v1/export.txt` (plain text excludes private)
- `GET /health/live`, `GET /health/ready`, `GET /internal/config`,
  `GET /internal/migrations` (internal endpoints require the proxy bearer token)

## MCP tools

Read-only: `diary_search`, `diary_get_entry` - ordinary entries only; there is no
`include_private` switch and a private id is reported as not found. Writes
(approval-required): `diary_create_manual_entry`, `diary_update_transcript`,
`diary_set_private` (MCP can only make an entry private; leaving the private area is an
explicit UI action) and `diary_propose_extraction`. No tool returns audio paths or bytes.

## Extraction and Core handoff

Extraction calls Core's internal model gateway with a fixed, versioned prompt
(`EXTRACTION_PROMPT_VERSION`) and a JSON schema; the model's answer is never trusted - each
item must quote a passage verbatim from the transcript, and the stored offsets are computed
locally. Unverifiable items are dropped, failures leave the transcript intact and mark
extraction retryable, and nothing is accepted automatically. A private entry is refused
before any call.

Accepted, non-private items can be handed to a restricted Core chat run only on explicit
user action (`POST /api/v1/entries/{id}/handoff` with selected item ids): the source is the
entry id plus the accepted passages, and the tool set is the app's configured allowlist
(`DIARY_HANDOFF_ALLOWED_TOOLS`, JSON list of `{app_id, tool_name}`). The response
is Core's run id/status; the app never claims a Calendar or Contacts change until the run's
tool result says so. The extraction model is `DIARY_EXTRACTION_MODEL`; without it
extraction is explicitly unavailable.

Uploads are capped at 25 MiB by the app, sniffed by real audio headers (an extension is
not evidence), and stored under a SHA-256-derived name - the uploaded filename never
chooses a path. Core's authenticated proxy bounds request bodies at 128 MiB, above this
app's limit, so the 25 MiB app bound is what applies to browser uploads; the proxy bound
is defense in depth. Audio is kept by default; deleting it
is an explicit PATCH.


The web shell is served same-origin behind Core's authenticated proxy. Core requires CSRF protection on mutating requests, so the shell reads the session's CSRF token from Core's `GET /api/v1/auth/session` (same origin, derived from the `/apps/<id>/` prefix) and sends it as `X-CSRF-Token`.

## Web UI

The main screen is voice-first capture (2026-12-17 redesign):

- Date stepper: `‹ Today ›` steps one local day back for a backlog entry and forward again;
  the centre chip also opens a date picker. Choosing a past date backdates the next entry,
  then resets to Today.
- Big mic button: its mic glyph morphs into a stop square with a soft recording ring while
  recording. Hold to record / release to stop, or tap to start and tap again to stop
  (keyboard Enter/Space toggles). Recorded audio uploads through the existing multipart entry
  endpoint; transcription still requires the explicit "Queue transcription" action in the entry
  sheet.
- Bottom composer: `+` picks files/pictures, the text field accepts a written note, Send creates
  the entry. Only one audio file is currently accepted by the backend; other attachments show a
  clear not-supported message.
- Habit line: client-side daily streak and Today done/not-yet status from ordinary entries.
- History (top-left) lists entries and opens the entry sheet with Summary / Raw transcript / Voice
  (disabled when absent), plus editing, revisions, transcription retry/queue, privacy,
  extraction/handoff and delete. "Settings and more" (top-right) holds Entries/Private area,
  search, the new-entry-private toggle and exports.

Coverage and gaps from the redesign: existing features moved off the main screen (history,
search, private area, export, entry editing/revisions, transcription actions,
extraction/handoff, delete) remain behind History, Settings and more, and the entry sheet.
Represented in the main UI but not implemented yet: pictures and arbitrary files (audio only is
accepted), Summary (disabled), persisted streaks/reminders (the streak is client-side), multiple
attachments per entry and automatic transcription after recording.

## Backups

Back up the `/data` volume (database plus audio) while the app is stopped, or use the
JSON export (every entry, including private ones, keeps its flag). Plain-text export
deliberately omits private entries.

## Development

```sh
python -m venv .venv
.venv/bin/pip install --require-hashes -r requirements.txt -r requirements-test.txt
.venv/bin/pip install --no-deps ./sdk
.venv/bin/python -m pytest -q
```

Build the image from this repository root:

```sh
docker build -t anotherme-app-diary .
```

## Releases

1. Bump `version` in `plugin.json` and tag `vX.Y.Z` (the tag must match).
2. The `release` workflow builds `linux/amd64` and `linux/arm64` and pushes
   `ghcr.io/matousvavra/anotherme-app-diary` to GHCR using the repository's
   `GITHUB_TOKEN`.
3. Read the digest from the run summary and generate the catalog entry:

   ```sh
   python3 scripts/index-entry.py sha256:<64 hex>
   ```

4. Add or update that entry in Core's bundled `core/app/apps/catalog.json`.
