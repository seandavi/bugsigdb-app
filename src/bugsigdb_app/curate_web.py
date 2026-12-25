"""Pages for curating a study: draft, check, submit, review, publish. Only served with CURATION=1.

Thin over `curation` (rules), `checks` and `vocab`. A form holds one part of a study (its paper, or one experiment
with its signatures) and posts all of it; the server reads it onto the latest version, and either saves or shows the
same page again with everything that was typed. Every page works without curate.js.
"""

import copy
import hashlib
import hmac
import os
import re
import secrets
from collections import Counter
from dataclasses import dataclass, field
from typing import Annotated, Any
from urllib.parse import parse_qsl, quote, urlsplit

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

from bugsigdb_app import curation, papers, vocab
from bugsigdb_app.checks import ALPHA_DIVERSITY, Finding, check, split_values
from bugsigdb_app.curation import Actor, Refused, Stale
from bugsigdb_app.load import RANKS, parse_conditions
from bugsigdb_app.records import EXPERIMENT_FIELDS, SIGNATURE_FIELDS, STUDY_FIELDS, Lineages, Record
from bugsigdb_app.web import render, templates

router = APIRouter(prefix="/curate", default_response_class=HTMLResponse, include_in_schema=False)

# Made-up people for the sandbox; whoever opens a page picks one, so never serve this where it matters who acts
PEOPLE = {a.name: a for a in (Actor("Ana"), Actor("Ben"), Actor("Rita", reviewer=True), Actor("Rex", reviewer=True))}
SECRET = (os.environ.get("CURATION_SECRET") or secrets.token_hex()).encode()
COOKIE = "curation_person"


@dataclass(frozen=True)
class Field:
    """How a field of a record is asked for. Kinds: text, number, long, one (of a list), many (values, usually of a
    list), term (ontology terms, with their IDs in the field `ids`), host, region."""
    key: str
    label: str
    help: str = ""
    kind: str = "text"
    ids: str | None = None


# Help texts follow BugSigDB's own property descriptions and help pages
DESIGN = Field("design", "Study design", "How the people or animals were chosen and compared. Pick more than one if the paper has several.", "many")
CITATION = [
    Field("title", "Title", kind="long"),
    Field("authors", "Authors", "Family name and initials, separated by commas: Smith J., Doe A.B.", "long"),
    Field("journal", "Journal"),
    Field("year", "Year", "Four digits.", "number"),
    Field("pmid", "PMID", "The paper's number in PubMed.", "number"),
    Field("doi", "DOI", "Starts with 10."),
    Field("url", "Link", "Only needed if the paper has no PMID or DOI."),
    Field("keywords", "Keywords", "Separated by commas."),
]
QUALITY = Field("quality_control", "Known problems with this paper", "For example, that it was retracted. Leave empty if you know of none.", "many")
GROUPS = [
    Field("group1", "Group 1: the group of interest", "Its name in the paper: the cases, the exposed or the treated."),
    Field("n1", "Number of subjects in group 1", kind="number"),
    Field("group0", "Group 0: the reference", "Its name in the paper: the controls, the unexposed, or before treatment."),
    Field("n0", "Number of subjects in group 0", kind="number"),
    Field("group1_definition", "What puts a subject in group 1", "The diagnosis or criteria the authors used.", "long"),
]
WHERE = [
    Field("host_species", "Host species", "Whose microbes were sampled? Type a name, such as human or mouse.", "host"),
    Field("body_site", "Body site", "Where the samples were taken, such as stool or saliva.", "term", "uberon_id"),
    Field("condition", "Condition", "What distinguishes the groups: a disease, an exposure or a treatment.", "term", "condition_ids"),
    Field("location", "Country", "Where the subjects were recruited.", "many"),
]
METHODS = [
    Field("sequencing_type", "Sequencing type", "How microbes were measured. WMS is whole metagenome shotgun sequencing.", "one"),
    Field("region_16s", "16S variable region", "For 16S only. V3-V4 is from V3 to V4.", "region"),
    Field("platform", "Sequencing platform", "The maker of the machine, such as Illumina.", "many"),
    Field("test", "Statistical test", "The test or tool that found the differences in taxa.", "many"),
    Field("threshold", "Significance threshold", "The p-value or FDR cutoff, such as 0.05.", "number"),
    Field("mht", "Corrected for multiple testing?", "Yes if the authors use q-values, FDR, Bonferroni or Benjamini-Hochberg. LEfSe alone does not correct.", "one"),
    Field("lda", "LDA score threshold", "For LEfSe only: the cutoff, usually 2 or more.", "number"),
    Field("transformation", "Data transformation", "What was done to the abundances before the test.", "one"),
]
DESIGNED = [
    Field("matched_on", "Matched on", "What the groups were matched on, such as age or sex.", "many"),
    Field("confounders", "Confounders controlled for", "What the analysis was adjusted or stratified for.", "many"),
    Field("antibiotics_exclusion", "Antibiotics exclusion", "How recent antibiotic use kept someone out, such as 3 months.", "long"),
]
DIVERSITY = [Field(k, k.replace("_", " ").capitalize(), kind="one") for k in ALPHA_DIVERSITY]
PAPER = [DESIGN, *CITATION, QUALITY]
EXPERIMENT = [*GROUPS, *WHERE, *METHODS, *DESIGNED, *DIVERSITY]
SOURCE = Field("source", "Where in the paper", "The table or figure, such as Table 2 or Figure 3B.")
DESCRIPTION = Field("description", "What it shows", "Optional: the caption, or a sentence of your own.", "long")
LISTS = {"many", "one"}  # kinds whose known values come from vocab.allowed
SEARCHED = {"condition": "condition", "body_site": "body_site", "host_species": "host_species"}  # field -> vocab kind
LABELS = (STUDY_FIELDS | EXPERIMENT_FIELDS | SIGNATURE_FIELDS | {"direction": "Direction"}
          | {f.key: f.label for f in (*PAPER, *EXPERIMENT, SOURCE, DESCRIPTION)})
STATES = {"draft": "Draft", "submitted": "Waiting for review", "returned": "Sent back", "published": "Published"}


# --- who is asking ---

def _signed(name: str) -> str:
    return f"{name}.{hmac.new(SECRET, name.encode(), hashlib.sha256).hexdigest()}"


def person(request: Request) -> Actor | None:
    cookie = request.cookies.get(COOKIE, "")
    name = cookie.partition(".")[0]
    return PEOPLE.get(name) if hmac.compare_digest(cookie.encode(), _signed(name).encode()) else None


def actor(request: Request) -> Actor:
    if who := person(request):
        return who
    if request.method == "GET":
        raise HTTPException(303, headers={"Location": f"/curate?next={quote(str(request.url.path))}"})
    raise HTTPException(403, "Nobody is chosen as the curator any more. Open /curate in another tab, choose who you "
                             "are, then come back and press the button again. What you typed is still here.")


class Form(dict[str, list[str]]):
    """Every value of every field, plus `pairs` in the order of the page."""

    def __init__(self, body: str):
        # parsed here, since Starlette's own parser stops at 1,000 fields and a long list of taxa has more
        self.pairs = [(k, v.replace("\r\n", "\n")) for k, v in parse_qsl(body, keep_blank_values=True)]
        for k, v in self.pairs:
            self.setdefault(k, []).append(v)

    def one(self, name: str) -> str:
        return self.get(name, [""])[-1].strip()

    def number(self, name: str) -> int | None:
        return int(self.one(name)) if re.fullmatch(r"[0-9]{1,9}", self.one(name)) else None


async def posted(request: Request) -> Form:
    """The form, if it was sent from a page of this site: a browser says where a post comes from."""
    site, origin = request.headers.get("sec-fetch-site"), request.headers.get("origin", "")
    if site != "same-origin" and not (site is None and urlsplit(origin).netloc == request.headers.get("host")):
        raise HTTPException(403, "This form was not sent from this site. Open the page again and retry.")
    return Form((await request.body()).decode())


Who = Annotated[Actor, Depends(actor)]
Posted = Annotated[Form, Depends(posted)]


# --- from a form to a record ---

def _squash(text: str | None) -> str:
    return " ".join((text or "").split())


@dataclass
class Typed:
    """What a form says that a record can't hold yet, by the path `checks` would use."""
    asks: dict[str, dict[str, Any]] = field(default_factory=dict)  # "condition" -> {"text", "options"}: which one?
    rows: dict[int, list[dict[str, Any]]] = field(default_factory=dict)  # signature number -> see _rows
    unseen: list[int] = field(default_factory=list)  # signatures with matches the curator has not seen yet


async def read_fields(db: Any, fields: list[Field], old: dict[str, str | None], form: Form, typed: Typed,
                      prefix: str = "") -> dict[str, str | None]:
    """The record's fields as the form has them. What was not touched keeps the exact text it had."""
    out = dict(old)
    for f in fields:
        name = prefix + f.key
        if f.kind in ("many", "host", "term"):
            chosen, text = list(dict.fromkeys(form.get(name, []))), form.one(f"add.{name}")
            if form.one(f"choose.{name}") and text == form.one(f"asked.{name}"):  # the answer to "which one?"
                chosen, text = [*chosen, form.one(f"choose.{name}")], ""
        if f.kind == "term":
            await _read_terms(db, f, old, out, chosen, text, typed)
        elif f.kind == "host":
            if text:
                term = await _term(db, f.key, text)
                if isinstance(term, tuple):
                    chosen.append(term[1])
                else:
                    typed.asks[f.key] = term
            out[f.key] = chosen[-1] if chosen else None
        elif f.kind == "many":
            if text:  # as BugSigDB writes it, or as typed: it adds values on request, and `check` warns
                values = {vocab.norm(v): v for v in await vocab.allowed(db, f.key)}
                chosen.append(values.get(vocab.norm(text), _squash(text)))
            if chosen != split_values(old.get(f.key)):
                out[f.key] = ",".join(dict.fromkeys(chosen)) or None
        elif f.kind == "region":
            ends = sorted(v for v in (form.one(f"{name}.from"), form.one(f"{name}.to")) if re.fullmatch("[1-9]", v))
            before = old.get(f.key)
            if ends != sorted({*before[:1], *before[-1:]} if before else ()):
                out[f.key] = "".join(str(i) for i in range(int(ends[0]), int(ends[-1]) + 1)) if ends else None
        else:
            text = form.one(name) if f.kind == "long" else _squash(form.one(name))
            if _squash(text) != _squash(old.get(f.key)):
                out[f.key] = text or None
    return out


async def _term(db: Any, kind: str, text: str) -> tuple[str, str] | dict[str, Any]:
    """The (ID, label) that `text` names, or a question to the curator."""
    hits = await vocab.search_terms(db, SEARCHED[kind], text, 6)
    if hits and not hits[0]["obsolete"] and (text.upper().replace("_", ":") == hits[0]["id"].upper()
                                             or vocab.norm(hits[0]["matched"] or hits[0]["label"]) == vocab.norm(text)):
        return hits[0]["id"], hits[0]["label"]
    return {"text": text, "options": await options(db, kind, text)}


async def _read_terms(db: Any, f: Field, old: dict, out: dict, chosen: list[str], text: str, typed: Typed) -> None:
    pairs = parse_conditions(old.get(f.key), old.get(f.ids))
    if chosen == [f"{i}|{label}" for i, label in pairs] and text == ("" if pairs else old.get(f.key) or ""):
        return
    known, found = dict(pairs), {}
    for value in chosen:
        term_id, _, label = value.partition("|")
        if term_id not in known:  # the label comes from the vocabulary, not from the page
            hit = await vocab.search_terms(db, SEARCHED[f.key], term_id, 1)
            if not hit or hit[0]["id"] != term_id:
                typed.asks[f.key] = {"text": label or term_id, "options": []}
                continue
            label = hit[0]["label"]
        found[term_id] = known.get(term_id, label)
    if text:
        ask = await _term(db, f.key, text)
        if isinstance(ask, tuple):
            found.setdefault(*ask)
        else:
            typed.asks[f.key] = ask
    out[f.key], out[f.ids] = ",".join(found.values()) or None, ",".join(found) or None


async def options(db: Any, kind: str, text: str) -> list[dict[str, Any]]:
    """What the picker offers for `text`: the value to post, and how to show it."""
    if kind == "taxon":
        return [{"value": f"{t['tax_id']}|", "label": t["name"], "matched": t["matched"], "note": t["rank"],
                 "n": t["n_used"], "italic": t["rank"] in templates.env.globals["ITALIC_RANKS"]}
                for t in await vocab.search_taxa(db, text, 8)]
    out: dict[str, dict[str, Any]] = {}
    for t in await vocab.search_terms(db, kind, text, 8):
        matched = t["matched"]
        if t["obsolete"] and t["replaced_by"]:  # offer what the ontology says to use now
            now = await vocab.search_terms(db, kind, t["replaced_by"], 1)
            if not now or now[0]["id"] != t["replaced_by"]:
                continue
            t, matched = now[0], t["label"]
        elif t["obsolete"] and not t["n_used"]:
            continue
        value = t["label"] if kind == "host_species" else f"{t['id']}|{t['label']}"
        out.setdefault(value, {"value": value, "label": t["label"], "matched": matched, "n": t["n_used"],
                               "note": t["id"] + (" (retired)" if t["obsolete"] else "")})
    return list(out.values())


def _lines(text: str) -> list[str]:
    """Names in a pasted list: one per line (the first column, if it is a table) or separated by commas, which no
    taxon that can be curated has in its name."""
    lines = (next((cell.strip() for cell in line.split("\t") if cell.strip()), "") for line in text.split("\n"))
    return [name.strip() for line in lines for name in line.split(",") if vocab.norm(name)]


async def read_taxa(db: Any, form: Form, n: int, typed: Typed) -> list[dict[str, Any]]:
    """The taxa of signature `n`. Fills in `typed.rows`, and `typed.unseen` if pasted names need a look."""
    entries: list[tuple[int | None, str]] = []  # (tax ID, what the curator wrote)
    for name, value in form.pairs:
        if re.fullmatch(rf"s{n}\.t(\.\d+)?", name) and value:  # a blank choice leaves the line out
            tax_id, _, written = value.partition("|")
            entries.append((int(tax_id) if re.fullmatch(r"[1-9][0-9]{0,8}", tax_id) else None, written))
    lines = _lines(form.one(f"s{n}.paste") + "\n" + form.one(f"add.s{n}.t"))
    unknown = [written for tax_id, written in entries if tax_id is None]
    matches = await vocab.match_taxa(db, unknown + lines) if unknown + lines else []
    old, new = iter(matches[:len(unknown)]), matches[len(unknown):]
    rows = [{"tax_id": tax_id, "written": written} if tax_id else _choice(next(old), None) for tax_id, written in entries]
    for m in new:
        matched = m["status"] in ("exact", "synonym")
        rows.append(_choice(m, m["candidates"][0]["tax_id"] if matched else None) if not matched or len(m["candidates"]) > 1
                    else {"tax_id": m["candidates"][0]["tax_id"],
                          "written": m["input"] if m["status"] == "synonym" else ""})
    if any("candidates" in r or r["written"] for r in rows[len(entries):]):
        typed.unseen.append(n)
    typed.rows[n] = rows
    return [{"tax_id": r["tax_id"]} if r["tax_id"] else {"tax_id": None, "name": r["written"]} for r in rows]


def _choice(match: dict[str, Any], tax_id: int | None) -> dict[str, Any]:
    """A line the curator can settle by choosing; `tax_id` is chosen until they do."""
    # a record can't hold the dump's separators; of a pasted lineage, the last name is the taxon
    levels = [p.strip() for p in re.split(r"[|;,]", match["input"]) if vocab.norm(p)]
    return {"tax_id": tax_id, "written": levels[-1] if levels else "", "candidates": match["candidates"]}


async def read_experiment(db: Any, old: dict[str, Any], form: Form) -> tuple[dict[str, Any], Typed]:
    """The experiment as the form has it. What the form does not mention stays as it is in `old`."""
    typed = Typed()
    fields = await read_fields(db, EXPERIMENT, old["fields"], form, typed)
    signatures = {s["n"]: s for s in old["signatures"]}
    for n in dict.fromkeys(int(v) for v in form.get("signature", []) if re.fullmatch("[1-9][0-9]{0,5}", v)):
        s = signatures.pop(n, {"n": n, "fields": {}, "taxa": []})
        if form.one(f"s{n}.remove"):
            continue
        about = await read_fields(db, [SOURCE, DESCRIPTION], s["fields"], form, typed, f"s{n}.")
        if direction := form.one(f"s{n}.direction"):
            about["direction"] = direction
        signatures[n] = {"n": n, "fields": about, "taxa": await read_taxa(db, form, n, typed)}
    return {"n": old["n"], "fields": fields, "signatures": [signatures[n] for n in sorted(signatures)]}, typed


async def with_lineage(db: Any, study: dict[str, Any], record: Record) -> Lineages:
    """The lineage of each taxon in the record: as it was when picked, or as NCBI has it now."""
    known = {t: path for v in study["versions"] for t, path in v["lineage"].items()} | study["lineage"]
    new = {t["tax_id"] for e in record["experiments"] for s in e["signatures"] for t in s["taxa"]} - {None, *known}
    return known | (await vocab.lineage(db, new) if new else {})


# --- what the templates call ---

def taxon_name(tax_id: int | None, lineage: Lineages) -> dict[str, Any]:
    prefix, _, name = lineage[tax_id][1].rpartition("|")[-1].partition("__") if tax_id in lineage else ("", "", "")
    rank = RANKS.get(prefix)
    return {"tax_id": tax_id, "name": name or f"NCBI taxon {tax_id}", "rank": rank,
            "italic": rank in templates.env.globals["ITALIC_RANKS"]}


def sentence(fields: dict[str, str | None], direction: str | None) -> str | None:
    """A direction, always with the names of the groups: mixing them up is the costliest mistake."""
    word = {"increased": "Higher", "decreased": "Lower"}.get(direction)
    return f"{word} in {fields.get('group1') or 'group 1'} than in {fields.get('group0') or 'group 0'}" if word else direction


def shown(key: str, value: str | None) -> str:
    """A field's value for reading."""
    if value and key == "region_16s":
        return "V" + value[0] + (f"-V{value[-1]}" if len(value) > 1 else "")
    if key == "mht":
        value = {"TRUE": "Yes", "FALSE": "No"}.get(value, value)
    return ", ".join(split_values(value))


def changes(old: Record, new: Record) -> list[dict[str, Any]]:
    """`curation.diff` for reading: [{"n": experiment or None for the paper, "e": it, "items": [...]}], where an item
    has a label and either old and new text, or `added` and `removed` taxa, or a whole experiment or signature."""
    before, after = ({e["n"]: e for e in r["experiments"]} for r in (old, new))
    out: dict[int | None, dict[str, Any]] = {}

    def add(n: int | None, item: dict[str, Any]) -> None:
        out.setdefault(n, {"n": n, "e": after.get(n) or before.get(n), "items": []})["items"].append(item)

    found = curation.diff(old, new)
    paths = {c["path"] for c in found}
    for c in found:
        parts = c["path"].split("/")
        key, n = parts[-1], int(parts[1]) if len(parts) > 1 else None
        about = f"Signature {parts[3]}" if len(parts) > 3 else ""
        if len(parts) in (2, 4):
            what = c["new"] or c["old"]
            add(n, {"label": about or f"Experiment {n}", "whole": what, "is_new": c["old"] is None,
                    "e": (after if c["old"] is None else before)[n]})
        elif key == "taxa":
            add(n, {"label": f"{about}, taxa", "added": c["added"], "removed": c["removed"]})
        elif key == "direction" or {"condition_ids": "condition", "uberon_id": "body_site"}.get(key) and \
                "/".join([*parts[:-1], {"condition_ids": "condition", "uberon_id": "body_site"}[key]]) in paths:
            continue  # directions: below. IDs: shown by the names that changed with them
        else:
            label = LABELS.get(key, key)
            add(n, {"label": f"{about}, {label[0].lower()}{label[1:]}" if about else label,
                    "old": shown(key, c["old"]), "new": shown(key, c["new"])})
    for n in before.keys() & after.keys():  # a direction also changes its meaning when a group gets another name
        a, b = ({s["n"]: sentence(e["fields"], s["fields"].get("direction")) for s in e["signatures"]}
                for e in (before[n], after[n]))
        for s in sorted(a.keys() & b.keys()):
            if a[s] != b[s]:
                add(n, {"label": f"Signature {s}, direction", "old": a[s], "new": b[s]})
    return sorted(out.values(), key=lambda g: g["n"] or 0)


def place(path: str) -> dict[str, Any]:
    """Where a finding is, for a person: {"n": experiment or None for the paper, "label"}."""
    parts = path.split("/")
    if len(parts) < 2:
        return {"n": None, "label": "Experiments" if path == "experiments" else "The paper"}
    return {"n": int(parts[1]), "label": f"Experiment {parts[1]}" + (f", signature {parts[3]}" if len(parts) > 4 else "")}


def history(study: dict[str, Any]) -> list[dict[str, Any]]:
    """Saves and events, newest first."""
    what = {"submitted": "sent it to review", "returned": "sent it back", "published": "approved and published it"}
    saves = [{"at": v["at"], "who": v["author"], "what": f"saved version {v['n']}", "comment": None} for v in study["versions"]]
    events = [{"at": e["at"], "who": e["actor"], "comment": e["comment"],
               "what": "commented" if e["from_state"] == e["to_state"] else what[e["to_state"]]} for e in study["events"]]
    return sorted(saves + events, key=lambda x: x["at"], reverse=True)


def last_reviewed(study: dict[str, Any]) -> int | None:
    """The version a reviewer last decided on, or what a correction started from."""
    decided = [e["version"] for e in study["events"] if e["from_state"] == "submitted" != e["to_state"]]
    return max([*decided, study["upstream_version"] or 0]) or None


templates.env.globals.update(
    taxon_name=taxon_name, sentence=sentence, shown=shown, STATES=STATES, PEOPLE=PEOPLE, LABELS=LABELS,
    split_values=split_values, parse_conditions=parse_conditions, place=place, history=history, curation_on=True)
templates.env.filters["when"] = lambda d: f"{d.day} {d:%B %Y, %H:%M} UTC"


def page(request: Request, name: str, who: Actor | None, status: int = 200, **ctx: Any) -> HTMLResponse:
    return render(request, f"curate/{name}", status, **{"who": who, "refusal": None, "found": {}, "asks": {}} | ctx)


def since(study: dict[str, Any], version: int, refusal: Refused | str | None) -> list[dict[str, Any]] | None:
    """What others saved while someone worked on `version`, if that is why they were refused."""
    if isinstance(refusal, Stale) and 0 < version < study["latest_version"]:
        return changes(study["versions"][version - 1]["record"], study["record"])
    return None


def grouped(findings: list[Finding], prefix: str = "") -> dict[str, list[Finding]]:
    """Findings by path, errors first, for those under `prefix`."""
    out: dict[str, list[Finding]] = {}
    for f in sorted(findings, key=lambda f: f.level):
        if f.path.startswith(prefix):
            out.setdefault(f.path.removeprefix(prefix), []).append(f)
    return out


async def allowed(db: Any) -> dict[str, list[str]]:
    lists = [f.key for f in (*PAPER, *EXPERIMENT) if f.kind in LISTS and f.key != "mht"]
    return {key: await vocab.allowed(db, key) for key in lists} | {"mht": ["TRUE", "FALSE"]}


async def found(db: Any, study_id: str) -> dict[str, Any]:
    study = await curation.get(db, study_id)
    if study is None:
        raise HTTPException(404, f"Study {study_id} is not being curated here. Start it from /curate.")
    return study


def url(study_id: str, *rest: Any) -> str:
    return "/".join(["/curate/study", quote(study_id, safe=""), *map(str, rest)])


templates.env.globals["curate_url"] = url


def can_edit(study: dict[str, Any], who: Actor) -> bool:
    return study["state"] in ("draft", "returned") and study["curator"] == who.name


# --- pages ---

@router.get("")
async def home(request: Request, next: str = ""):
    who = person(request)
    studies = await curation.queue(request.app.state.pool) if who else []
    return page(request, "home.html", who, studies=studies, next=next)


@router.post("/person")
async def choose_person(request: Request, form: Posted):
    if form.one("person") not in PEOPLE:
        raise HTTPException(400, "Choose one of the people on the page.")
    after = form.one("next")
    response = RedirectResponse(after if re.match(r"/curate(/|$)", after) else "/curate", 303)
    response.set_cookie(COOKIE, _signed(form.one("person")), httponly=True, samesite="lax", path="/curate",
                        secure=request.url.scheme == "https")
    return response


@router.get("/find")
async def find(request: Request, kind: str, q: str, who: Who):
    """What the picker in curate.js offers while someone types."""
    if kind not in (*SEARCHED, "taxon"):
        raise HTTPException(404, "No such list.")
    return JSONResponse(await options(request.app.state.pool, kind, q[:200]))


@router.get("/new")
async def new(request: Request, who: Who, paper: str = ""):
    """What we know about the paper, to look at before a draft is made."""
    db = request.app.state.pool
    wanted = papers.identify(paper)
    if wanted is None:
        return page(request, "home.html", who, 422, studies=await curation.queue(db), next="", paper=paper,
                    problem="Enter a PMID (a number, such as 12345678) or a DOI (it starts with 10.).")
    problem, cited = None, None
    if (known := await _known(db, wanted)) is None:
        try:
            cited = await papers.lookup(wanted)
            if cited is None:
                problem = "Europe PMC has no paper with this number. Check it for a typo. If it is right, the paper may be very new: type the citation below."
        except papers.Unavailable:
            problem = "The citation could not be fetched: Europe PMC does not answer. Try again in a minute, or type the citation below."
        fields = dict.fromkeys(STUDY_FIELDS) | (cited or wanted)
        known = await _known(db, fields)  # a DOI may belong to a paper we know by its PMID
    if known:
        study = await curation.get(db, known)
        upstream = None if study else (await db.fetchrow("select title, authors, journal, year from bsdb.study where study_id = $1", known))
        return page(request, "known.html", who, study_id=known, study=study, upstream=upstream)
    return await _paper_page(request, who, fields, problem=problem, open_citation=cited is None)


def _study_id(paper: dict[str, str | None]) -> str:
    """BugSigDB names a study by its PMID; without one, by its DOI with a space for what a page name can't have."""
    return paper.get("pmid") or (paper.get("doi") or "").replace("/", " ")


async def _known(db: Any, fields: dict[str, str | None]) -> str | None:
    """The ID of the study of this paper here, or in BugSigDB."""
    study_id = _study_id(fields)
    if await db.fetchval("select 1 from curation.study where study_id = $1", study_id):
        return study_id
    # private, but it is the rule `start` applies, and `start` only gives the ID inside a sentence
    return await curation._in_bugsigdb(db, study_id, {"fields": fields})


async def _paper_page(request: Request, who: Actor, fields: dict[str, str | None], study: dict[str, Any] | None = None,
                      **ctx: Any) -> HTMLResponse:
    lists = await allowed(request.app.state.pool)
    if study:
        ctx["found"] = grouped(check(study["record"] | {"fields": fields}, lists))
    return page(request, "paper.html", who, 409 if ctx.get("refusal") else 200, study=study, fields=fields, allowed=lists,
                design=DESIGN, citation=CITATION, quality=QUALITY, **ctx)


@router.post("/new")
async def start(request: Request, who: Who, form: Posted):
    db = request.app.state.pool
    fields = await read_fields(db, PAPER, dict.fromkeys(STUDY_FIELDS), form, Typed())
    refusal: Refused | str | None = None
    if form.one("do") != "restore":
        if paper := papers.identify(fields["pmid"] or fields["doi"] or ""):
            study_id = _study_id(paper)
            try:
                await curation.start(db, who, study_id, {
                    "study_id": study_id, "fields": fields | paper | {"name": study_id}, "experiments": []})
                return RedirectResponse(url(study_id), 303)
            except Refused as e:
                refusal = e
        else:
            refusal = "Give the paper's PMID or DOI, so that others can find it."
    return await _paper_page(request, who, fields, refusal=refusal)


@router.post("/correct")
async def correct(request: Request, who: Who, form: Posted):
    db, study_id = request.app.state.pool, form.one("study_id")
    try:
        await curation.start_correction(db, who, study_id)
    except Refused as e:
        return page(request, "known.html", who, 409, study_id=study_id, study=await curation.get(db, study_id),
                    upstream=None, refusal=e)
    return RedirectResponse(url(study_id), 303)


@router.get("/study/{study_id}")
async def study_page(request: Request, study_id: str, who: Who, saved: int | None = None):
    return await _study_page(request, await found(request.app.state.pool, study_id), who, saved=saved)


async def _study_page(request: Request, study: dict[str, Any], who: Actor, refusal: Refused | None = None,
                      comment: str = "", saved: int | None = None) -> HTMLResponse:
    base = last_reviewed(study) if study["state"] != "published" else None
    record = study["record"]
    return page(
        request, "study.html", who, 409 if refusal else 200, study=study, record=record, refusal=refusal,
        comment=comment, saved=saved, editable=can_edit(study, who), base=base and study["versions"][base - 1],
        base_event=next((e for e in reversed(study["events"]) if e["version"] == base and e["from_state"] == "submitted"
                         and e["to_state"] != "submitted"), None),
        changed=changes(study["versions"][base - 1]["record"], record) if base else None,
        lineage={t: p for v in study["versions"] for t, p in v["lineage"].items()},
        findings=check(record, await allowed(request.app.state.pool)), grouped=grouped,
        groups=GROUPS, where=WHERE, facts=[*METHODS, *DESIGNED, *DIVERSITY])


@router.post("/study/{study_id}")
async def act(request: Request, study_id: str, who: Who, form: Posted):
    """Submit, send back, approve or comment."""
    db, comment, seen = request.app.state.pool, form.one("comment"), form.number("last_event")
    try:
        match form.one("do"):
            case "submit":
                await curation.submit(db, who, study_id, seen, form.number("version") or 0, comment or None)
            case "return":
                await curation.return_(db, who, study_id, seen, comment)
            case "approve":
                await curation.approve(db, who, study_id, seen, comment or None)
            case "comment":
                await curation.comment(db, who, study_id, seen, comment)
            case _:
                raise HTTPException(400, "Use one of the buttons on the page.")
    except Refused as e:
        return await _study_page(request, await found(db, study_id), who, e, comment)
    return RedirectResponse(url(study_id), 303)


@router.get("/study/{study_id}/paper")
async def paper_page(request: Request, study_id: str, who: Who):
    study = await found(request.app.state.pool, study_id)
    if not can_edit(study, who):
        return RedirectResponse(url(study_id), 303)
    return await _paper_page(request, who, study["record"]["fields"], study, version=study["latest_version"])


@router.post("/study/{study_id}/paper")
async def save_paper(request: Request, study_id: str, who: Who, form: Posted):
    db = request.app.state.pool
    study = await found(db, study_id)
    fields = await read_fields(db, PAPER, study["record"]["fields"], form, Typed())
    version = form.number("version") or 0
    if form.one("do") == "restore":
        return await _paper_page(request, who, fields, study, version=version)
    try:
        await curation.save(db, who, study_id, study["record"] | {"fields": fields}, version, study["lineage"])
    except Refused as e:
        study = await found(db, study_id)
        return await _paper_page(request, who, fields, study, version=study["latest_version"], refusal=e,
                                 since=since(study, version, e))
    return RedirectResponse(url(study_id) + "?saved=0", 303)


def _next(items: list[list[dict[str, Any]]]) -> int:
    """A number none of these lists of experiments, or of signatures, ever used."""
    return max((x["n"] for xs in items for x in xs), default=0) + 1


@router.get("/study/{study_id}/experiment/{n}")
async def experiment_page(request: Request, study_id: str, n: str, who: Who, copy_of: int | None = None):
    study = await found(request.app.state.pool, study_id)
    if not can_edit(study, who):
        return RedirectResponse(url(study_id), 303)
    experiments = {str(e["n"]): e for e in study["record"]["experiments"]}
    if n == "new":
        e = {"n": 0, "fields": {}, "signatures": []}
        if source := experiments.get(str(copy_of)):  # not its results: those are what differs
            e["fields"] = {k: v for k, v in source["fields"].items() if k not in ALPHA_DIVERSITY}
        e["signatures"] = [{"n": i, "fields": {"direction": d}, "taxa": []} for i, d in enumerate(("increased", "decreased"), 1)]
    elif n not in experiments:
        raise HTTPException(404, f"Study {study_id} has no experiment {n}.")
    else:
        e = experiments[n]
    return await _experiment_page(request, study, who, n, e, Typed(), copied=copy_of if n == "new" else None)


async def _experiment_page(request: Request, study: dict[str, Any], who: Actor, n: str, e: dict[str, Any], typed: Typed,
                           version: int | None = None, **ctx: Any) -> HTMLResponse:
    db = request.app.state.pool
    record = study["record"] | {"experiments": [*(x for x in study["record"]["experiments"] if x["n"] != e["n"]), e]}
    for s in e["signatures"]:
        if s["n"] not in typed.rows:
            unknown = [t["name"] for t in s["taxa"] if t["tax_id"] is None and vocab.norm(t["name"])]
            matches = iter(await vocab.match_taxa(db, unknown) if unknown else [])
            typed.rows[s["n"]] = [
                {"tax_id": t["tax_id"], "written": ""} if t["tax_id"] else
                _choice(next(matches), None) if vocab.norm(t["name"]) else {"tax_id": None, "written": "", "candidates": []}
                for t in s["taxa"]]
    lists = await allowed(db)
    return page(
        request, "experiment.html", who, 409 if ctx.get("refusal") else 200, study=study, n=n, e=e, fields=e["fields"],
        rows=typed.rows, asks=typed.asks, version=version or study["latest_version"],
        allowed=lists, lineage=await with_lineage(db, study, record),
        twice={s["n"]: {t for t, k in Counter(t["tax_id"] for t in s["taxa"]).items() if t and k > 1} for s in e["signatures"]},
        found={} if n == "new" else grouped(check(record, lists), f"experiments/{e['n']}/"),
        groups=GROUPS, where=WHERE, methods=METHODS, designed=DESIGNED, diversity=DIVERSITY, source=SOURCE,
        description=DESCRIPTION, **ctx)


@router.post("/study/{study_id}/experiment/{n}")
async def save_experiment(request: Request, study_id: str, n: str, who: Who, form: Posted):
    db = request.app.state.pool
    study = await found(db, study_id)
    record, do = copy.deepcopy(study["record"]), form.one("do")
    version = form.number("version") or 0
    experiments = {str(e["n"]): e for e in record["experiments"]}
    ever = [v["record"]["experiments"] for v in study["versions"]]
    number = _next(ever) if n == "new" else int(n) if n in {str(e["n"]) for es in ever for e in es} else 0
    if not number:
        raise HTTPException(404, f"Study {study_id} has no experiment {n}.")
    old = experiments.get(n, {"n": number, "fields": {}, "signatures": []})
    e, typed = await read_experiment(db, old, form)
    refusal: Refused | str | None = None
    news, focus = None, ""
    if do == "add":
        used = [x["signatures"] for es in ever for x in es if x["n"] == number]
        s = _next([*used, e["signatures"]])
        e["signatures"].append({"n": s, "fields": {}, "taxa": []})
        focus = f"s{s}"
    elif do.startswith("lookup"):
        focus = f"s{do.removeprefix('lookup')}-taxa"
    elif do == "save" and typed.asks:
        refusal = "Not saved yet: choose what you mean where it is marked below, then save again."
    elif do == "save" and typed.unseen:
        refusal = "Not saved yet: look at how the names you pasted were matched, then save again."
    elif do in ("save", "remove"):
        experiments.pop(n, None)
        if do == "save":  # without the blocks for taxa that were never used
            old_ones = {s["n"] for s in old["signatures"]}
            experiments[n] = e | {"signatures": [
                s for s in e["signatures"] if s["n"] in old_ones or s["taxa"] or s["fields"].get("source") or s["fields"].get("description")]}
        record["experiments"] = sorted(experiments.values(), key=lambda x: x["n"])
        try:
            await curation.save(db, who, study_id, record, version, await with_lineage(db, study, record))
            return RedirectResponse(url(study_id) + f"?saved={number if do == 'save' else 0}", 303)
        except Refused as x:
            refusal, study = x, await found(db, study_id)
            news, version = since(study, version, x), study["latest_version"]
    return await _experiment_page(request, study, who, n, e, typed, refusal=refusal, version=version, focus=focus, since=news)
