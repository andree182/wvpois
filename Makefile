SSH_HOST ?= andree@login.toolforge.org
TOOL     ?= wvpois
IMAGE    ?= python3.13
URL      ?= https://$(TOOL).toolforge.org

PY_FILES     = app.py update_db.py
STATIC_FILES = test.html grid.html search-wv-client.js README.md
ALL_FILES    = $(PY_FILES) $(STATIC_FILES)

SSH_CMD = ssh -o ControlPath=none $(SSH_HOST)

.PHONY: help check deploy deploy-static restart update-db status logs setup-venv setup-cron serve-local

help:
	@echo "Targets:"
	@echo "  make deploy         Syntax-check, upload all files, and restart webservice"
	@echo "  make deploy-static  Upload HTML/JS/README only (no webservice restart)"
	@echo "  make restart        Restart Toolforge $(IMAGE) webservice"
	@echo "  make update-db      Run one-off DB rebuild job on Toolforge"
	@echo "  make status         Show webservice status, jobs, and /api/status"
	@echo "  make logs           Show webservice logs"
	@echo "  make setup-venv     Create/update ~/www/python/venv inside $(IMAGE) shell"
	@echo "  make setup-cron     Create monthly update-database cron job"
	@echo "  make serve-local    Serve local mockup on http://localhost:8080/test.html"

check:
	python3 -m py_compile $(PY_FILES)

deploy: check
	tar -cf - $(ALL_FILES) | $(SSH_CMD) 'become $(TOOL) bash -lc "mkdir -p ~/www/python/src && tar -xf - -C ~/www/python/src && webservice $(IMAGE) restart"'

deploy-static:
	tar -cf - $(STATIC_FILES) | $(SSH_CMD) 'become $(TOOL) bash -lc "mkdir -p ~/www/python/src && tar -xf - -C ~/www/python/src"'

restart:
	$(SSH_CMD) 'become $(TOOL) bash -lc "webservice $(IMAGE) restart"'

update-db:
	$(SSH_CMD) 'become $(TOOL) bash -lc "toolforge jobs run manual-update --command \"\$$HOME/www/python/venv/bin/python -u \$$HOME/www/python/src/update_db.py\" --image $(IMAGE) --mem 2Gi"'

status:
	$(SSH_CMD) 'become $(TOOL) bash -lc "webservice status && toolforge jobs list"'
	@echo "--- $(URL)/api/status ---"
	@curl -sS $(URL)/api/status && echo ""

logs:
	$(SSH_CMD) 'become $(TOOL) bash -lc "webservice logs"'

setup-venv:
	$(SSH_CMD) 'become $(TOOL) bash -lc "webservice $(IMAGE) shell -- bash -lc \"python3 -m venv ~/www/python/venv && ~/www/python/venv/bin/pip install --upgrade pip && ~/www/python/venv/bin/pip install flask mwparserfromhell requests toolforge pymysql\""'

setup-cron:
	$(SSH_CMD) 'become $(TOOL) bash -lc "toolforge jobs run update-database --command \"\$$HOME/www/python/venv/bin/python -u \$$HOME/www/python/src/update_db.py\" --image $(IMAGE) --schedule \"0 2 1 * *\" --mem 2Gi --emails onfailure"'

serve-local:
	python3 -m http.server 8080
