# ==============================================================================
# DA-IICT Faculty & Staff AI Buddy — Makefile
# ==============================================================================
# Usage:  make <target>

.PHONY: run dev seed-faculty seed-staff seed semester-refresh test help

# ── Application ────────────────────────────────────────────────────────────────
run:
	python -m uvicorn api.main:create_app --factory --host 0.0.0.0 --port 8080

dev:
	python -m uvicorn api.main:create_app --factory --host 127.0.0.1 --port 8000 --reload

# ── MCP Servers ────────────────────────────────────────────────────────────────
mcp-faculty:
	python -m dau_mcp.faculty_mcp_server

mcp-staff:
	python -m dau_mcp.staff_mcp_server

# ── Data Seeding ───────────────────────────────────────────────────────────────
seed-faculty:
	python scripts/seed_faculty.py

seed-staff:
	python scripts/seed_staff.py

seed: seed-faculty seed-staff

# Semester data refresh: docs/semester-checklist.md, step by step, with checks.
# FROM=<n> resumes at a step; DRY=1 checks inputs and writes nothing.
semester-refresh:
	python scripts/semester_refresh.py $(if $(FROM),--from $(FROM)) $(if $(DRY),--dry-run)

# ── Testing ────────────────────────────────────────────────────────────────────
test:
	python -m pytest tests/ -v

# Behavioural evals: real prompt, real tools, real model. Needs GEMINI_API_KEY
# and a database, costs a model call per turn — kept out of `make test` so the
# unit suite stays fast, free and offline. See evals/README.md.
eval:
	python -m evals.run_eval

# ── Help ───────────────────────────────────────────────────────────────────────
help:
	@echo ""
	@echo "  make dev            Start dev server (localhost:8000, hot-reload)"
	@echo "  make run            Start production server (0.0.0.0:8080)"
	@echo "  make mcp-faculty    Start Faculty MCP Server (stdio)"
	@echo "  make mcp-staff      Start Staff MCP Server (stdio)"
	@echo "  make seed-faculty   Scrape & seed faculty data"
	@echo "  make seed-staff     Scrape & seed staff data"
	@echo "  make seed           Seed both faculty and staff"
	@echo "  make semester-refresh  Run the semester data refresh (FROM=<n>, DRY=1)"
	@echo "  make test           Run the test suite"
	@echo "  make eval           Run behavioural evals (needs GEMINI_API_KEY)"
	@echo ""
