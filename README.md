# Cypher Voice

A self-hosted, voice-first remote control for coding agents.

Install it on your own computer, open the web page on your phone or desktop,
and by voice or text you can:

- start a new agent session in a folder you pick,
- list your sessions,
- send a message to a session and hear (or read) the reply,
- answer the agent's permission prompts,
- cancel a turn or stop a session.

It talks to agents through the [Agent Client Protocol (ACP)](https://agentclientprotocol.com),
so Claude Code, Codex, OpenCode, Gemini CLI and any other ACP agent are driven the
same way. It is not tied to one AI vendor, and it never handles your AI
credentials: each agent uses its own login or an API key you configure.

> Status: early (0.1). Works end to end; see "Limitations" before relying on it.

## Quick start

Requirements: Python 3.11+, plus Node.js if you use the npx-based agent adapters.

```sh
git clone <this repo> cypher-voice && cd cypher-voice
./start.sh            # macOS / Linux
.\start.ps1           # Windows PowerShell
```

The start script creates `.venv`, installs the package, writes
`~/.cypher-voice/config.toml` on first run and starts the server on
`http://127.0.0.1:9741`. The terminal prints a one-time pairing link:
open it in your browser and you are in.

Manual install: `pip install .` (add `.[local-stt]` for local speech-to-text),
then `cypher-voice init` and `cypher-voice`.

## Pairing

- Every API call needs a token. Nothing works until a browser is paired.
- On start the server prints a **one-time pairing link** (single use, valid
  10 minutes). With `--lan` it also prints a QR code for your phone.
- The pairing code travels in the URL fragment (`#pair=...`), which browsers do
  not send to servers or put in logs. The page exchanges it for a device token
  stored in an `HttpOnly`, `SameSite=Strict` cookie, then removes the code from
  the address bar. Tokens never appear in URLs.
- More devices: menu > **Pair another device** (shows a QR), or run
  `cypher-voice pair` on the computer while the server runs.
- `cypher-voice devices` / `cypher-voice revoke <id>` list and revoke devices
  (also in the menu). Device tokens are stored only as SHA-256 hashes.
- An admin token is generated on first run in `<data dir>/auth.json` and works
  as `Authorization: Bearer <token>` for scripts.

## Choosing an agent

Agents are declared in the config, each as a command that speaks ACP over stdio:

```toml
[agents.claude]
title = "Claude Code"
command = "npx"
args = ["-y", "@agentclientprotocol/claude-agent-acp"]
env = {}
```

| Agent | Config (shipped) | Sign-in |
|---|---|---|
| Claude Code | `npx -y @agentclientprotocol/claude-agent-acp` | your own Claude Code login, or `ANTHROPIC_API_KEY` in `env` |
| Codex | `npx -y @agentclientprotocol/codex-acp` | `codex login`, or `OPENAI_API_KEY` in `env` (+ `auth_method = "api-key"`) |
| OpenCode | `opencode acp` | whatever providers you configured in OpenCode |
| Gemini CLI | `gemini --acp` | sign in once by running `gemini`, or `GEMINI_API_KEY` in `env` |

Any other ACP agent works the same way: add an `[agents.<name>]` table. If your
config file has any `[agents.*]` table, it replaces the built-in list, so the
agents you list are the only ones that can be started.

Other per-agent options:

- `auth_method = "<id>"`: if the agent answers "authentication required", call
  ACP `authenticate` with this method id and retry.
- `mode = "<id>"`: switch the session to this ACP mode right after it starts.
  Useful when the agent's own settings auto-approve everything but you want
  permission prompts on your phone. A wrong id is reported in the session with
  the valid ids.

### About credentials

Cypher Voice starts the agent program you installed and talks to it over ACP.
It never reads, copies or forwards your provider credentials and never calls a
model provider on the agent's behalf. Agent CLIs use their own sign-in, or an
API key you put in that agent's `env`. Check each provider's terms for how its
subscription plans may be used with third-party tools; when in doubt, use an
API key.

## Voice

### Speech to text (`[stt]`)

| provider | what it does |
|---|---|
| `auto` (default) | `local` if faster-whisper is installed, else `browser` |
| `local` | [faster-whisper](https://github.com/SYSTRAN/faster-whisper) (MIT) on this computer. Uses the GPU if CUDA works, otherwise falls back to CPU; never crashes for lack of a GPU. Install with `pip install ".[local-stt]"` or `CYPHER_LOCAL_STT=1 ./start.sh`. Set `device = "cpu"` to never touch the GPU. |
| `openai` | any OpenAI-compatible `/audio/transcriptions` endpoint (`base_url`, `model`, key from `api_key_env`) |
| `browser` | the browser's own speech recognition (Chrome sends audio to Google; Safari to Apple; Firefox has none) |
| `none` | text only |

### Text to speech (`[tts]`)

| provider | what it does |
|---|---|
| `browser` (default) | the browser's `speechSynthesis`: zero install, zero keys |
| `openai` | any OpenAI-compatible `/audio/speech` endpoint (OpenAI, or a local server that implements it) |
| `command` | any local program that reads text on stdin and writes an audio file, e.g. [Piper](https://github.com/OHF-Voice/piper1-gpl). Piper is an optional, separately installed tool under GPL-3.0; it is not bundled or linked. |
| `none` | silent |

Replies are cleaned for listening (code blocks become "code omitted") and
trimmed to `max_chars`.

### Router (`[router]`)

Turns a sentence into an action.

- `rules` (default, no key): understands phrases like
  "new session with codex in my-app: fix the failing test",
  "list sessions", "tell session 2 to run the tests", "session 1, what changed?",
  "cancel", "stop session 2". Anything else is sent to the session you have
  open.
- `openai`: any OpenAI-compatible chat endpoint (OpenAI, OpenRouter, Ollama,
  LM Studio...) picks the action; on any error it falls back to the rules.

Typing in an open session's message box always sends the text to that session
verbatim. Voice input and the home-screen box go through the router.

## Using it from a phone

By default the server listens on `127.0.0.1` only. To reach it from a phone you
must opt in, and browsers only allow the microphone on `https://` or localhost:

1. **Private VPN (recommended):** e.g. Tailscale or WireGuard. Bind with
   `--lan`, or keep loopback and use the VPN's HTTPS proxy feature
   (`tailscale serve`) to publish `127.0.0.1:9741` to your own devices only.
2. **LAN with TLS:** set `tls_cert` / `tls_key` in `[server]` and start with
   `--lan`. Self-signed certificates must be trusted on the phone.
3. **Reverse proxy** (Caddy, nginx) with HTTPS in front of the loopback port.

`--lan` prints a warning and a QR code. The server never trusts an IP range;
every device still has to pair.

Install as an app: open the page and use "Add to Home Screen" (iOS) or
"Install app" (Android/desktop Chrome).

## Security notes

- Loopback by default; non-loopback binding refuses to start without `--lan`.
- All API and WebSocket calls require a paired-device token (cookie) or the
  admin token (header). Cross-origin requests and WebSocket upgrades are
  refused. Strict Content-Security-Policy; no inline scripts.
- Sessions can only be created inside `[workspace] roots` (default: your home
  folder). Narrow this to your projects folder.
- Agent permission prompts are forwarded to you, showing the command or path
  in full. "Skip permission prompts" is an explicit per-session opt-in with a
  warning, and can be removed entirely with `[permissions] allow_skip = false`.
- The server only controls agent processes it started itself; it never
  attaches to other sessions on the machine. Stopping a session ends its whole
  process tree.
- A paired device can make agents act with your user's rights. Pair only
  devices you own and revoke lost ones.

## Development

```sh
python -m venv .venv && .venv/bin/pip install -e ".[dev]"
.venv/bin/pytest
```

The tests use a stub ACP agent (`tests/fake_agent.py`) and never start a real
agent. `scripts/smoke.py` exercises a real agent against a running server:

```sh
python scripts/smoke.py --agent opencode --folder /abs/path/to/a/scratch/folder
```

It creates one session, sends one prompt, rejects any permission prompt and
stops the session.

Layout: `cypher_voice/acp.py` (ACP client), `sessions.py` (session manager),
`server.py` (HTTP + WebSocket), `router.py`, `speech.py`, `auth.py`,
`web/` (PWA, no build step).

## Limitations (0.1)

- Sessions live in memory: restarting the server ends them (no `session/load`
  resume yet).
- No ACP `fs/*` or `terminal/*` client capabilities: agents use their own
  file and shell tools.
- The rules router understands English only; use a router model for other
  languages.
- One agent process per session.

## License

MIT. See [LICENSE](LICENSE).
