"""Server-rendered HTML pages over the same query functions as REST and MCP."""

import re
from collections import defaultdict
from pathlib import Path
from typing import Annotated
from urllib.parse import quote, urlencode

from fastapi import APIRouter, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from markupsafe import Markup, escape

from bugsigdb_app import queries
from bugsigdb_app.checks import split_values
from bugsigdb_app.queries import wiki

HERE = Path(__file__).parent
templates = Jinja2Templates(directory=HERE / "templates")
router = APIRouter(default_response_class=HTMLResponse)

EVIDENCE = {
    "exp": "Experimental evidence",
    "igc": "Inferred from genomic context",
    "tas": "Traceable author statement",
    "nas": "Non-traceable author statement",
    "tax": "Inferred from taxonomy",
    "asr": "Predicted by ancestral state reconstruction",
}
ITALIC_RANKS = {"genus", "species", "strain"}


def group_traits(traits: list[dict]) -> list[dict]:
    """One entry per attribute; one value per distinct value (best score, all sources)."""
    by_attr: dict[str, dict[str, dict]] = defaultdict(dict)
    for t in traits:
        v = by_attr[t["attribute"]].setdefault(t["value"], {
            "value": t["value"], "score": t["score"], "evidence": set(), "sources": set(),
            "type": t["attribute_type"] or "", "frequency": t["frequency"]})
        if (t["score"] or 0) > (v["score"] or 0):
            v["score"], v["frequency"] = t["score"], t["frequency"]
        v["evidence"].add(t["evidence"])
        v["sources"].add(t["attribute_source"])
    out = []
    for attr, values in sorted(by_attr.items()):
        vals = sorted(values.values(), key=lambda v: -(v["score"] or 0))
        kind = "binary" if vals[0]["type"].startswith("binary") else (
            "numeric" if vals[0]["type"].startswith("numeric") else "multistate")
        for v in vals:
            v["evidence"] = sorted(e for e in v["evidence"] if e)
            v["sources"] = sorted(s for s in v["sources"] if s)
            v["predicted"] = v["evidence"] == ["asr"]
        out.append({"attribute": attr, "kind": kind, "values": vals})
    return out


def shown(key: str, value: str | None) -> str:
    """A field's value for reading."""
    if value and key == "region_16s":
        return "V" + value[0] + (f"-V{value[-1]}" if len(value) > 1 else "")
    if key == "mht":
        value = {"TRUE": "Yes", "FALSE": "No"}.get(value, value)
    return ", ".join(split_values(value))


templates.env.globals.update(wiki=wiki, EVIDENCE=EVIDENCE, ITALIC_RANKS=ITALIC_RANKS, shown=shown)
templates.env.filters["num"] = lambda n: f"{n:,}" if isinstance(n, int) else n
templates.env.filters["commas"] = lambda s: s.replace(",", ", ").replace(",  ", ", ")


def sig(v: str | None) -> str | None:
    """Numeric trait values arrive as raw floats (2590.88986211578): 2,591 / 47.6 / 0.7."""
    try:
        x = float(v)
    except (TypeError, ValueError):
        return v
    return f"{round(x):,}" if abs(x) >= 100 else f"{x:.3g}"


templates.env.filters["sig"] = sig


def render(request: Request, name: str, status: int = 200, **ctx):
    return templates.TemplateResponse(request, name, ctx, status_code=status)


@router.get("/")
async def home(request: Request):
    async with queries.snapshot(request.app.state.pool) as c:
        read = {"stats": await queries.stats(c), "genera": await queries.top_taxa(c, "genus", 12),
                "species": await queries.top_taxa(c, "species", 12)}
    return render(request, "home.html", **read)


KIND_LABELS = {"taxon": "Taxa", "condition": "Conditions", "study": "Studies"}
templates.env.globals["KIND_LABELS"] = KIND_LABELS


@router.get("/search")
async def search(request: Request, q: str = "", kind: str | None = None):
    if not q.strip():
        return RedirectResponse("/", status_code=303)
    if kind not in queries.SEARCH_KINDS:
        kind = None
    r = await queries.search(request.app.state.pool, q, per_kind=200 if kind else 8, kind=kind)
    hits = [x for g in r["groups"] for x in g["results"]]
    # jump straight there for an exact ID, or when there is exactly one hit
    if r["redirect"]:
        return RedirectResponse(r["redirect"], status_code=303)
    if len(hits) == 1 or (hits and not kind and sum(x["tier"] == 0 for x in hits) == 1 and hits[0]["tier"] == 0):
        return RedirectResponse(hits[0]["url"], status_code=303)
    return render(request, "search.html", q=q, kind=kind, r=r)


@router.get("/taxon/{tax_id}")
async def taxon(request: Request, tax_id: int):
    card = await queries.get_taxon(request.app.state.pool, tax_id, signature_limit=500)
    if card is None:
        return render(request, "404.html", status=404, what=f"NCBI taxon {tax_id}", tax_id=tax_id)
    conds = card["conditions"]
    scale = max((max(c["increased"], c["decreased"]) for c in conds), default=1) or 1
    return render(request, "taxon.html", t=card, traits=group_traits(card["traits"]), scale=scale,
                  max_site=max((b["n"] for b in card["body_sites"]), default=1))


def authors_short(a: str | None, n: int = 3) -> str:
    names = [x.strip() for x in (a or "").split(",") if x.strip()]
    return ", ".join(names[:n]) + (" et al." if len(names) > n else "")


INLINE_TAGS = re.compile(r"&lt;(/?)(i|sub|sup)&gt;")


def rich(text: str | None) -> Markup:
    """Escape, but keep the <i>/<sub>/<sup> that BugSigDB titles carry (species names, chemical formulas)."""
    return Markup(INLINE_TAGS.sub(r"<\1\2>", str(escape(text or ""))))


templates.env.filters.update(rich=rich, authors_short=authors_short, urlq=lambda s: quote(str(s), safe=""))


@router.get("/studies")
async def studies(request: Request):
    return render(request, "studies.html", studies=await queries.search_studies(request.app.state.pool, "", 5000))


@router.get("/study/{study_id}")
async def study(request: Request, study_id: str):
    s = await queries.get_study(request.app.state.pool, study_id)
    if s is None:
        return render(request, "404.html", status=404, what=f"study {study_id}")
    return render(request, "study.html", s=s)


@router.get("/study/{study_id}/experiment/{experiment_id}")
async def experiment(request: Request, study_id: str, experiment_id: int):
    e = await queries.get_experiment(request.app.state.pool, study_id, experiment_id)
    if e is None:
        return render(request, "404.html", status=404, what=f"experiment {study_id}/{experiment_id}")
    return render(request, "experiment.html", e=e)


@router.get("/study/{study_id}/experiment/{experiment_id}/signature/{signature_id}")
async def signature(request: Request, study_id: str, experiment_id: int, signature_id: int):
    g = await queries.get_signature(request.app.state.pool, study_id, experiment_id, signature_id)
    if g is None:
        return render(request, "404.html", status=404, what=f"signature bsdb:{study_id}/{experiment_id}/{signature_id}")
    return render(request, "signature.html", g=g)


@router.get("/conditions")
async def conditions(request: Request):
    return render(request, "conditions.html", conditions=await queries.list_conditions(request.app.state.pool))


@router.get("/condition/{ontology_id}")
async def condition(request: Request, ontology_id: str):
    c = await queries.get_condition(request.app.state.pool, ontology_id, taxa_limit=300, order="signatures")
    if c is None:
        return render(request, "404.html", status=404, what=f"condition {ontology_id}")
    scale = max((max(t["increased"], t["decreased"]) for t in c["taxa"]), default=1) or 1
    return render(request, "condition.html", c=c, scale=scale,
                  max_site=max((b["n"] for b in c["body_sites"]), default=1))


Terms = Annotated[list[str], Query()]
RANK_PLURALS = {"genus": "genera", "species": "species", "family": "families", "phylum": "phyla"}


def leaning(cell: dict) -> str:
    """How a cell of the matrix looks. No direction for one or two studies: that would read as a finding."""
    if cell["n_studies"] < 3:
        return "few"
    return next((d for d in ("increased", "decreased") if cell[d] >= 0.8 * cell["n_studies"]), "mixed")


templates.env.globals.update(leaning=leaning, RANK_PLURALS=RANK_PLURALS)


@router.get("/matrix")
async def matrix(request: Request, site: str = "feces", rank: str = "genus", c: Terms = (),
                 t: Terms = (), columns: str = "10", rows: str = "25"):
    rank = rank if rank in queries.MATRIX_RANKS else "genus"
    columns, rows = columns if columns in ("20", "40") else "10", rows if rows in ("50", "100") else "25"
    # a form field can name several: "obesity; parkinson"
    c, t = ([x for value in values for x in value.split(";") if x.strip()][:100] for values in (c, t))
    m = await queries.get_matrix(request.app.state.pool, site.strip() or "feces", rank, c, t, int(columns), int(rows))

    kept = {k: m["chosen"][k] + [u["term"] for u in m["unclear"][k]] for k in ("conditions", "taxa")}

    def query(c: list = kept["conditions"], t: list = kept["taxa"]) -> str:
        return urlencode([("site", m["body_site"].lower()), ("rank", rank), *(("c", x) for x in c), *(("t", x) for x in t),
                          *([("columns", columns)] * (columns != "10")), *([("rows", rows)] * (rows != "25"))])
    return render(request, "matrix.html", m=m, query=query, columns=columns, rows=rows)


@router.get("/matrix/studies/{ontology_id}/{tax_id}")
async def matrix_cell(request: Request, ontology_id: str, tax_id: int, site: str = "feces"):
    x = await queries.get_matrix_cell(request.app.state.pool, site, ontology_id, tax_id)
    if x is None:
        return render(request, "404.html", status=404, what=f"{ontology_id} with NCBI taxon {tax_id}")
    return render(request, "matrix_cell.html", x=x, site=site.lower(), back=request.url.query)
