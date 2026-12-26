#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"
python3 -c 'import sys; assert sys.version_info >= (3,10), "Python 3.10+ required"'
[ -x .venv/bin/python ] || python3 -m venv .venv
if ! .venv/bin/python -c 'import PIL,numpy,imageio_ffmpeg' 2>/dev/null; then
  .venv/bin/python -m pip install -r requirements.txt
fi
if ! .venv/bin/python -c "import wgpu; assert wgpu.__version__.startswith('0.33.')" 2>/dev/null; then
  .venv/bin/python -m pip install -r requirements-gpu.txt || echo "Optional GPU dependency unavailable; CPU remains available."
fi
exec .venv/bin/python -m cat_tv "$@"
