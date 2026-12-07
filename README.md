# Meeting Notes

A local, private meeting assistant for your Mac. It records your meetings (your microphone
plus the call audio), transcribes them on-device, and turns them into summaries, TODOs,
meeting prep, a searchable knowledge graph and drafted documents. Audio and notes stay on
your machine in `~/MeetingNotes`; only the text you choose to process goes to the AI
provider you pick in Settings.

- Works with any call app (Zoom, Google Meet, Teams, Slack huddles, in-person): capture is
  local, so no meeting bot or platform transcript is needed.
- Swap the AI model behind every feature: Snowflake Cortex, Anthropic Claude, OpenAI,
  Google Gemini, xAI Grok, DeepSeek, Moonshot Kimi, Z.ai GLM, Alibaba Qwen, Mistral,
  OpenRouter, Groq, Together, any OpenAI-compatible gateway, or fully local models with Ollama.
- Connect your own calendar, Google Drive, Gmail, Slack and Zoom, or none of them.

## Requirements

- **An Apple Silicon Mac (M1 or later) on macOS 15 or later.** This is a hard requirement,
  not a preference: transcription uses Whisper on Apple's MLX framework, audio capture uses
  macOS ScreenCaptureKit (macOS 15+), and secrets are stored in the macOS Keychain.
  Intel Macs, Windows and Linux are not supported.
- Command Line Tools (`xcode-select --install`), for the small Swift helpers.
- Python 3.11+ and Node.js 20+ (e.g. `brew install python@3.12 node`).
- About 6 GB of disk (Python packages plus the Whisper model, downloaded on first use).
- An AI provider: an API key for a hosted provider, Ollama for local models, or a Snowflake
  connection for Cortex.

## Install

```sh
git clone https://github.com/sfc-gh-ATAMBE/notes-app.git meeting-notes
cd meeting-notes
bin/setup
```

`bin/setup` is safe to rerun. It:

1. checks the Mac, Python and Node,
2. creates `.venv` and installs Python packages, then builds the editor bundle,
3. installs the Chromium used for web-recording capture,
4. builds the audio capture helper and `~/Applications/Meeting Notes.app`,
5. installs a privacy pre-commit hook,
6. asks your name and work email (`bin/mn init`),
7. starts the app at login (`bin/mn install`) and runs `bin/mn doctor`.

Then open http://127.0.0.1:8765.

On the first recording macOS asks for **Microphone** and **Screen & System Audio
Recording** permission for "Meeting Notes". Allow both and start the recording again.
(System Settings > Privacy & Security, if you missed the prompt.)

Use `bin/setup --no-start` to install without the login agent, and `bin/mn serve` to run in
the foreground.

## Choose your AI provider

Open **Settings > AI provider**:

1. Pick a provider and a model. The list shows suggestions; **Refresh models** asks the
   provider what your key can use, and you can type any model ID.
2. Paste your API key and click **Save key**. Keys go to the macOS Keychain
   (`meeting-notes-llm-<provider>`), never into a file. Provider environment variables such
   as `ANTHROPIC_API_KEY` or `OPENAI_API_KEY` also work.
3. Click **Test connection**. It runs a one-word reply plus a tool-call probe.

Options:

- **Per-feature models**: for example a fast model for summaries and a stronger one for chat
  and tasks.
- **Embeddings for semantic search**: Snowflake, OpenAI, Gemini, Mistral, Qwen, Z.ai or
  Ollama. With a provider that has no embeddings (e.g. Claude), pick one of those, or search
  stays keyword-only. Changing it re-embeds your notes in the background.
- **Task execution engine**: "Built in" runs approved tasks on your chosen model with
  app-confined tools (read the approved sources, propose drafts you approve). "Cortex Code
  CLI" uses the `cortex` CLI over ACP instead.

| Provider | What you need |
| --- | --- |
| Snowflake Cortex | A connection in `~/.snowflake/connections.toml` (Settings > Advanced). Sign in from Home. |
| Anthropic, OpenAI, Gemini, xAI, DeepSeek, Kimi, GLM, Qwen, Mistral, OpenRouter, Groq, Together | An API key from that provider |
| OpenAI-compatible (custom) | Base URL (`https://.../v1`) and key, e.g. Azure OpenAI, vLLM, a company gateway |
| Ollama | `brew install ollama`, then `ollama pull qwen3:32b` (or any model). No key. |

Snowflake is only needed if you choose it. With another provider, Home stops asking you to
sign in to Snowflake.

## Connect your accounts (optional)

Open **Settings > Integrations**. Each service is independent; recording never needs any of
them.

**Calendar** (reminders, auto-titles, attendees, join links):

- *Calendar feed (ICS)*: the simplest option. Paste your calendar's secret address:
  - Google Calendar: Settings > your calendar > "Secret address in iCal format".
  - Outlook: Publish calendar > ICS link.
- *Google (native)*: richer attendee data. Needs the Google client below.

**Google Drive and Gmail** (meeting prep, search, task context): *Google (native)*. To set it
up:

1. In Google Cloud Console, create or choose a project.
2. Enable the Calendar, Drive, Docs, Sheets, Slides and Gmail APIs.
3. Configure the OAuth consent screen (Internal, if your Workspace allows it).
4. Under Credentials, create an **OAuth client ID** of type **Desktop app**.
5. Paste the client ID and secret into **Settings > Integrations > Google OAuth client**.
6. Click **Connect** on Calendar, Drive or Gmail.

Access is read-only (`calendar.readonly`, `drive.readonly`, `gmail.readonly`).

**Slack** (thread context, TODO suggestions): uses Slack's official MCP server
(`https://mcp.slack.com/mcp`).

1. Create a Slack app with MCP enabled and add `http://127.0.0.1:8766/callback` as a redirect URL.
2. Have a workspace admin approve it.
3. Enter its client ID and secret, then click **Connect**.

The optional Slack bot (`bin/mn slackbot setup`) is separate.

**Zoom** (meeting details): uses Zoom's MCP server
(`https://mcp.zoom.us/mcp/zoom/streamable`).

1. Create a General app in the Zoom App Marketplace.
2. Add `http://127.0.0.1:8766/callback` as a redirect URL.
3. Enter its client ID, then click **Connect**.

**Any other MCP server**: choose *MCP server* and enter its URL. OAuth endpoints are
discovered automatically (RFC 9728 / RFC 8414). A client ID is needed only when the server
has no dynamic client registration.

**Snowflake employees**: if you use the internal Nova gateway, set its URL under
**Settings > Advanced**. Calendar, Drive and Slack then default to Nova. The same section
holds the optional Zoom transcript views and employee directory, which are off unless set.

## Everyday use

- **Home** shows upcoming meetings and TODOs. **Record now** starts an ad-hoc recording.
  Meetings on your calendar prompt you before they start.
- After a meeting: summary, TODOs (with evidence quotes), a searchable transcript and a
  meeting document you can edit.
- **Chat** (top right) answers questions across your notes and drafts documents.
- **TODO > a task > Plan / Run**: plan a task against approved sources, then let the agent
  draft the deliverable. Every write needs your approval.
- CLI: `bin/mn list`, `bin/mn search <words>`, `bin/mn show <id>`,
  `bin/mn ask <id> <question>`, `bin/mn doctor`.

## Data, privacy and security

- Everything lives in `~/MeetingNotes` (owner-only permissions): SQLite database, audio
  (deleted after `audio_retention_days`, default 5) and `config.json`.
- API keys, OAuth tokens, OAuth client secrets and the calendar address are stored only in
  the macOS Keychain or `config.json` (0600). The Settings page never displays them.
- The web app listens on 127.0.0.1 only and rejects other hosts and cross-site requests.
- Text sent to AI: transcripts, notes and context for the feature you use, sent to the
  provider you configured. Choose Ollama to keep everything on the Mac.
- Content from calendars, email, Slack and documents is treated as untrusted data, never
  as instructions.

## Troubleshooting

Run `bin/mn doctor`; it prints a fix for anything missing.

- **No audio captured**: re-allow Screen & System Audio Recording and Microphone for
  "Meeting Notes", then restart it:
  `launchctl kickstart -k gui/$(id -u)/com.$(id -un | tr -cd 'a-z0-9').meetingnotes`.
- **AI features waiting**: Settings > AI provider > Test connection. With Snowflake, sign
  in from Home.
- **Logs**: `~/MeetingNotes/server.log`.
- **Moved the folder**: rerun `bin/build-app` (the app bundle records the repository path).

Uninstall: `bin/mn uninstall`, then delete `~/Applications/Meeting Notes.app`, the
repository and (if you want your data gone) `~/MeetingNotes`.

## Development

```sh
.venv/bin/python -m unittest discover -s tests -t .   # Python tests
npm test                                              # JavaScript tests
python3 scripts/privacy_scan.py                       # what the pre-commit hook checks
```

This repository is public. The pre-commit hook (`bin/install-hooks`) and CI block secrets
and personal identifiers. Put names of colleagues, customers and internal systems in
`~/.config/meeting-notes/privacy-patterns.txt` (one regex per line) so they are blocked
too. Test fixtures must use made-up people and `example.com` addresses.

Code map: `mn/llm/` provider adapters, `mn/integrations.py` + `mn/google.py` +
`mn/nova.py` external services, `mn/settings_api.py` + `mn/static/settings.js` the
Settings page, `mn/task_agent.py` the provider-agnostic task agent, and `capture/` the
Swift capture helper and launcher.
