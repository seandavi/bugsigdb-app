import httpx
import pytest

from bugsigdb_app import load
from bugsigdb_app.load import (
    build_bsdb,
    closure,
    content_hash,
    drop_duplicate_ids,
    parse_bsdb_id,
    parse_conditions,
    parse_names_without_id,
    parse_taxa,
    read_csv,
)

IDS = "1783272|201174|1760;1783272|201174|1761"
NAMES = "k__Bacillati|p__Actinomycetota|c__Actinomycetes,k__Bacillati|p__Actinomycetota|c__Other"


def row(bsdb_id, ids=IDS, names=NAMES, **kw):
    base = {"BSDB ID": bsdb_id, "NCBI Taxonomy IDs": ids, "MetaPhlAn taxon names": names,
            "Study": "Study 1", "PMID": "1", "DOI": "", "URL": "NA", "Title": "t", "Authors list": "A",
            "Journal": "J", "Year": "2020", "Keywords": "NA", "Study design": "case-control",
            "Experiment": "Experiment 1", "Host species": "Homo sapiens", "Body site": "Feces",
            "Condition": "IBD", "EFO ID": "EFO:1", "Abundance in Group 1": "increased",
            "Signature page name": "Signature 1", "State": "NA"}
    base.update(kw)
    return {**{k: "" for k in HEADERS}, **base}


HEADERS = ["Location of subjects", "UBERON ID", "Group 0 name", "Group 1 name", "Group 1 definition",
           "Group 0 sample size", "Group 1 sample size", "Antibiotics exclusion", "Sequencing type",
           "16S variable region", "Sequencing platform", "Data transformation", "Statistical test",
           "Significance threshold", "MHT correction", "LDA Score above", "Matched on",
           "Confounders controlled for", "Pielou", "Shannon", "Chao1", "Simpson", "Inverse Simpson",
           "Richness", "Source", "Description", "Curated date", "Curator", "Revision editor", "Reviewer"]


def test_parse_taxa_aligns_ids_names_and_ranks():
    paths = parse_taxa(IDS, NAMES)
    assert paths[0] == [(1783272, "Bacillati", "kingdom"), (201174, "Actinomycetota", "phylum"),
                        (1760, "Actinomycetes", "class")]
    assert paths[1][-1] == (1761, "Other", "class")
    assert parse_taxa("NA", "NA") == []


@pytest.mark.parametrize("ids, names, found", [
    ("NA", "NA", []), (IDS, NAMES, []), ("2|1239;;", "d__Bacteria|p__Bacillota,odd,", ["odd", ""]), ("NA", "a,b", ["a", "b"])])
def test_names_without_an_id_are_kept(ids, names, found):
    assert parse_names_without_id(ids, names) == found


def test_parse_bsdb_id():
    assert parse_bsdb_id("bsdb:11/1/2") == ("11", 1, 2)
    assert parse_bsdb_id("bsdb:19533811/2/NA") == ("19533811", 2, None)
    assert parse_bsdb_id("bsdb:10.31083 CEOG44510/1/1") == ("10.31083 CEOG44510", 1, 1)


def test_parse_conditions_keeps_comma_space_inside_names():
    assert parse_conditions("Hepatitis, Alcoholic", "MONDO:1") == [("MONDO:1", "Hepatitis, Alcoholic")]
    assert parse_conditions("A,B", "EFO:1,EFO:2") == [("EFO:1", "A"), ("EFO:2", "B")]
    assert parse_conditions("A, b,C", "EFO:1,EFO:2") == [("EFO:1", "A, b"), ("EFO:2", "C")]
    assert parse_conditions("A,B,C", "EFO:1,EFO:2") == [("EFO:1", ""), ("EFO:2", "")]
    assert parse_conditions("A", "NA") == []


def test_build_bsdb_normalizes_rows():
    t = build_bsdb([
        row("bsdb:1/1/1"),
        row("bsdb:1/1/2", ids="1783272|201174|1760", names="k__Bacillati|p__Actinomycetota|c__Actinomycetes",
            **{"Signature page name": "Signature 2", "Abundance in Group 1": "decreased"}),
        row("bsdb:1/2/NA", ids="NA", names="NA", Experiment="Experiment 2", Condition="Wrong", **{"EFO ID": "EFO:1"}),
    ])
    assert len(t["study"]) == 1 and len(t["experiment"]) == 2 and len(t["signature"]) == 2
    assert t["signature_taxon"] == [("bsdb:1/1/1", 1760, 1), ("bsdb:1/1/1", 1761, 1), ("bsdb:1/1/2", 1760, 1)]
    assert {x[0]: x[3] for x in t["taxon"]} == {1783272: None, 201174: 1783272, 1760: 201174, 1761: 201174}
    assert t["condition"] == [("EFO:1", "IBD")]  # most common name wins over "Wrong"
    assert t["experiment_condition"] == [("1", 1, "EFO:1"), ("1", 2, "EFO:1")]
    study = t["study"][0]
    assert study[0] == "1" and study[3] is None and study[4] is None  # DOI "" and URL "NA" -> NULL


def test_closure_includes_self_and_all_ancestors():
    taxa = [(1, "a", "kingdom", None), (2, "b", "phylum", 1), (3, "c", "class", 2)]
    assert sorted(closure(taxa)) == [(1, 1, 0), (2, 1, 1), (2, 2, 0), (3, 1, 2), (3, 2, 1), (3, 3, 0)]


def test_drop_duplicate_ids_keeps_the_fuller_row():
    blank, full, other = row("bsdb:1/1/1", ids="NA", names="NA"), row("bsdb:1/1/1"), row("bsdb:1/1/2")
    assert drop_duplicate_ids([blank, other, full]) == [full, other]
    assert drop_duplicate_ids([full, blank]) == [full]


UNRESOLVED = {"ids": "2|1239;", "names": "d__Bacteria|p__Bacillota,odd"}


@pytest.mark.parametrize("changes, changed", [
    ({"Curation method": "Manual", "Reviewer": "Someone", "Review state": "Reviewed", "Curator": "X"}, False),
    ({"NCBI Taxonomy IDs": ";1239", "MetaPhlAn taxon names": "odd,p__Bacillota"}, False),  # lineage and order
    ({"MetaPhlAn taxon names": "d__Bacteria|p__Bacillota,d__Bacteria|odd"}, False),  # also of a taxon without an ID
    ({"Quality control tag": "Retracted paper"}, True),
    ({"Title": "Other"}, True),
    ({"Abundance in Group 1": "decreased"}, True),
    ({"NCBI Taxonomy IDs": "2|1240;", "MetaPhlAn taxon names": "d__Bacteria|p__Other,odd"}, True),
    ({"NCBI Taxonomy IDs": "2|1239;", "MetaPhlAn taxon names": "d__Bacteria|p__Bacillota,odder"}, True),
    ({"A new column": "x"}, True),
])
def test_content_hash_ignores_provenance_and_lineage(changes, changed):
    old = row("bsdb:1/1/1", **UNRESOLVED)
    assert (content_hash([old | changes]) != content_hash([old])) == changed


def test_content_hash_of_names_without_ids():
    a, b = row("bsdb:1/1/1", ids="NA", names="d__Bacteria|odd,other"), row("bsdb:1/1/1", ids="NA", names="other,odd")
    assert content_hash([a]) == content_hash([b]) != content_hash([row("bsdb:1/1/1", ids="NA", names="NA")])
    built = build_bsdb([a])
    assert built["signature_taxon"] == []
    assert built["signature_name"] == [("bsdb:1/1/1", "d__Bacteria|odd"), ("bsdb:1/1/1", "other")]


def test_content_hash_of_several_rows():
    a, b = row("bsdb:1/1/1"), row("bsdb:1/1/2")
    assert content_hash([a, b]) == content_hash([b, a]) != content_hash([a])


def test_read_csv_keeps_a_line_of_a_field_that_starts_with_a_hash():
    text = '# BugSigDB 2026, License: CC BY 4.0\nBSDB ID,Antibiotics exclusion\nbsdb:1/1/1,"none\n#0 days\n"\n'
    assert read_csv(text) == [{"BSDB ID": "bsdb:1/1/1", "Antibiotics exclusion": "none\n#0 days\n"}]


async def test_fetch_tries_again_when_the_connection_drops(monkeypatch):
    async def no_wait(_):
        pass
    monkeypatch.setattr(load.asyncio, "sleep", no_wait)

    def server(drops: int) -> httpx.AsyncClient:
        def answer(request):
            nonlocal drops
            drops -= 1
            if drops >= 0:
                raise httpx.RemoteProtocolError("peer closed connection")
            return httpx.Response(200, text="data")
        return httpx.AsyncClient(transport=httpx.MockTransport(answer))

    assert await load.fetch(server(2), "https://example.org/x.csv") == "data"
    with pytest.raises(httpx.RemoteProtocolError):
        await load.fetch(server(3), "https://example.org/x.csv")
