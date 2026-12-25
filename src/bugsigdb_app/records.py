"""Curated study records, and their exact correspondence with rows of BugSigDB's full_dump.csv.

A record is one study as a nested document, the shape people edit and the unit that is versioned:

    {"study_id": "41645116", "fields": {...},
     "experiments": [{"n": 1, "fields": {...},
                      "signatures": [{"n": 1, "fields": {...}, "taxa": [{"tax_id": 853}, ...]}]}]}

`from_rows` and `to_rows` are inverses, so the CSV export and publishing (which feeds a record's
rows to the same loader as the public dump) share one path. Field values stay the dump's own text;
checking them is `checks`' job, not this module's. Blank is None.
"""

from collections.abc import Iterable, Mapping
from typing import Any

from bugsigdb_app.load import EXPERIMENT_COLS, SIGNATURE_COLS, STUDY_COLS, na, parse_bsdb_id

Record = dict[str, Any]
Row = dict[str, str]
Lineages = Mapping[int, tuple[str, str]]  # tax_id -> ("2|1783272|...", "d__Bacteria|k__Bacillati|...")

STUDY_FIELDS = STUDY_COLS | {
    "curation_method": "Curation method", "curation_protocol": "Curation protocol",
    "submitted_by": "submittedBy", "submission_date": "submissionDate",
    "review_state": "Review state", "quality_control": "Quality control tag",
}
# "Experiment 3" and "Signature 2" are the numbers in the ID, never edited
EXPERIMENT_FIELDS = {k: v for k, v in EXPERIMENT_COLS.items() if k != "name"} | {"condition_ids": "EFO ID"}
SIGNATURE_FIELDS = {k: v for k, v in SIGNATURE_COLS.items() if k != "name"}

HEADER = [
    "BSDB ID", "Study", "Study design", "PMID", "DOI", "URL", "Authors list", "Title", "Journal", "Year",
    "Keywords", "Curation method", "Curation protocol", "submittedBy", "submissionDate", "Review state",
    "Quality control tag", "Experiment", "Location of subjects", "Host species", "Body site", "UBERON ID",
    "Condition", "EFO ID", "Group 0 name", "Group 1 name", "Group 1 definition", "Group 0 sample size",
    "Group 1 sample size", "Antibiotics exclusion", "Sequencing type", "16S variable region",
    "Sequencing platform", "Data transformation", "Statistical test", "Significance threshold",
    "MHT correction", "LDA Score above", "Matched on", "Confounders controlled for", "Pielou", "Shannon",
    "Chao1", "Simpson", "Inverse Simpson", "Richness", "Signature page name", "Source", "Curated date",
    "Curator", "Revision editor", "Description", "Abundance in Group 1", "MetaPhlAn taxon names",
    "NCBI Taxonomy IDs", "State", "Reviewer",
]


def lineages(rows: Iterable[Row]) -> dict[int, tuple[str, str]]:
    """Each taxon's ID path and name path as the dump writes them (every taxon has exactly one)."""
    out = {}
    for r in rows:
        if na(r["NCBI Taxonomy IDs"]) is None:
            continue
        for ids, names in zip(r["NCBI Taxonomy IDs"].split(";"), r["MetaPhlAn taxon names"].split(","), strict=True):
            if ids:
                out[int(ids.rsplit("|", 1)[-1])] = (ids, names)
    return out


def _taxa(row: Row) -> list[dict[str, Any]]:
    if na(row["NCBI Taxonomy IDs"]) is None:
        return []
    pairs = zip(row["NCBI Taxonomy IDs"].split(";"), row["MetaPhlAn taxon names"].split(","), strict=True)
    # a taxon the wiki could not resolve has an empty ID path: keep whatever name it has
    return [{"tax_id": int(ids.rsplit("|", 1)[-1])} if ids else {"tax_id": None, "name": names} for ids, names in pairs]


def _fields(row: Row, columns: dict[str, str]) -> dict[str, str | None]:
    return {key: na(row[column]) for key, column in columns.items()}


def from_rows(rows: Iterable[Row]) -> dict[str, Record]:
    """Records by study ID. IDs must not repeat (see load.drop_duplicate_ids)."""
    records: dict[str, Record] = {}
    experiments: dict[tuple[str, int], dict[str, Any]] = {}
    for r in rows:
        study_id, n, signature_n = parse_bsdb_id(r["BSDB ID"])
        if study_id not in records:
            records[study_id] = {"study_id": study_id, "fields": _fields(r, STUDY_FIELDS), "experiments": []}
        if (study_id, n) not in experiments:
            experiments[study_id, n] = {"n": n, "fields": _fields(r, EXPERIMENT_FIELDS), "signatures": []}
            records[study_id]["experiments"].append(experiments[study_id, n])
        if signature_n is not None:
            experiments[study_id, n]["signatures"].append(
                {"n": signature_n, "fields": _fields(r, SIGNATURE_FIELDS), "taxa": _taxa(r)})
    return records


def to_rows(record: Record, lineage: Lineages) -> list[Row]:
    """The record as full_dump rows: one per signature, or one for an experiment that has none."""
    rows = []
    for e in record["experiments"]:
        for s in e["signatures"] or [None]:
            row = dict.fromkeys(HEADER, "NA")
            row["BSDB ID"] = f"bsdb:{record['study_id']}/{e['n']}/{s['n'] if s else 'NA'}"
            row["Experiment"] = f"Experiment {e['n']}"
            parts = [(STUDY_FIELDS, record["fields"]), (EXPERIMENT_FIELDS, e["fields"])]
            if s:
                row["Signature page name"] = f"Signature {s['n']}"
                parts.append((SIGNATURE_FIELDS, s["fields"]))
                if s["taxa"]:
                    paths = [lineage[t["tax_id"]] if t["tax_id"] else ("", t["name"]) for t in s["taxa"]]
                    row["NCBI Taxonomy IDs"] = ";".join(ids for ids, _ in paths)
                    row["MetaPhlAn taxon names"] = ",".join(names for _, names in paths)
            for columns, values in parts:
                row |= {columns[k]: v for k, v in values.items() if v is not None}
            rows.append(row)
    return rows
