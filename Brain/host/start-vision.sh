#!/usr/bin/env bash
set -e
cd "$(dirname "$0")/.."
url=$(docker compose exec -T conversation python -c 'import os; print(bool(os.getenv("VISION_URL","").strip()))')
if [[ "$url" != True ]]; then
    echo "Camera descriptions disabled: set VISION_URL and VISION_TOKEN in Brain/.env."
    exit 0
fi
export PATH="$HOME/.local/bin:$PATH"
python3 -m cloud.notebook ensure
