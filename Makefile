CUR_DIR:=$(shell pwd)
VENV:=$(CUR_DIR)/venv
PY:=$(VENV)/bin/python
FIXTURES:=$(CUR_DIR)/.fixtures

help: ## Show this help message
	@perl -nle'print $& if m{^[a-zA-Z_-]+:.*?## .*$$}' $(MAKEFILE_LIST) | sort | awk 'BEGIN {FS = ":.*?## "}; {printf "\033[36m%-30s\033[0m %s\n", $$1, $$2}'

up:  ## create the virtual environment
	python3.12 -m venv "$(VENV)"
	"$(VENV)/bin/pip" install -r requirements.txt
.PHONY:up

browsers:  ## install the Playwright browsers used by e2e/perf (Chromium, Firefox)
	"$(PY)" -m playwright install chromium firefox
.PHONY:browsers

run:  ## run biggallery on the current directory (ROOT=path to override)
	"$(PY)" -m biggallery $(ROOT)
.PHONY:run

test:  ## run unit, API and WebSocket tests
	"$(PY)" -m pytest -q tests --ignore=tests/e2e
.PHONY:test

e2e:  ## run browser end-to-end tests (headed Chromium + Firefox)
	"$(PY)" -m pytest -q tests/e2e --headed --browser chromium --browser firefox
.PHONY:e2e

fixture:  ## generate test fixtures under .fixtures
	"$(PY)" tools/make_fixture.py "$(FIXTURES)"
.PHONY:fixture

perf:  ## run the performance suite against the fixtures
	"$(PY)" tools/perf.py "$(FIXTURES)"
.PHONY:perf
