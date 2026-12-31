# AGENTS.md

BugSigDB Explorer: taxon, condition and study pages, a REST API and an MCP server over the
[BugSigDB](https://bugsigdb.org) and bugphyzz exports, in one FastAPI app on Postgres. See
[README.md](README.md) for what it does and [CONTRIBUTING.md](CONTRIBUTING.md) for setup.

## Layout

- `src/bugsigdb_app/load.py`: fetches the exports, builds a staging schema and swaps it in.
- `src/bugsigdb_app/queries.py`: every read query. HTML pages, REST and MCP all call these, so a
  new capability usually starts here.
- `src/bugsigdb_app/app.py` (REST + MCP), `web.py` + `templates/` (HTML), `static/` (no build step).
- `curation.py`, `checks.py`, `records.py`, `curate_web.py`, `curate_forms.py`, `papers.py`: the
  curation sandbox, served with `CURATION=1` ([docs/design/curation.md](docs/design/curation.md)).
- `tests/`, `deploy/onclappc02/` (the public deployment).

The app is read-only apart from the curation sandbox: BugSigDB is the source of truth. Sandbox data
must stay labeled as not part of BugSigDB.

## Checks

```sh
uv sync --locked --group vocab
uv run playwright install chromium   # once, for the browser tests
just up && just reset                # Postgres with the pinned snapshot in snapshot.env
just check                           # ruff check + pytest
```

`reset`, `test` and `check` always use this worktree's compose Postgres on `127.0.0.1` (port `DB_PORT`, default
5442) and ignore any `DATABASE_URL` in the shell or `.env`. Run them through `just`: the loader and pytest run
directly use whatever `DATABASE_URL` is set.

CI (`.github/workflows/ci.yml`) runs the same ruff and pytest against the pinned snapshot, and also
runs `docker build .`. Line length is 120.

## Local development

`just dev` runs the app with auto-reload and `/curate` on port 8043. In a git worktree, run
`just env N` (1 to 9) before `just up` so it gets its own containers, database and ports.
`just load` fetches the current exports instead of the pinned snapshot. The curation pages have no
sign-in: keep them off the public site.

## Git and PRs

Open or find an issue first for anything beyond a small fix. Branch from `main`, keep the change
focused, add or update a test when logic changes, and open a PR that says what changed and why and
links the issue (`Closes #N`). Check changed pages in a browser: light and dark, desktop and phone.
