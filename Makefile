COMPOSE = docker compose $(if $(wildcard .env),--env-file .env) -f deploy/compose.yaml
infra-up:
	$(COMPOSE) up -d
infra-down:
	$(COMPOSE) down
migrate:
	cd backend && uv run python -m agentsearch.cli migrate
dev:
	cd backend && uv run honcho -f ../Procfile -e ../.env start
ci:    ## everything CI runs, on its own throwaway infrastructure (scripts/ci)
	scripts/ci
lint:  ## ruff check for backend + connectors (also the first step of scripts/ci)
	scripts/lint
lint-fix: ## ruff safe autofixes (no reformatting), then re-check; run after merging branches
	scripts/lint --fix
test:  ## unit + integration against the dev stack (stop `make dev` first: some tests need exclusive queues)
	cd backend && uv run pytest -q -m "not e2e and not live_llm"
e2e:   ## acceptance against running services (`make dev` in another shell)
	cd backend && uv run pytest -q --live-llm tests/e2e
evals: ## eval harness + gate against running services
	cd backend && uv run python -m agentsearch.evals.run --api http://localhost:8180 --modes fast,balanced,deep --tiers lite,base --out ../evals/results/latest.json && uv run python -m agentsearch.evals.gate --results ../evals/results/latest.json --baseline ../evals/baseline.json
evals-company: ## synthetic company-drive eval + permission-leak suite, gated vs evals/company/baseline.json (~$3.5)
	cd backend && uv run python -m agentsearch.evals.company run --gate
evals-model-gate: ## model gate: company main suite on running services (preset t1, AS_LLM_PROVIDER=anthropic) at lite and base; overall accuracy within 5 points of the baselines (~$3-4.5, capped at $8)
	cd backend && uv run python -m agentsearch.evals.company run --suites main --tier lite --budget 3 --gate --overall-tol 0.05 --baseline ../evals/company/baseline.json && uv run python -m agentsearch.evals.company run --suites main --tier base --budget 5 --gate --overall-tol 0.05 --baseline ../evals/company/baseline-base.json
evals-leak-probes: ## no-LLM leak probes (search/documents/extract as every user); zero leaks or fail
	cd backend && uv run python -m agentsearch.evals.company run --suites probes --gate
