.PHONY: install lock contract-install rust-check test lint format typecheck python-check frontend-check contract-check check report run-server
.PHONY: security-check contract-security-check
PYTHON ?= .venv/bin/python
RUNNER ?= $(PYTHON)
CARGO ?= cargo

# uv owns the environment: uv.lock is the source of truth; requirements*.lock
# are hashed exports kept for pip-audit and must never be edited by hand.
install:
	uv sync --frozen --all-extras --python 3.15

lock:
	uv lock --python 3.15
	uv export --frozen --no-emit-project --no-header --format requirements.txt -o requirements.lock
	uv export --frozen --all-extras --no-emit-project --no-header --format requirements.txt -o requirements-dev.lock

contract-install:
	cd contracts && npm ci --ignore-scripts --no-audit --no-fund

rust-check:
	$(CARGO) fmt --manifest-path crates/Cargo.toml --all -- --check
	$(CARGO) clippy --manifest-path crates/Cargo.toml --workspace --all-targets --locked -- -D warnings
	$(CARGO) test --manifest-path crates/Cargo.toml --workspace --locked

test:
	$(RUNNER) -m pytest

lint:
	$(PYTHON) -m compileall -q src tests scripts
	$(PYTHON) -m ruff check src tests scripts

format:
	$(PYTHON) -m ruff format --check src tests scripts

typecheck:
	MYPYPATH=src $(PYTHON) -m mypy --explicit-package-bases src scripts/check_*.py

python-check: lint format typecheck test

contract-check:
	cd contracts && forge fmt --check
	cd contracts && forge build
	cd contracts && FOUNDRY_PROFILE=ci forge test --no-match-path "test/Deploy*.t.sol"
	cd contracts && FOUNDRY_PROFILE=ci forge test --match-path "test/Deploy*.t.sol" --threads 1
	cd contracts && forge lint

frontend-check:
	$(PYTHON) -m scripts.check_dashboard

# Slither cleans contracts/out and rebuilds without the mocks used by the Anvil drill.
# Build and test the complete fixture set before Python consumes those artifacts.
check: contract-check python-check frontend-check

report:
	PYTHONPATH=src $(PYTHON) scripts/analyze_benchmark.py --fixture --output reports/benchmark-hook-analysis.md

run-server:
	mkdir -p data
	$(PYTHON) scripts/run_server.py --config configs/server.local.toml

security-check:
	# Audit against the index the lock was resolved from. A developer's pip mirror can lag a
	# release and fail this gate on a version PyPI already serves, which is not a finding.
	$(PYTHON) -m pip_audit --require-hashes --index-url https://pypi.org/simple \
		-r requirements-dev.lock
	$(PYTHON) -m bandit -r src scripts --ignore-nosec
	$(PYTHON) -m scripts.check_secrets

contract-security-check:
	cd contracts && VIRTUAL_ENV="$(abspath .venv)" ../.venv/bin/slither . --filter-paths node_modules --exclude-dependencies --fail-pedantic

# Offline fixed pipeline; exit 3 means retained inputs are incomplete, not trading approval.
WORKFLOW ?= configs/workflow.current.json
RUN_OUTPUT ?= reports/runs/current
.PHONY: run verify-run
run:
	$(PYTHON) -m scripts.run_lp_research --workflow "$(WORKFLOW)" --output "$(RUN_OUTPUT)" --resume

verify-run: check run

# Base canary: live is release-gated; recovery never constructs a signer.
SIGNER_SOCKET ?= $(HOME)/.oasis/signer.sock
.PHONY: shadow live live-report live-stop live-check live-readiness live-reconcile live-deployment-check profit-deployment-check
live-deployment-check:
	$(PYTHON) -m scripts.verify_live_compose
profit-deployment-check:
	$(PYTHON) -m scripts.verify_profit_compose
LIVE_IMAGE ?= oasis-live:local
LIVE_START_OUTPUT ?= reports/runs/base-bounded
LIVE_TICKS ?= 1
.PHONY: live-docker live-docker-readiness
live-docker-readiness:
	$(PYTHON) -m scripts.start_live_deployment
live-docker:
	$(PYTHON) -m scripts.start_bounded_base --image "$(LIVE_IMAGE)" --out "$(LIVE_START_OUTPUT)" --ticks "$(LIVE_TICKS)"
QUALITY_OUTPUT ?= reports/runs/live-quality
.PHONY: live-quality
live-quality:
	$(PYTHON) -m scripts.check_live_quality --out "$(QUALITY_OUTPUT)"
live-readiness:
	$(PYTHON) scripts/run_live_lp.py --mode live --readiness
live-reconcile:
	$(PYTHON) scripts/run_live_lp.py --mode live --reconcile-only
live-check:
	$(PYTHON) scripts/run_live_lp.py --mode live --check
shadow:
	$(PYTHON) scripts/run_live_lp.py --mode shadow
live:
	$(PYTHON) scripts/run_live_lp.py --mode live --signer-socket "$(SIGNER_SOCKET)"
live-report:
	$(PYTHON) scripts/run_live_lp.py --mode $(or $(MODE),live) --report
live-stop:
	touch data/live/STOP

# Shadow spot agent: live OKX/GMGN claims, paper book only, no key, no broadcast.
SPOT_RUN ?= data/spot/shadow
.PHONY: spot-shadow spot-report spot-live-preflight
spot-shadow:
	$(PYTHON) -m scripts.run_spot_agent --out "$(SPOT_RUN)" --interval $(or $(INTERVAL),120)
# Agentic Wallet diagnostics only; this entry point has no spot signing authority.
spot-live-preflight:
	$(PYTHON) -m scripts.run_spot_agent --out "$(or $(SPOT_LIVE_RUN),data/spot/live)" --live --preflight-only \
		--max-trade-usd $(or $(MAX_TRADE_USD),20) --confirm "LIVE SPOT ON BASE FROM 0x95a91b0afbc5fb3dbbffa1be8aaff5c14772a900"
spot-report:
	$(PYTHON) -m scripts.report_spot_shadow --run "$(SPOT_RUN)"
