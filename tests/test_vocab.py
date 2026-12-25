"""The vocabulary load and its queries, on a tiny taxdump and tiny ontologies loaded into a throwaway database.

Needs the `vocab` dependency group and a Postgres server (`just test`); nothing large is downloaded.
"""

import asyncio
import os
import sqlite3
from urllib.parse import urlsplit

import asyncpg
import pytest

from bugsigdb_app import vocab

pytestmark = pytest.mark.skipif("DATABASE_URL" not in os.environ, reason="needs Postgres: run `just test`")
pytest.importorskip("metacurator", reason="needs the vocab dependency group")

TEST_DB = "bsdb_vocab_test"

# (tax_id, parent, rank, scientific name, *(class, other name))
TAXA = [
    (1, 1, "no rank", "root"),
    (131567, 1, "cellular root", "cellular organisms"),
    (2, 131567, "domain", "Bacteria"),
    (1239, 2, "phylum", "Bacillota", ("synonym", "Firmicutes")),
    (1386, 1239, "genus", "Bacillus"),
    (1496, 1239, "species", "Clostridioides difficile",
     ("synonym", "Clostridium difficile (Hall and O'Toole 1935) Prevot 1938 (Approved Lists 1980)"),
     ("includes", "Clostridium sp. HMSC19D05")),
    (216851, 1239, "genus", "Faecalibacterium"),
    (853, 216851, "species", "Faecalibacterium prausnitzii"),
    (2759, 131567, "domain", "Eukaryota"),
    (55087, 2759, "genus", "Bacillus"),
    (9604, 2759, "family", "Hominidae"),
    (207598, 9604, "subfamily", "Homininae"),
    (9606, 207598, "species", "Homo sapiens", ("genbank common name", "human")),
]
MERGED = [(999, 853)]


def write_taxdump(folder):
    def write(name, rows):
        (folder / name).write_text("".join("\t|\t".join(map(str, r)) + "\t|\n" for r in rows))

    write("nodes.dmp", [(t, p, rank) for t, p, rank, *_ in TAXA])
    write("names.dmp", [(t, n, "", c) for t, _, _, name, *others in TAXA
                        for c, n in [("scientific name", name), *others]])
    write("merged.dmp", MERGED)


def write_ontology(path, statements):
    db = sqlite3.connect(path)
    db.execute("create table statements (subject text, predicate text, object text, value text)")
    db.execute("create table edge (subject text, predicate text, object text)")
    db.executemany("insert into statements values (?, ?, null, ?)", statements)
    db.commit()
    db.close()


ONTOLOGIES = {
    "efo": [("EFO:0000001", "rdfs:label", "asthma"), ("EFO:0000001", "oio:hasExactSynonym", "bronchial asthma"),
            ("EFO:0000002", "rdfs:label", "obsolete wheeze"), ("EFO:0000002", "owl:deprecated", "true"),
            ("EFO:0000002", "IAO:0100001", "http://www.ebi.ac.uk/efo/EFO_0000001"),
            ("ORDO:733", "rdfs:label", "familial polyposis"), ("PR:1", "rdfs:label", "asthmin protein")],
    "mondo": [("MONDO:0005180", "rdfs:label", "Parkinson disease")],
    "uberon": [("UBERON:0001988", "rdfs:label", "feces"), ("UBERON:0001988", "oio:hasExactSynonym", "stool"),
               ("UBERON:0000167", "rdfs:label", "oral cavity"), ("GO:1", "rdfs:label", "feces process")],
}

BSDB = """
insert into study (study_id, design) values ('1', 'case-control'), ('2', 'case-control,meta-analysis');
insert into experiment (study_id, experiment_id, host_species, body_site, uberon_id, test, sequencing_type,
                        location, matched_on, confounders) values
    ('1', 1, 'Homo sapiens', 'Feces', 'UBERON:0001988', 'LEfSe', 'RNA-Seq', 'China', 'age', 'sex'),
    ('2', 1, 'Homo sapiens', 'Feces,Oral cavity', 'UBERON:0001988,UBERON:0000167', 'LEfSe,T-Test', '16S', 'China', null, null),
    ('2', 2, 'Not specified', 'Feces', 'UBERON:0001988', 'T-Test', '16S', 'Korea, Republic of', null, null);
insert into condition values ('EFO:0000001', 'Asthma'), ('CHEBI:1', 'Made-up chemical');
insert into experiment_condition values ('1', 1, 'EFO:0000001'), ('2', 1, 'EFO:0000001'), ('2', 2, 'CHEBI:1');
insert into signature (bsdb_id, study_id, experiment_id, signature_id) values
    ('bsdb:1/1/1', '1', 1, 1), ('bsdb:2/1/1', '2', 1, 1);
insert into signature_taxon values ('bsdb:1/1/1', 999), ('bsdb:2/1/1', 853), ('bsdb:2/1/1', 1386);
"""


@pytest.fixture(scope="module")
def url(tmp_path_factory):
    from bugsigdb_curation.taxonomy.build import build_taxonomy_db

    from bugsigdb_app import load, vocab_load

    tmp = tmp_path_factory.mktemp("vocab")
    write_taxdump(tmp)
    build_taxonomy_db(tmp, tmp / "taxonomy.duckdb", release="test", source="test", build_timestamp="test")
    (tmp / "ontology").mkdir()
    for name, statements in ONTOLOGIES.items():
        write_ontology(tmp / "ontology" / f"{name}.db", statements)
    server = os.environ["DATABASE_URL"]
    test_url = urlsplit(server)._replace(path=f"/{TEST_DB}").geturl()

    async def run(database_url, *statements):
        conn = await asyncpg.connect(database_url)
        try:
            for sql in statements:
                await conn.execute(sql)
        finally:
            await conn.close()

    drop = f"drop database if exists {TEST_DB} with (force)"
    asyncio.run(run(server, drop, f"create database {TEST_DB}"))
    with pytest.MonkeyPatch.context() as env:
        env.setenv("DATABASE_URL", test_url)
        env.setenv("BUGSIGDB_CACHE_DIR", str(tmp))
        env.setenv("BUGSIGDB_TAXONOMY_DB", str(tmp / "taxonomy.duckdb"))
        asyncio.run(run(test_url, "create schema bsdb; set search_path = bsdb; " + load.SCHEMA + BSDB))
        asyncio.run(vocab_load.main())
    yield test_url
    asyncio.run(run(server, drop))


@pytest.fixture
async def db(url):
    pool = await asyncpg.create_pool(url, min_size=1, max_size=2)
    yield pool
    await pool.close()


async def ids(db, kind, q):
    return [h["id"] for h in await vocab.search_terms(db, kind, q)]


async def test_search_terms(db):
    asthma = {"id": "EFO:0000001", "label": "Asthma", "matched": None, "n_used": 2, "obsolete": False,
              "replaced_by": None}
    assert (await vocab.search_terms(db, "condition", "asthma"))[0] == asthma
    assert (await vocab.search_terms(db, "condition", "efo_0000001")) == [asthma]
    assert (await vocab.search_terms(db, "condition", "bronchial"))[0]["matched"] == "bronchial asthma"
    assert (await ids(db, "condition", "asthmma"))[0] == "EFO:0000001"
    wheeze = (await vocab.search_terms(db, "condition", "wheeze"))[0]
    assert (wheeze["obsolete"], wheeze["replaced_by"]) == (True, "EFO:0000001")
    assert await ids(db, "condition", "Parkinson") == ["MONDO:0005180"]
    assert await ids(db, "condition", "ORPHANET:733") == ["ORPHANET:733"]
    assert await ids(db, "condition", "made-up") == ["CHEBI:1"]  # used, but in no ontology
    assert "PR:1" not in await ids(db, "condition", "asthmin protein")
    assert await ids(db, "body_site", "stool") == ["UBERON:0001988"]
    assert (await vocab.search_terms(db, "body_site", "feces"))[0]["n_used"] == 3
    assert "GO:1" not in await ids(db, "body_site", "feces")
    assert await ids(db, "condition", "") == []
    with pytest.raises(ValueError):
        await vocab.search_terms(db, "taxon", "x")


async def test_search_host_species(db):
    human = (await vocab.search_terms(db, "host_species", "human"))[0]
    assert (human["id"], human["label"], human["matched"], human["n_used"]) == (
        "NCBITAXON:9606", "Homo sapiens", "human", 2)
    assert (await ids(db, "host_species", "not spec")) == ["Not specified"]
    assert await ids(db, "host_species", "Bacillus") == ["NCBITAXON:55087"]  # eukaryotes only


async def test_search_taxa(db):
    assert await vocab.search_taxa(db, "Firmicutes") == [
        {"tax_id": 1239, "name": "Bacillota", "rank": "phylum", "matched": "Firmicutes", "n_used": 0}]
    assert [t["tax_id"] for t in await vocab.search_taxa(db, "bacillus")] == [1386, 55087]  # used first
    assert (await vocab.search_taxa(db, "Faecalibacterum"))[0]["tax_id"] == 216851
    assert [(t["tax_id"], t["matched"], t["n_used"]) for t in await vocab.search_taxa(db, "999")] == [(853, "999", 2)]
    assert [t["tax_id"] for t in await vocab.search_taxa(db, "853")] == [853]
    assert await vocab.search_taxa(db, "424242") == []


async def test_match_taxa(db):
    lines = ["g__Faecalibacterium", "Faecalibacterium_prausnitzii", "k__Bacteria|p__Firmicutes|g__Bacillus",
             "Bacillus", "p__Firmicutes", "Clostridium difficile", "999", "Clostridium sp. HMSC19D05",
             "g__Faecalibacterium;s__prausnitzii", "Faecalibacterium prausnitzi", "s__", "424242"]
    got = [(r["input"], r["status"], [c["tax_id"] for c in r["candidates"]][:2])
           for r in await vocab.match_taxa(db, lines)]
    assert got == list(zip(lines, *zip(
        ("exact", [216851]), ("exact", [853]), ("exact", [1386]), ("ambiguous", [1386, 55087]), ("synonym", [1239]),
        ("synonym", [1496]), ("synonym", [853]), ("none", [1496]), ("exact", [853]), ("none", [853]),
        ("none", []), ("none", [])), strict=True))


async def test_lineage_writes_what_the_dump_does(db):
    assert await vocab.lineage(db, [9606, 999, 424242]) == {
        9606: ("2759|9604|207598|9606", "d__Eukaryota|f__Hominidae|s__Homininae|s__Homo sapiens"),
        999: ("2|1239|216851|853", "d__Bacteria|p__Bacillota|g__Faecalibacterium|s__Faecalibacterium prausnitzii"),
    }


async def test_allowed_most_used_first(db):
    assert (await vocab.allowed(db, "test"))[:2] == ["LEfSe", "T-Test"]
    assert (await vocab.allowed(db, "study_design"))[:2] == ["case-control", "meta-analysis"]
    assert await vocab.allowed(db, "location") == ["China", "Korea, Republic of"]
    assert await vocab.allowed(db, "matched_on") == ["age", "sex"]
    assert await vocab.allowed(db, "confounders") == ["sex", "age"]
    assert "RNA-Seq" in await vocab.allowed(db, "sequencing_type")  # used, though the schema lacks it
    assert set(await vocab.allowed(db, "shannon")) == {"increased", "decreased", "unchanged"}
    assert "Retracted paper" in await vocab.allowed(db, "quality_control")
    with pytest.raises(ValueError):
        await vocab.allowed(db, "nonsense")
