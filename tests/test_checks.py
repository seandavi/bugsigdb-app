import json
import os

import asyncpg
import pytest

from bugsigdb_app.checks import check, split_values
from bugsigdb_app.records import EXPERIMENT_FIELDS, STUDY_FIELDS, from_rows


def good() -> dict:
    """A record with nothing to complain about."""
    return {
        "study_id": "1", "fields": dict.fromkeys(STUDY_FIELDS) | {
            "pmid": "1", "doi": "10.1/x", "title": "T", "authors": "A", "journal": "J", "year": "2026",
            "design": "cross-sectional observational, not case-control"},
        "experiments": [{"n": 1, "fields": dict.fromkeys(EXPERIMENT_FIELDS) | {
            "host_species": "Homo sapiens", "body_site": "Feces", "uberon_id": "UBERON:0001988",
            "condition": "Hepatitis, Alcoholic", "condition_ids": "MONDO:1", "group0": "Controls", "group1": "Cases",
            "group1_definition": "Diagnosed", "n0": "10", "n1": "12", "sequencing_type": "16S", "region_16s": "34",
            "platform": "Illumina", "test": "LEfSe", "lda": "2", "threshold": "0.05", "mht": "FALSE"},
            "signatures": [{"n": 1, "fields": {"direction": "increased", "source": "Table 1"},
                            "taxa": [{"tax_id": 853}]}]}]}


def test_a_complete_record_has_no_findings():
    assert check(good(), {"design": ["cross-sectional observational, not case-control"], "test": ["LEfSe"]}) == []


@pytest.mark.parametrize("where, changes, level, path", [
    ("study", {"title": None}, "error", "title"),
    ("study", {"title": "NA"}, "error", "title"),
    ("study", {"title": "  "}, "error", "title"),
    ("study", {"design": None}, "error", "design"),
    ("study", {"pmid": "0123"}, "error", "pmid"),
    ("study", {"pmid": "2"}, "warning", "pmid"),
    ("study", {"pmid": None, "doi": None}, "error", "doi"),
    ("study", {"doi": "https://doi.org/10.1/x"}, "warning", "doi"),
    ("study", {"year": "26"}, "error", "year"),
    ("experiment", {"condition_ids": "MONDO:1,MONDO:2"}, "error", "experiments/1/condition"),
    ("experiment", {"condition_ids": "NA"}, "error", "experiments/1/condition"),
    ("experiment", {"condition": "A,B", "condition_ids": "MONDO:1,NA"}, "error", "experiments/1/condition"),
    ("experiment", {"condition": "NA"}, "warning", "experiments/1/condition"),
    ("experiment", {"uberon_id": None}, "error", "experiments/1/body_site"),
    ("experiment", {"uberon_id": "NA"}, "error", "experiments/1/body_site"),
    ("experiment", {"condition": None}, "warning", "experiments/1/condition"),
    ("experiment", {"group0": None}, "error", "experiments/1/group0"),
    ("experiment", {"group0": "Cases"}, "error", "experiments/1/group1"),
    ("experiment", {"n0": "20.5"}, "error", "experiments/1/n0"),
    ("experiment", {"n1": None}, "warning", "experiments/1/n1"),
    ("experiment", {"threshold": "10"}, "error", "experiments/1/threshold"),
    ("experiment", {"threshold": "nan"}, "error", "experiments/1/threshold"),
    ("experiment", {"lda": "0.05"}, "warning", "experiments/1/lda"),
    ("experiment", {"lda": None}, "warning", "experiments/1/lda"),
    ("experiment", {"test": "DESeq2"}, "warning", "experiments/1/lda"),
    ("experiment", {"mht": "TRUE"}, "warning", "experiments/1/mht"),
    ("experiment", {"mht": "yes"}, "error", "experiments/1/mht"),
    ("experiment", {"shannon": "up"}, "error", "experiments/1/shannon"),
    ("experiment", {"sequencing_type": "WMS"}, "warning", "experiments/1/region_16s"),
    ("experiment", {"platform": "Abacus"}, "warning", "experiments/1/platform"),
    ("signature", {"direction": None}, "error", "experiments/1/signatures/1/direction"),
    ("signature", {"direction": "up"}, "error", "experiments/1/signatures/1/direction"),
    ("signature", {"source": None}, "error", "experiments/1/signatures/1/source"),
    ("signature", {"source": "NA"}, "error", "experiments/1/signatures/1/source"),
])
def test_one_problem_gives_one_finding(where, changes, level, path):
    record = good()
    e = record["experiments"][0]
    {"study": record, "experiment": e, "signature": e["signatures"][0]}[where]["fields"].update(changes)
    assert [(f.level, f.path) for f in check(record, {"platform": ["Illumina"]})] == [(level, path)]


def test_structure_and_taxa():
    record = good()
    signatures = record["experiments"][0]["signatures"]
    signatures[0]["taxa"] = [{"tax_id": 853}, {"tax_id": 853}, {"tax_id": None, "name": "odd"}]
    signatures.append({"n": 4, "fields": {"direction": "decreased", "source": "Table 1"}, "taxa": [{"tax_id": 853}]})
    signatures.append({"n": 5, "fields": {"direction": "decreased", "source": "Table 1"},
                       "taxa": [{"tax_id": None, "name": "odd"}]})
    assert [(f.level, f.path) for f in check(record)] == [
        ("warning", "experiments/1/signatures/1/taxa"), ("warning", "experiments/1/signatures/1/taxa"),
        ("warning", "experiments/1/signatures/5/taxa"), ("error", "experiments/1/signatures/5/taxa"),
        ("warning", "experiments/1/signatures"), ("warning", "experiments/1/signatures")]
    assert [f.message for f in check(record, lineage={853: ("2|853", "d__Bacteria|s__Some species")}) if f.level == "warning"] == [
        "Some taxa have no NCBI ID.", "Listed more than once: Some species. Readers see it once, with a note.",
        "Some taxa have no NCBI ID.",
        "Both increased and decreased in this experiment: Some species (signatures 1 and 4).",
        "Signatures 4 and 5 have the same source (Table 1) and the same direction (decreased). Is that right?"]
    assert "NCBI taxon 853 (signatures 1 and 4)" in check(record)[-2].message
    record["experiments"][0]["signatures"] = []
    assert [(f.level, f.path) for f in check(record)] == [("warning", "experiments/1/signatures")]
    assert [(f.level, f.path) for f in check(record | {"experiments": []})] == [("error", "experiments")]


def test_a_name_without_an_id_must_be_kept_on_purpose():
    record = good()
    taxa = record["experiments"][0]["signatures"][0]["taxa"]
    taxa.append({"tax_id": None, "name": "odd", "undecided": True})
    (f,) = check(record)
    assert (f.level, f.path) == ("error", "experiments/1/signatures/1/taxa")
    assert "1 pasted name is not decided yet" in f.message
    taxa.append({"tax_id": None, "name": "from BugSigDB"})
    assert [f.level for f in check(record)] == ["error", "warning"]
    del taxa[1]["undecided"]
    assert [f.level for f in check(record)] == ["warning"]


def test_split_values_keeps_comma_space():
    assert split_values("cross-sectional observational, not case-control,meta-analysis") == [
        "cross-sectional observational, not case-control", "meta-analysis"]
    assert split_values(None) == []


@pytest.mark.skipif("DATABASE_URL" not in os.environ, reason="needs a loaded database: run `just test`")
async def test_errors_are_rare_in_bugsigdb():
    """A rule that calls much of the reviewed data wrong is a wrong rule. 6.7% of studies on 2026-12-24."""
    conn = await asyncpg.connect(os.environ["DATABASE_URL"])
    try:
        rows = await conn.fetch("select row from bsdb.source_row order by ord")
    finally:
        await conn.close()
    records = from_rows(json.loads(r["row"]) for r in rows).values()
    assert sum(any(f.level == "error" for f in check(r)) for r in records) < 0.1 * len(records)
