#!/usr/bin/env sh
# One-command start (macOS / Linux): creates .venv, installs, writes a config on
# first run, then starts the server. Extra arguments go to `cypher-voice`.
#   ./start.sh                  # loopback only
#   CYPHER_LOCAL_STT=1 ./start.sh   # also install local speech-to-text (faster-whisper)
set -e
cd "$(dirname "$0")"
PY="${PYTHON:-python3}"
if [ ! -x .venv/bin/python ]; then
  "$PY" -m venv .venv
fi
SPEC="."
if [ "${CYPHER_LOCAL_STT:-0}" = "1" ]; then SPEC=".[local-stt]"; fi
.venv/bin/python -m pip install -q --disable-pip-version-check -e "$SPEC"
.venv/bin/python -m cypher_voice init
exec .venv/bin/python -m cypher_voice "$@"
