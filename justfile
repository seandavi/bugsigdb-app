# Local dev against the compose Postgres. Ports and project name come from .env (see `just env`).
set dotenv-load
export COMPOSE_PROJECT_NAME := env("COMPOSE_PROJECT_NAME", "bugsigdb-dev")

# This worktree's compose Postgres, on loopback. `reset` swaps schemas and the tests write, so both use
# only this, whatever DATABASE_URL the shell or .env holds.
db_port := env("DB_PORT", "5442")
local_database_url := "postgresql://bsdb:bsdb@127.0.0.1:" + (if db_port =~ '^[0-9]+$' { db_port } else { error("DB_PORT must be a port number") }) + "/bsdb"
export DATABASE_URL := env("DATABASE_URL", local_database_url)

# Give this worktree its own containers, database and ports (n = 1..9; without it, the defaults apply)
env n:
    printf 'COMPOSE_PROJECT_NAME=bugsigdb-dev{{n}}\nDB_PORT=545{{n}}\nAPP_PORT=815{{n}}\nDEV_PORT=825{{n}}\n' > .env

up:
    docker compose up -d --build --wait

# Stop this worktree's environment and delete its database
down:
    docker compose down -v

load:
    uv run python -m bugsigdb_app.load

# Reload the pinned data snapshot that CI uses, into the local compose Postgres
reset:
    set -a && . ./snapshot.env && DATABASE_URL='{{local_database_url}}' uv run python -m bugsigdb_app.load

# Ontology terms, NCBI taxa and allowed values for the forms; run after `load` (~4 GB cache on first run)
vocab:
    uv run --group vocab python -m bugsigdb_app.vocab_load
    just warm

# Read the names the forms search into memory: from a busy disk, one misspelled name can take 10 s. Again after a restart
warm:
    docker compose exec -T db psql -qU bsdb -c "create extension if not exists pg_prewarm" -c "select pg_size_pretty(sum(pg_prewarm(c.oid)) * 8192) as in_memory from pg_class c where relnamespace = 'vocab'::regnamespace and relkind in ('r', 'i')"

dev:
    CURATION=1 CURATION_SECRET=dev uv run uvicorn bugsigdb_app.app:app --reload --port ${DEV_PORT:-8043}

# What CI runs; CI loads the pinned snapshot first (`just reset`)
check: test

test:
    uv run ruff check
    DATABASE_URL='{{local_database_url}}' uv run --group vocab pytest -q  # the browser tests need `uv run playwright install chromium` once
