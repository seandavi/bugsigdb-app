"""The fields of the curation forms, and reading a posted form onto a record. No HTTP and no templates.

A form holds one part of a study: its paper, or one experiment with its signatures. In it, a text field has the name
of the record's field, and a picker has a ticked box for each value plus `add.<name>`, what is being typed. Names of
signature 2 start with `s2.`. `read_fields` and `read_experiment` change only what the person changed.
"""

import re
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import parse_qsl

from bugsigdb_app import vocab
from bugsigdb_app.checks import ALPHA_DIVERSITY, split_values
from bugsigdb_app.load import parse_conditions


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


def _squash(text: str | None) -> str:
    return " ".join((text or "").split())


@dataclass
class Typed:
    """What a form says that a record can't hold yet, by the path `checks` would use."""
    asks: dict[str, dict[str, Any]] = field(default_factory=dict)  # "condition" -> {"text", "options"}: which one?
    # signature number -> its taxa as {"tax_id", "written"}, with "candidates" where the curator can choose
    rows: dict[int, list[dict[str, Any]]] = field(default_factory=dict)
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
                 "n": t["n_used"]}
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
    out = [{"tax_id": tax_id, "written": written} if tax_id else _choice(next(old), None) for tax_id, written in entries]
    for m in new:
        matched = m["status"] in ("exact", "synonym")
        if matched and len(m["candidates"]) == 1:
            out.append({"tax_id": m["candidates"][0]["tax_id"], "written": m["input"] if m["status"] == "synonym" else ""})
        else:
            out.append(_choice(m, m["candidates"][0]["tax_id"] if matched else None))
    if any("candidates" in r or r["written"] for r in out[len(entries):]):
        typed.unseen.append(n)
    typed.rows[n] = out
    return [{"tax_id": r["tax_id"]} if r["tax_id"] else {"tax_id": None, "name": r["written"]} for r in out]


def _choice(match: dict[str, Any], tax_id: int | None) -> dict[str, Any]:
    """A line the curator can settle by choosing; `tax_id` is chosen until they do."""
    # a record can't hold the dump's separators; of a pasted lineage, the last name is the taxon
    levels = [p.strip() for p in re.split(r"[|;,]", match["input"]) if vocab.norm(p)]
    return {"tax_id": tax_id, "written": levels[-1] if levels else "", "candidates": match["candidates"]}


async def rows(db: Any, taxa: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The taxa of a saved signature as `Typed.rows` has them: a name without an ID is still a question."""
    names = iter(await vocab.match_taxa(db, [t["name"] for t in taxa if t["tax_id"] is None]))
    return [{"tax_id": t["tax_id"], "written": ""} if t["tax_id"] else _choice(next(names), None) for t in taxa]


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
