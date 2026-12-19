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

lint:  ## check Python style (PEP 8, 120 columns)
	"$(PY)" -m flake8 --max-line-length 120 biggallery tests tools
.PHONY:lint

e2e:  ## run browser end-to-end tests in Chromium + Firefox (HEADED=1 to watch)
	"$(PY)" -m pytest -q tests/e2e --browser chromium --browser firefox $(if $(HEADED),--headed,)
.PHONY:e2e

fixture:  ## generate test fixtures under .fixtures
	"$(PY)" -m tools.make_fixture "$(FIXTURES)"
.PHONY:fixture

perf:  ## run the performance suite against the fixtures
	"$(PY)" -m tools.perf "$(FIXTURES)"
.PHONY:perf
