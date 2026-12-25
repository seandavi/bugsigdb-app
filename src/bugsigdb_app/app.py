"""FastAPI app: HTML pages, REST under /api, MCP (streamable HTTP) at /mcp."""

import os
from contextlib import asynccontextmanager
from typing import Any

import asyncpg
from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from mcp.server.mcpserver import MCPServer
from mcp.server.transport_security import TransportSecuritySettings

from bugsigdb_app import export, queries, web

state: dict[str, asyncpg.Pool] = {}


def pool() -> asyncpg.Pool:
    return state["pool"]


mcp = MCPServer(
    "bugsigdb",
    instructions="BugSigDB: published microbiome signatures (sets of taxa reported increased or decreased "
    "in a case group vs a control group), with bugphyzz traits for each taxon. "
    "Hierarchy: study > experiment (one comparison: condition, body site, groups) > signature (direction + taxa). "
    "`direction`, and an experiment's alpha diversity fields, say how `group1` (the cases) differs from `group0` (the "
    "reference): increased means more in group1. "
    "Start with search (any entity, any ID); search_taxa, search_studies and search_conditions narrow to one kind. "
    "A signature's `taxa` have NCBI IDs. What it lists without one is in `names_without_id`, as written (null: no name "
    "either), and `n_without_id` says how many there are. They count as reported taxa of that signature, but are in no "
    "taxon card, ranking or other count. A taxon that a signature lists more than once is in `taxa` once, with "
    "`n_listed` above 1. "
    "get_condition ranks taxa by how consistently they go up or down in that condition (sign test). "
    "A study's `origin` is 'bugsigdb' or 'sandbox', and so is that of everything in it. Sandbox data was curated on "
    "this site to try out curation: it is NOT part of BugSigDB, so say so whenever you report it. A sandbox study "
    "that corrects one of BugSigDB's has `original_url`, BugSigDB's own page of it. Counts include sandbox data; "
    "the `n_sandbox` or `n_sandbox_*` beside them says how much. "
    "Study IDs are usually PMIDs; signature IDs look like bsdb:<study>/<experiment>/<signature>. "
    "Data licenses: BugSigDB CC BY 4.0, bugphyzz CC BY-SA 4.0; attribute both when reusing results.",
)


@mcp.tool()
async def search(q: str, per_kind: int = 5, kind: str | None = None) -> dict[str, Any]:
    """Search everything at once: taxa, conditions and studies by name, title, author, keyword, or by exact ID
    (NCBI tax ID, PMID, DOI or DOI prefix, EFO/MONDO ID). Tolerates typos. Results are grouped by kind,
    best group first, each with a total count. `kind` limits to one of taxon, condition, study.
    A query like bsdb:<study>/<experiment>/<signature> returns a `redirect` path and that study's `origin` instead."""
    return await queries.search(pool(), q, min(per_kind, 50), kind)


@mcp.tool()
async def search_taxa(q: str, limit: int = 20) -> list[dict[str, Any]]:
    """Find taxa by (partial) name or exact NCBI tax ID, most-studied first."""
    return await queries.search_taxa(pool(), q, limit)


@mcp.tool()
async def get_taxon(tax_id: int, signature_limit: int = 100) -> dict[str, Any] | None:
    """Taxon card: lineage, children, BugSigDB signatures (own and descendants'), bugphyzz traits."""
    return await queries.get_taxon(pool(), tax_id, signature_limit)


@mcp.tool()
async def search_studies(q: str = "", limit: int = 20, offset: int = 0) -> list[dict[str, Any]]:
    """Find studies by text in title, authors, journal, PMID or DOI; newest first."""
    return await queries.search_studies(pool(), q, limit, offset)


@mcp.tool()
async def get_study(study_id: str) -> dict[str, Any] | None:
    """A study (usually keyed by PMID) with all its experiments and their signatures' taxa."""
    return await queries.get_study(pool(), study_id)


@mcp.tool()
async def get_experiment(study_id: str, experiment_id: int) -> dict[str, Any] | None:
    """One experiment: compared groups and sizes, condition, body site, methods, diversity, signatures with taxa."""
    return await queries.get_experiment(pool(), study_id, experiment_id)


@mcp.tool()
async def get_signature(study_id: str, experiment_id: int, signature_id: int) -> dict[str, Any] | None:
    """One signature (bsdb:<study>/<experiment>/<signature>): direction, taxa, context, and similar signatures."""
    return await queries.get_signature(pool(), study_id, experiment_id, signature_id)


@mcp.tool()
async def search_conditions(q: str = "", limit: int = 50) -> list[dict[str, Any]]:
    """Find conditions (EFO/MONDO terms) by name or ontology ID, with study and signature counts."""
    return await queries.list_conditions(pool(), q, limit)


@mcp.tool()
async def get_condition(ontology_id: str, taxa_limit: int = 50) -> dict[str, Any] | None:
    """A condition's studies, body sites, and taxa ranked by consistency of direction (sign-test p)."""
    return await queries.get_condition(pool(), ontology_id, taxa_limit)


# DNS-rebinding protection: allow only the hosts we actually serve on.
hosts = os.environ.get("ALLOWED_HOSTS", "localhost,127.0.0.1").split(",")
mcp_app = mcp.streamable_http_app(
    stateless_http=True,
    transport_security=TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=[h for host in hosts for h in (host, f"{host}:*")],
        allowed_origins=[f"{s}://{h}" for host in hosts for s in ("http", "https") for h in (host, f"{host}:*")],
    ),
)


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Plan every query for its own values: after five runs Postgres would switch to a one-size plan, and pages of broad
    # taxa went from 1.0 s to 4.9 s (/taxon/2) and 0.6 s to 2.3 s (/taxon/1239). No JIT: right after a rebuild the new
    # tables have no statistics, estimates are huge, and compiling took 0.4 s of a search that takes 5 ms.
    state["pool"] = app.state.pool = await asyncpg.create_pool(
        os.environ["DATABASE_URL"], server_settings={"plan_cache_mode": "force_custom_plan", "jit": "off"})
    async with mcp.session_manager.run():
        yield
    await state.pop("pool").close()


app = FastAPI(
    title="BugSigDB Explorer API",
    description="Read-only access to BugSigDB signatures (CC BY 4.0, https://bugsigdb.org) and bugphyzz traits "
    "(CC BY-SA 4.0, https://github.com/waldronlab/bugphyzz), organized by taxon, study and condition. "
    "Studies with origin 'sandbox' were curated on this site and are NOT part of BugSigDB; counts include them, and "
    "n_sandbox and n_sandbox_* fields say how many. "
    "A signature's direction, and an experiment's alpha diversity, say how group1 (the cases) differs from group0 (the "
    "reference): increased means more in group1. "
    "What a signature lists without an NCBI ID is in names_without_id, not in taxa, and in no other count. "
    "Source and issues: https://github.com/seandavi/bugsigdb-app",
    license_info={"name": "Code: MIT. Data: CC BY 4.0 (BugSigDB), CC BY-SA 4.0 (bugphyzz)",
                  "url": "https://github.com/seandavi/bugsigdb-app#license"},
    lifespan=lifespan, docs_url="/api/docs", redoc_url=None, openapi_url="/api/openapi.json")
app.add_middleware(GZipMiddleware, minimum_size=1000)
app.include_router(web.router)
app.include_router(export.router)
if os.environ.get("CURATION") == "1":  # off on the public site: anyone who can open these pages can publish
    from bugsigdb_app import curate_web
    app.include_router(curate_web.router)
    app.add_exception_handler(curate_web.SomeoneElse, curate_web.someone_else)
app.mount("/static", StaticFiles(directory=web.HERE / "static"), name="static")


@app.exception_handler(asyncpg.DataError)
async def impossible_id(request: Request, exc: asyncpg.DataError):
    """An address with a number too large for the database, or a NUL character: nothing has that ID."""
    if request.method != "GET" or type(exc) not in (asyncpg.DataError, asyncpg.CharacterNotInRepertoireError):
        raise exc  # its subclasses are errors in a query
    if request.url.path.startswith("/api/"):
        return JSONResponse({"detail": "not found"}, 404)
    return web.render(request, "404.html", status=404, what=request.url.path)


def found(x, what: str):
    if x is None:
        raise HTTPException(404, f"{what} not found")
    return x


@app.get("/api/search", tags=["search"])
async def api_search(q: str, per_kind: int = 5, kind: str | None = None):
    """Taxa, conditions and studies matching `q` (names, titles, authors, IDs; typo-tolerant), grouped by kind."""
    if kind is not None and kind not in queries.SEARCH_KINDS:
        raise HTTPException(422, f"kind must be one of {', '.join(queries.SEARCH_KINDS)}")
    return await queries.search(pool(), q, min(per_kind, 200), kind)


@app.get("/api/taxa", tags=["taxa"])
async def api_search_taxa(q: str, limit: int = 20):
    return await queries.search_taxa(pool(), q, min(limit, 200))


@app.get("/api/taxa/{tax_id}", tags=["taxa"])
async def api_get_taxon(tax_id: int, signature_limit: int = 100):
    return found(await queries.get_taxon(pool(), tax_id, min(signature_limit, 1000)), "taxon")


@app.get("/api/studies", tags=["studies"])
async def api_search_studies(q: str = "", limit: int = 50, offset: int = 0):
    return await queries.search_studies(pool(), q, min(limit, 500), offset)


@app.get("/api/studies/{study_id}", tags=["studies"])
async def api_get_study(study_id: str):
    return found(await queries.get_study(pool(), study_id), "study")


@app.get("/api/studies/{study_id}/experiments/{experiment_id}", tags=["studies"])
async def api_get_experiment(study_id: str, experiment_id: int):
    return found(await queries.get_experiment(pool(), study_id, experiment_id), "experiment")


@app.get("/api/studies/{study_id}/experiments/{experiment_id}/signatures/{signature_id}", tags=["studies"])
async def api_get_signature(study_id: str, experiment_id: int, signature_id: int):
    return found(await queries.get_signature(pool(), study_id, experiment_id, signature_id), "signature")


@app.get("/api/conditions", tags=["conditions"])
async def api_list_conditions(q: str = "", limit: int = 2000):
    return await queries.list_conditions(pool(), q, limit)


@app.get("/api/conditions/{ontology_id}", tags=["conditions"])
async def api_get_condition(ontology_id: str, taxa_limit: int = 150, min_signatures: int = 2):
    return found(await queries.get_condition(pool(), ontology_id, taxa_limit, min_signatures), "condition")


@app.get("/api/matrix", tags=["conditions"])
async def api_get_matrix(site: str = "feces", rank: str = "genus", c: web.Terms = (), t: web.Terms = (),
                         n_conditions: int = 10, n_taxa: int = 25):
    """How many studies report each taxon only increased, only decreased or both, in each condition at one body site.
    `c` and `t` choose conditions and taxa by ID or name. A taxon's `cells` are in the order of `conditions`; null means
    that no study reports it, which is not evidence of no change."""
    if rank not in queries.MATRIX_RANKS:
        raise HTTPException(422, f"rank must be one of {', '.join(queries.MATRIX_RANKS)}")
    m = await queries.get_matrix(pool(), site, rank, c, t, max(1, min(n_conditions, 50)), max(1, min(n_taxa, 500)))
    return {k: v for k, v in m.items() if k != "choices"}


@app.get("/healthz")
async def healthz():
    await pool().fetchval("select 1")
    return {"ok": True}


app.mount("/", mcp_app)  # serves /mcp; mounted last so /api routes win
