# Common development commands; each target wraps a command documented in README.md.
#
# Decision: a Makefile over a task-runner dependency (nox, invoke, just), because make ships with Linux and macOS
# and every target stays a one-line wrapper around the documented command.

PYTHON ?= .venv/bin/python
PORT ?= 8000
RETAILER ?= R059
IMAGE ?= marico-gt-voice-agent
# Extra `docker build` flags, empty by default. Use DOCKER_BUILD_FLAGS=--network=host when containers on the default
# bridge network cannot reach the Debian mirror (apt-get reports "no longer has a Release file"). Deploys are unaffected:
# Cloud Build builds the image remotely.
DOCKER_BUILD_FLAGS ?=

.DEFAULT_GOAL := help
.PHONY: help setup test test-online lint run text-sim reset e2e eval image deploy

help:  ## List the targets
	@grep -E '^[a-z0-9-]+:.*## ' $(MAKEFILE_LIST) | awk -F':.*## ' '{printf "  %-12s %s\n", $$1, $$2}'

setup:  ## Create .venv and install the app, the dev tools and the package (editable)
	python3 -m venv .venv
	.venv/bin/pip install -r requirements.txt -r requirements-dev.txt
	.venv/bin/pip install -e .

test:  ## Offline test suite (no keys needed)
	$(PYTHON) -m pytest

test-online:  ## Live provider checks: keys, Sarvam and Gemini reachable (needs keys in .env)
	$(PYTHON) scripts/preflight.py --online

lint:  ## Ruff: style, imports and docstrings
	$(PYTHON) -m ruff check .

run:  ## Web app (PORT=8000): landing page, Marico console, retailer phone app
	$(PYTHON) -m uvicorn telecaller.web.main:app --port $(PORT)

text-sim:  ## Text simulator in the terminal; you play the retailer (RETAILER=R059)
	$(PYTHON) -m telecaller.channels.text_cli --retailer $(RETAILER)

reset:  ## Re-seed the demo database (before each rehearsal)
	$(PYTHON) scripts/reset_demo_state.py

e2e:  ## Ring-flow test with the real providers on a throwaway local server
	$(PYTHON) scripts/e2e_live_demo.py

eval:  ## Scenario pass^k, engine latency and sample transcripts (writes docs/evaluation/EVAL_REPORT.md)
	$(PYTHON) eval/run_eval.py

image:  ## Build the Cloud Run image locally from the same staged context a deploy uploads
	rm -rf build/context
	scripts/stage_build_context.sh build/context
	docker build $(DOCKER_BUILD_FLAGS) -t $(IMAGE) build/context

deploy:  ## Deploy to Cloud Run: make deploy PROJECT_ID=<id> (needs the gcloud CLI; see docs/operations/DEPLOYMENT.md)
	scripts/deploy_gcp.sh
