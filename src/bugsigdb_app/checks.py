"""What is wrong, or looks wrong, with a study record. The rules come from BugSigDB's public help pages
(https://bugsigdb.org/Help:Contents) and from what its reviewed data looks like.

An error keeps a study from being submitted; a warning asks the curator to look again.
"""

import re
from collections import Counter
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from typing import Any, Literal

from bugsigdb_app.load import na, parse_conditions
from bugsigdb_app.records import Lineages, without_na

ALPHA_DIVERSITY = ("pielou", "shannon", "chao1", "simpson", "inverse_simpson", "richness")
FIXED = {"direction": ("increased", "decreased"), "mht": ("TRUE", "FALSE")} | dict.fromkeys(
    ALPHA_DIVERSITY, ("increased", "decreased", "unchanged"))


@dataclass(frozen=True)
class Finding:
    level: Literal["error", "warning"]
    path: str  # "title", "experiments/2/condition", "experiments/2/signatures/1/taxa": numbers are `n`, not positions
    message: str


def split_values(text: str | None) -> list[str]:
    """Values of a multi-value field: joined by ',', while ', ' is part of a value."""
    return re.split(r",(?!\s)", text) if text else []


def is_number(text: str, low: float, high: float) -> bool:
    try:
        return low < float(text) <= high
    except ValueError:
        return False


def check(record: dict[str, Any], allowed: Mapping[str, Collection[str]] | None = None,
          lineage: Lineages | None = None) -> list[Finding]:
    """`allowed` maps field names, as in the record, to their known values; an unknown one is a warning, since
    BugSigDB adds values on request. `lineage` has the names of the taxa."""
    record = without_na(record)
    found: list[Finding] = []

    def error(path: str, message: str) -> None:
        found.append(Finding("error", path, message))

    def warn(path: str, message: str) -> None:
        found.append(Finding("warning", path, message))

    def named(tax_ids: list[int], notes: Mapping[int, str]) -> str:
        names = [((lineage or {}).get(t, ("", f"NCBI taxon {t}"))[1].split("|")[-1].split("__", 1)[-1] + notes[t])
                 for t in tax_ids[:5]]
        return ", ".join(names) + (f" and {len(tax_ids) - 5} more" if len(tax_ids) > 5 else "")

    def values(path: str, f: dict[str, str | None]) -> None:
        for key, value in f.items():
            if value and key in FIXED:
                if value not in FIXED[key]:
                    error(path + key, f"Must be one of: {', '.join(FIXED[key])}.")
            elif allowed and key in allowed:
                for v in split_values(value):
                    if v not in allowed[key]:
                        warn(path + key, f"'{v}' is not a value BugSigDB uses here.")

    f = record["fields"]
    values("", f)
    if not f.get("title"):
        error("title", "The title is missing.")
    if not f.get("design"):
        error("design", "The study design is missing.")
    if f.get("pmid") and not re.fullmatch(r"[1-9]\d*", f["pmid"]):
        error("pmid", "A PMID is a number without leading zeros.")
    elif f.get("pmid") and f["pmid"] != record["study_id"]:
        warn("pmid", "A study with a PMID should have it as its study ID.")
    if not (f.get("pmid") or f.get("doi") or f.get("url")):
        error("doi", "Without a PMID, DOI or URL nobody can find the paper.")
    if f.get("doi") and not f["doi"].startswith("10."):
        warn("doi", "Give the bare DOI, starting with 10., not a link.")
    if f.get("year") and not re.fullmatch(r"\d{4}", f["year"]):
        error("year", "The year must have four digits.")
    for key in ("authors", "journal", "year"):
        if not f.get(key):
            warn(key, f"The {key} {'are' if key == 'authors' else 'is'} missing.")
    if not record["experiments"]:
        error("experiments", "A study needs at least one experiment.")
    for e in record["experiments"]:
        path = f"experiments/{e['n']}/"
        values(path, e["fields"])
        _experiment(path, e["fields"], error, warn)
        if not e["signatures"]:
            warn(f"{path}signatures", "This experiment has no signatures.")
        directions: dict[int, dict[str | None, int]] = {}  # tax ID -> direction -> signature
        lists: dict[tuple[str, str], list[int]] = {}  # source and direction -> signatures
        for s in e["signatures"]:
            path_s = f"{path}signatures/{s['n']}/"
            values(path_s, s["fields"])
            if not s["fields"].get("direction"):
                error(f"{path_s}direction", "Say whether these taxa are increased or decreased in group 1.")
            if not s["fields"].get("source"):
                error(f"{path_s}source", "Say which table or figure of the paper this comes from.")
            ids = Counter(t["tax_id"] for t in s["taxa"])
            unknown = ids.pop(None, 0)
            if undecided := sum(bool(t.get("undecided")) for t in s["taxa"]):
                error(f"{path_s}taxa", f"{undecided} pasted name{'s are' if undecided > 1 else ' is'} not decided yet: "
                      "choose the taxon, keep the name without an ID, or leave it out.")
            if unknown > undecided:
                warn(f"{path_s}taxa", "Some taxa have no NCBI ID.")
            if not ids:
                error(f"{path_s}taxa", "A signature needs at least one taxon with an NCBI ID.")
            if twice := [t for t, n in ids.items() if n > 1]:
                warn(f"{path_s}taxa", f"Listed more than once: {named(twice, dict.fromkeys(twice, ''))}. "
                     "Readers see it once, with a note.")
            for tax_id in ids:
                directions.setdefault(tax_id, {})[s["fields"].get("direction")] = s["n"]
            if s["fields"].get("source") and s["fields"].get("direction"):
                lists.setdefault((s["fields"]["source"], s["fields"]["direction"]), []).append(s["n"])
        both = {t: f" (signatures {d['increased']} and {d['decreased']})" for t, d in directions.items()
                if {"increased", "decreased"} <= d.keys()}
        if both:
            warn(f"{path}signatures", f"Both increased and decreased in this experiment: {named(list(both), both)}.")
        for (source, direction), ns in lists.items():
            if len(ns) > 1:
                warn(f"{path}signatures", f"Signatures {' and '.join(map(str, ns))} have the same source ({source}) and the "
                     f"same direction ({direction}). Is that right?")
    return found


def _experiment(path: str, f: dict[str, str | None], error, warn) -> None:
    if not f.get("host_species"):
        error(f"{path}host_species", "The host species is missing; 'Not specified' is allowed.")
    for key, ids, what in (("condition", "condition_ids", "condition"), ("body_site", "uberon_id", "body site")):
        pairs = parse_conditions(f.get(key), f.get(ids))
        if not f.get(key):
            warn(path + key, f"The {what} is missing.")
        elif not pairs or not all(na(i) and na(name) for i, name in pairs):
            error(path + key, f"Each {what} needs its ontology ID.")
    for key, n, what in (("group0", "n0", "group 0 (the reference)"), ("group1", "n1", "group 1 (the cases)")):
        if not f.get(key):
            error(path + key, f"The name of {what} is missing.")
        if not f.get(n):
            warn(path + n, f"The size of {what} is missing.")
        elif not re.fullmatch(r"[1-9]\d*", f[n]):
            error(path + n, "A sample size is a whole number above 0.")
    if f.get("group0") and f.get("group0") == f.get("group1"):
        error(f"{path}group1", "Both groups have the same name.")
    if not f.get("group1_definition"):
        warn(f"{path}group1_definition", "Say what puts a subject in group 1.")
    for key, what in (("sequencing_type", "sequencing type"), ("platform", "sequencing platform"),
                      ("test", "statistical test"), ("mht", "correction for multiple testing")):
        if not f.get(key):
            warn(path + key, f"The {what} is missing.")
    if f.get("sequencing_type") == "16S" and not f.get("region_16s"):
        warn(f"{path}region_16s", "Which variable region of 16S was sequenced?")
    if f.get("region_16s") and f.get("sequencing_type") != "16S":
        warn(f"{path}region_16s", "A variable region only applies to 16S sequencing.")
    if not f.get("threshold"):
        warn(f"{path}threshold", "The significance threshold is missing.")
    elif not is_number(f["threshold"], 0, 1):
        error(f"{path}threshold", "A significance threshold is a number between 0 and 1.")
    tests = split_values(f.get("test"))
    if f.get("lda"):
        if not is_number(f["lda"], 0, 100):
            error(f"{path}lda", "The LDA score threshold must be a number above 0.")
        elif float(f["lda"]) < 1:
            warn(f"{path}lda", "LDA score thresholds are usually 2 or more. Is this a p-value?")
        if not {"LEfSe", "Linear Discriminant Analysis"} & set(tests):
            warn(f"{path}lda", "An LDA score threshold goes with LEfSe, which is not among the tests.")
    elif "LEfSe" in tests:
        warn(f"{path}lda", "Which LDA score threshold was used with LEfSe?")
    if tests == ["LEfSe"] and f.get("mht") == "TRUE":
        warn(f"{path}mht", "LEfSe does not correct for multiple testing. Did the authors do it themselves?")
