#!/usr/bin/env bash
set -eu
cd "$(dirname "$0")/.."
mkdir -p data/models/whisper-tiny
docker compose run --rm --no-deps -T -v "$PWD/data/models/whisper-tiny:/model:rw" conversation python - <<'PY'
from huggingface_hub import snapshot_download
from pathlib import Path
files = ["config.json", "tokenizer.json", "model.bin", "vocabulary.txt"]
if not all((Path("/model") / f).is_file() for f in files):
    snapshot_download("Systran/faster-whisper-tiny", revision="d90ca5fe260221311c53c58e660288d3deb8d356",
                      allow_patterns=files, local_dir="/model")
PY
