#!/usr/bin/env bash
# Stage the read-only shadow runtime on oasis-tokyo, entirely inside /dev/shm.
#
# The root disk there sits about 270 MB above the aleph-tx capture eviction floor (16 GiB free),
# so nothing is written outside /dev/shm. A reboot clears the stage. No key, .env or wallet file
# is shipped; the shadows are read-only.
#
# Usage: docs/verification/fixtures/stage_tokyo_shadow.sh
set -euo pipefail

REMOTE=(gcloud compute ssh oasis-tokyo --project=project-ff5f81e1-75cb-4887-8df
  --zone=asia-northeast1-b --tunnel-through-iap --command)
BUILD=/tmp/oasis-linux-build
SHIP=/tmp/oasis-tokyo-ship

# 1. Linux x86_64 native core, built in Docker from the locked workspace.
mkdir -p "$BUILD"
docker run --rm --platform linux/amd64 -v "$PWD/crates":/src/crates:ro -v "$BUILD":/out \
  -w /src/crates rust:1-bookworm sh -c \
  'CARGO_TARGET_DIR=/tmp/t cargo build --release --locked -p oasis-core --lib \
   && cp /tmp/t/release/liboasis_core.so /out/'

# 2. Hash-pinned subset of requirements.lock: only what the shadow scripts import.
mkdir -p "$SHIP"
.venv/bin/python - "$SHIP/shadow.lock" <<'EOF'
import re, sys
from pathlib import Path
want = {
    "annotated-types", "anyio", "certifi", "click", "cytoolz", "eth-abi", "eth-hash",
    "eth-keys", "eth-typing", "eth-utils", "h11", "hexbytes", "httpcore", "httpx", "idna",
    "parsimonious", "pycryptodome", "pydantic", "pydantic-core", "regex", "rlp", "toolz",
    "typing-extensions", "typing-inspection", "websockets",
}
norm = lambda s: re.sub(r"[-_.]+", "-", s).lower()
blocks = re.split(r"\n(?=[a-zA-Z0-9])", Path("requirements.lock").read_text())
keep = [b for b in blocks if (m := re.match(r"([A-Za-z0-9_.-]+)==", b)) and norm(m.group(1)) in want]
if len(keep) != len(want):
    raise SystemExit(f"lock subset has {len(keep)} of {len(want)} packages")
Path(sys.argv[1]).write_text("\n".join(keep) + "\n")
EOF
cp "$BUILD/liboasis_core.so" "$SHIP/"
COPYFILE_DISABLE=1 tar --exclude='__pycache__' -czf "$SHIP/app.tgz" \
  src/oasis_agent pyproject.toml \
  docs/verification/fixtures/run_base_log_state_shadow.py \
  docs/verification/fixtures/run_multichain_block_shadow.py \
  reports/research/robinhood-next-window-20261127/forward/routes.json \
  -C "$SHIP" liboasis_core.so shadow.lock

# 3. uv, Python 3.15, venv and packages under /dev/shm/oasis.
"${REMOTE[@]}" 'set -e; S=/dev/shm/oasis; mkdir -p $S/app $S/bin $S/cache $S/py $S/runs
export UV_CACHE_DIR=$S/cache UV_PYTHON_INSTALL_DIR=$S/py UV_INSTALL_DIR=$S/bin \
  UV_NO_MODIFY_PATH=1 XDG_DATA_HOME=$S/data XDG_CACHE_HOME=$S/cache XDG_CONFIG_HOME=$S/config
tar -xzf - -C $S/app
[ -x $S/bin/uv ] || curl -LsSf https://astral.sh/uv/install.sh | sh >/dev/null
[ -x $S/venv/bin/python ] || { $S/bin/uv python install 3.15 && $S/bin/uv venv -q --python 3.15 $S/venv; }
$S/bin/uv pip install -q --python $S/venv/bin/python --require-hashes --no-deps -r $S/app/shadow.lock
du -sh $S; df -BM / | tail -1' < "$SHIP/app.tgz"
