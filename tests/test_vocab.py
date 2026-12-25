"""The vocabulary load and its queries, on a tiny taxdump and tiny ontologies loaded into a throwaway database.

Needs the `vocab` dependency group and a Postgres server (`just test`); nothing large is downloaded.
"""

import asyncio
import gzip
import hashlib
import os
import shutil
import sqlite3
import uuid
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlsplit

import asyncpg
import pytest

from bugsigdb_app import curate_forms, load, records, vocab

pytestmark = pytest.mark.skipif("DATABASE_URL" not in os.environ, reason="needs Postgres: run `just test`")
pytest.importorskip("metacurator", reason="needs the vocab dependency group")

# (tax_id, parent, rank, scientific name, *(class, other name))
TAXA = [
    (1, 1, "no rank", "root"),
    (131567, 1, "cellular root", "cellular organisms"),
    (2, 131567, "domain", "Bacteria"),
    (1239, 2, "phylum", "Bacillota", ("synonym", "Firmicutes")),
    (1386, 1239, "genus", "Bacillus"),
    (2884425, 1, "species", "Whyphyvirus", ("synonym", "Bacilus phage WhyPhy")),
    (1496, 1239, "species", "Clostridioides difficile",
     ("synonym", "Clostridium difficile (Hall and O'Toole 1935) Prevot 1938 (Approved Lists 1980)"),
     ("includes", "Clostridium sp. HMSC19D05")),
    (216851, 1239, "genus", "Faecalibacterium"),
    (853, 216851, "species", "Faecalibacterium prausnitzii"),
    (2759, 131567, "domain", "Eukaryota"),
    (33208, 2759, "kingdom", "Metazoa"),
    (6656, 33208, "phylum", "Arthropoda"),
    (55087, 6656, "genus", "Bacillus"),
    (629395, 33208, "genus", "Bacteria <walking sticks>", ("synonym", "Bacteria")),
    (203693, 2, "class", "Nitrospiria", ("synonym", "Nitrospira")),
    (1234, 203693, "genus", "Nitrospira"),
    (9604, 2759, "family", "Hominidae"),
    (207598, 9604, "subfamily", "Homininae"),
    (9606, 207598, "species", "Homo sapiens", ("genbank common name", "human")),
]
MERGED = [(999, 853)]
# a name with a comma can't be written in the dump, nor can what is below it if the name is of a rank that is written
UNWRITABLE = [
    (41514, 1239, "no rank", "Salmonella enterica subsp. arizonae serovar 62:z4,z23:-"),
    (2900549, 2, "genus", "Pseudoacaryochloris (ex S.Mehda & P.Mateo, 2023)"),
    (2900551, 2900549, "species", "Pseudoacaryochloris sahariensis"),
]
BELOW_UNWRITABLE = (882884, 41514, "strain", "Salmonella enterica str. RSK2980")


def write_taxdump(folder):
    def write(name, rows):
        (folder / name).write_text("".join("\t|\t".join(map(str, r)) + "\t|\n" for r in rows))

    write("nodes.dmp", [(t, p, rank) for t, p, rank, *_ in [*TAXA, *UNWRITABLE, BELOW_UNWRITABLE]])
    write("names.dmp", [(t, n, "", c) for t, _, _, name, *others in [*TAXA, *UNWRITABLE, BELOW_UNWRITABLE]
                        for c, n in [("scientific name", name), *others]])
    write("merged.dmp", MERGED)


def write_ontology(path, statements):
    db = sqlite3.connect(path)
    db.execute("create table statements (subject text, predicate text, object text, value text)")
    db.execute("create table edge (subject text, predicate text, object text)")
    db.execute("insert into statements values ('o', 'owl:versionIRI', ?, null)", [f"{path.stem}/releases/1"])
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
               ("UBERON:0000167", "rdfs:label", "oral cavity"), ("GO:1", "rdfs:label", "feces process"),
               ("UBERON:0001836", "rdfs:label", "saliva"),
               ("UBERON:0001836", "IAO:0000115", "A fluid made by glands of the mouth [Someone:1]."),
               ("UBERON:0008310", "rdfs:label", "Saliva"),
               ("UBERON:0008310", "IAO:0000115", "A gland\n[of a kind] near the nose, " + "described at length, " * 9)],
}

BSDB = """
insert into study (study_id, design, origin) values
    ('1', 'case-control', 'bugsigdb'), ('2', 'case-control,meta-analysis', 'bugsigdb');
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


async def execute(database_url, *statements):
    conn = await asyncpg.connect(database_url)
    try:
        for sql in statements:
            await conn.execute(sql)
    finally:
        await conn.close()


@contextmanager
def new_database():
    """The URL of a database of this run's own, dropped afterward."""
    server, name = os.environ["DATABASE_URL"], f"bsdb_vocab_test_{uuid.uuid4().hex}"
    asyncio.run(execute(server, f"create database {name}"))
    try:
        yield urlsplit(server)._replace(path=f"/{name}").geturl()
    finally:
        asyncio.run(execute(server, f"drop database {name} with (force)"))


def build_vocab(tmp, database_url):
    """What `just vocab` does, from the tiny taxdump and ontologies. The database already has its `bsdb` schema."""
    from bugsigdb_curation.taxonomy.build import build_taxonomy_db

    from bugsigdb_app import vocab_load

    write_taxdump(tmp)
    build_taxonomy_db(tmp, tmp / "taxonomy.duckdb", release="test", source="test", build_timestamp="test")
    (tmp / "ontology").mkdir()
    for name, statements in ONTOLOGIES.items():
        write_ontology(tmp / "ontology" / f"{name}.db", statements)
    with pytest.MonkeyPatch.context() as env:
        env.setenv("DATABASE_URL", database_url)
        env.setenv("BUGSIGDB_CACHE_DIR", str(tmp))
        env.setenv("BUGSIGDB_TAXONOMY_DB", str(tmp / "taxonomy.duckdb"))
        asyncio.run(vocab_load.main())


@pytest.fixture(scope="module")
def url(tmp_path_factory):
    with new_database() as test_url:
        asyncio.run(execute(test_url, "create schema bsdb;" + load.SOURCE_SCHEMA + "set search_path = bsdb;" + load.SCHEMA + BSDB))
        build_vocab(tmp_path_factory.mktemp("vocab"), test_url)
        yield test_url


@pytest.fixture
async def db(url):
    pool = await asyncpg.create_pool(url, min_size=1, max_size=2)
    yield pool
    await pool.close()


def test_each_run_has_its_own_database():
    with new_database() as one, new_database() as other:
        asyncio.run(execute(one, "select 1"))
        asyncio.run(execute(other, "select 1"))


def test_a_broken_download_is_not_kept(tmp_path, monkeypatch):
    from bugsigdb_app import vocab_load

    write_ontology(tmp_path / "mondo", ONTOLOGIES["mondo"])
    ontology = gzip.compress((tmp_path / "mondo").read_bytes())
    (tmp_path / "dump").mkdir()
    write_taxdump(tmp_path / "dump")
    taxdump = Path(shutil.make_archive(str(tmp_path / "taxdmp"), "zip", tmp_path / "dump")).read_bytes()
    sent = [ontology[:-100], ontology, taxdump + b"changed", taxdump]
    monkeypatch.setattr(vocab_load, "download", lambda url, path: path.write_bytes(sent.pop(0)))
    monkeypatch.setattr(vocab_load, "NCBI_SHA256", hashlib.sha256(taxdump).hexdigest())
    monkeypatch.setenv("BUGSIGDB_CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.delenv("BUGSIGDB_TAXONOMY_DB", raising=False)

    cache = tmp_path / "cache" / "ontology"
    with pytest.raises(EOFError):
        vocab_load.ontology_file(cache, "mondo")
    assert list(cache.iterdir()) == []
    assert vocab_load.ontology_version(vocab_load.ontology_file(cache, "mondo")) == "mondo/releases/1"
    assert [p.name for p in cache.iterdir()] == ["mondo.db"]
    with pytest.raises(ValueError, match="SHA-256"):
        vocab_load.taxonomy_path()
    assert list((tmp_path / "cache" / "taxonomy").iterdir()) == []
    assert vocab_load.taxonomy_path().exists()


async def test_the_load_records_which_ontologies_it_read(db):
    rows = await db.fetch("select * from vocab.ontology order by name")
    assert [(r["name"], r["version"]) for r in rows] == [(n, f"{n}/releases/1") for n in ("efo", "mondo", "uberon")]
    assert all(len(r["sha256"]) == 64 for r in rows)


async def ids(db, kind, q):
    return [h["id"] for h in await vocab.search_terms(db, kind, q)]


async def test_search_terms(db):
    asthma = {"id": "EFO:0000001", "label": "Asthma", "matched": None, "n_used": 2, "obsolete": False,
              "replaced_by": None, "definition": None}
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


async def test_entries_that_read_the_same_are_told_apart(db):
    mouth, nose = sorted(await curate_forms.options(db, "body_site", "saliva"), key=lambda o: o["note"])
    assert (mouth["note"], mouth["definition"]) == ("UBERON:0001836", "A fluid made by glands of the mouth")
    assert nose["definition"].startswith("A gland [of a kind] near the nose, described")
    assert len(nose["definition"]) <= 120 and nose["definition"].endswith("…")
    [oral] = await curate_forms.options(db, "body_site", "oral cavity")
    assert oral["definition"] is None


async def test_nothing_is_picked_for_the_curator_unless_it_is_the_only_match(db):
    # two terms are called saliva
    assert not any(o["exact"] for o in await curate_forms.options(db, "body_site", "saliva"))
    assert "options" in await curate_forms._term(db, "body_site", "saliva")
    assert await curate_forms._term(db, "body_site", "stool") == ("UBERON:0001988", "Feces")
    # a scientific name wins, but not when it is also another microbe's name
    marked = {name: [o["value"] for o in await curate_forms.options(db, "taxon", name) if o["exact"]]
              for name in ("Faecalibacterium", "Nitrospira")}
    assert marked == {"Faecalibacterium": ["216851|"], "Nitrospira": []}


async def test_only_a_whole_name_or_id_is_what_was_typed(db):
    async def exact(kind, text):
        return [o["label"] for o in await curate_forms.options(db, kind, text) if o["exact"]]

    for text in "Asthma", "asthma ", "bronchial asthma", "efo_0000001":
        assert await exact("condition", text) == ["Asthma"], text
    for text in "asthm", "bronchial", "asthmma", "wheeze":  # the last is retired
        assert await exact("condition", text) == [] != await curate_forms.options(db, "condition", text), text
    for text in "Firmicutes", "1239", "p__Firmicutes", "NCBITaxon:1239":
        assert await exact("taxon", text) == ["Bacillota"], text
    assert await exact("taxon", "999") == ["Faecalibacterium prausnitzii"]
    assert await exact("taxon", "Bacillus") == []  # a bacterium and an insect
    for text in "Faecalibacterium_2", "Bacilus":
        assert await exact("taxon", text) == [], text


async def test_search_host_species(db):
    human = (await vocab.search_terms(db, "host_species", "human"))[0]
    assert (human["id"], human["label"], human["matched"], human["n_used"]) == (
        "NCBITAXON:9606", "Homo sapiens", "human", 2)
    assert (await ids(db, "host_species", "not spec")) == ["Not specified"]
    assert await ids(db, "host_species", "Bacillus") == ["NCBITAXON:55087"]  # eukaryotes only


async def test_search_taxa(db):
    assert await vocab.search_taxa(db, "Firmicutes") == [
        {"tax_id": 1239, "name": "Bacillota", "rank": "phylum", "matched": "Firmicutes", "n_used": 0,
         "group": "Bacillota, bacteria"}]
    assert [(t["tax_id"], t["group"]) for t in await vocab.search_taxa(db, "bacillus")] == [  # used first
        (1386, "Bacillota, bacteria"), (55087, "Arthropoda, animals")]
    assert (await vocab.search_taxa(db, "Faecalibacterum"))[0]["tax_id"] == 216851
    assert [(t["tax_id"], t["matched"], t["n_used"]) for t in await vocab.search_taxa(db, "999")] == [(853, "999", 2)]
    assert [t["tax_id"] for t in await vocab.search_taxa(db, "853")] == [853]
    assert await vocab.search_taxa(db, "424242") == []


async def matches(db, *lines):
    return [(r["status"], [c["tax_id"] for c in r["candidates"]]) for r in await vocab.match_taxa(db, list(lines))]


async def test_match_taxa(db):
    lines = ["g__Faecalibacterium", "Faecalibacterium_prausnitzii", "k__Bacteria|p__Firmicutes|g__Bacillus",
             "Bacillus", "p__Firmicutes", "Clostridium difficile", "999", "Clostridium sp. HMSC19D05",
             "g__Faecalibacterium;s__prausnitzii", "Faecalibacterium prausnitzi", "s__", "424242"]
    assert [r["input"] for r in await vocab.match_taxa(db, lines)] == lines
    assert [(status, found[:2]) for status, found in await matches(db, *lines)] == [
        ("exact", [216851]), ("exact", [853]), ("exact", [1386]), ("ambiguous", [1386, 55087]), ("synonym", [1239]),
        ("synonym", [1496]), ("synonym", [853]), ("none", [1496]), ("exact", [853]), ("none", [853]),
        ("none", []), ("none", [])]


async def test_a_misspelled_name_suggests_the_closest_one_first(db):
    (status, found), = await matches(db, "Bacilus")
    assert (status, found[0]) == ("none", 1386)


async def test_candidates_of_one_name_differ_by_group(db):
    (r,) = await vocab.match_taxa(db, ["Bacillus"])
    assert [(c["name"], c["rank"], c["group"]) for c in r["candidates"]] == [
        ("Bacillus", "genus", "Bacillota, bacteria"), ("Bacillus", "genus", "Arthropoda, animals")]
    assert [c["group"] for c in (await vocab.match_taxa(db, ["Homo sapiens", "Whyphyvirus"]))[0]["candidates"]] == [None]


async def test_a_match_must_agree_with_the_pasted_lineage(db):
    got = await matches(db, "g__Bacillus|s__Homo sapiens", "p__Firmicutes|f__Hominidae|g__Bacillus", "2|1239|9606",
                        "Hominidae|999")
    assert [(status, found[0]) for status, found in got] == [
        ("none", 9606), ("none", 1386), ("none", 9606), ("none", 853)]
    assert await matches(
        db, "d__Eukaryota|g__Bacillus", "k__Bacteria|f__No such family|s__Faecalibacterium prausnitzii",
        "p__Bacillota|g__Faecalibacterium", "p__Firmicutes|g__Faecalibacterium", "2|1239|216851|999",
    ) == [("exact", [55087]), ("exact", [853]), ("exact", [216851]), ("exact", [216851]), ("synonym", [853])]


async def test_only_the_nearest_known_ancestor_has_to_agree(db):
    # an order or phylum that has since been reclassified, above a genus that still holds
    assert await matches(db, "f__Hominidae|g__Faecalibacterium|s__Faecalibacterium prausnitzii",
                         "f__Hominidae|g__No such genus|s__Faecalibacterium prausnitzii") == [
        ("exact", [853]), ("none", [853])]
    # the taxon itself is no ancestor, and g__Bacteria is the insect genus
    for line in "d__Eukaryota|NCBITaxon:1386|g__Bacillus", "d__Eukaryota|k__Metazoa|g__Bacteria|g__Bacillus":
        (status, found), = await matches(db, line)
        assert (status, found[0]) != ("exact", 1386), line


async def test_a_match_must_have_the_rank_its_prefix_says(db):
    (status, found), = await matches(db, "s__Faecalibacterium")
    assert (status, found[0]) == ("none", 216851)
    assert await matches(db, "s__Homininae", "k__Bacteria") == [("exact", [207598]), ("exact", [2])]


async def test_a_match_lists_other_taxa_known_by_its_name(db):
    (nitrospira,) = await vocab.match_taxa(db, ["Nitrospira"])
    assert nitrospira["status"] == "exact"
    assert [(c["tax_id"], c["matched"]) for c in nitrospira["candidates"]] == [(1234, None), (203693, "Nitrospira")]
    assert await matches(db, "g__Nitrospira", "Bacteria") == [("exact", [1234]), ("exact", [2])]  # not the insect


async def test_ids_can_be_written_with_a_prefix(db):
    written = ["853", "NCBITAXON:853", "NCBITaxon_853", "999", "NCBITAXON:999"]
    assert await matches(db, *written) == [("exact", [853])] * 3 + [("synonym", [853])] * 2
    for text in written:
        assert [t["tax_id"] for t in await vocab.search_taxa(db, text)] == [853]


async def test_taxa_the_dump_cannot_write_are_left_out(db):
    left_out = [t for t, *_ in UNWRITABLE]
    assert await vocab.lineage(db, left_out) == {}
    assert await matches(db, *map(str, left_out)) == [("none", [])] * 3
    assert [await vocab.search_taxa(db, str(t)) for t in left_out] == [[]] * 3
    assert await ids(db, "host_species", "sahariensis") == []
    assert not {t["tax_id"] for t in await vocab.search_taxa(db, "Pseudoacaryochloris sahariensis")} & set(left_out)
    every = [r["tax_id"] for r in await db.fetch("select tax_id from vocab.taxon")]
    assert sorted(every) == sorted(t for t, *_ in [*TAXA, BELOW_UNWRITABLE])
    paths = await vocab.lineage(db, every)
    assert paths[882884][0] == "2|1239|882884"
    parsed = load.parse_taxa(";".join(i for i, _ in paths.values()), ",".join(n for _, n in paths.values()))
    assert [p[-1][0] for p in parsed] == list(paths)


async def test_lineage_writes_what_the_dump_does(db):
    assert await vocab.lineage(db, [9606, 999, 424242]) == {
        9606: ("2759|9604|207598|9606", "d__Eukaryota|f__Hominidae|s__Homininae|s__Homo sapiens"),
        999: ("2|1239|216851|853", "d__Bacteria|p__Bacillota|g__Faecalibacterium|s__Faecalibacterium prausnitzii"),
    }
    assert await vocab.lineage(db, [853, 853]) == await vocab.lineage(db, [853])


async def test_allowed_most_used_first(db):
    assert list(await vocab.allowed(db, "test"))[:2] == ["LEfSe", "T-Test"]
    assert list(await vocab.allowed(db, "design"))[:2] == ["case-control", "meta-analysis"]
    assert await vocab.allowed(db, "location") == {"China": 2, "Korea, Republic of": 1}
    assert list(await vocab.allowed(db, "matched_on")) == ["age", "sex"]
    assert list(await vocab.allowed(db, "confounders")) == ["sex", "age"]
    assert "RNA-Seq" in await vocab.allowed(db, "sequencing_type")  # used, though the schema lacks it
    assert set(await vocab.allowed(db, "shannon")) == {"increased", "decreased", "unchanged"}
    assert "Retracted paper" in await vocab.allowed(db, "quality_control")
    with pytest.raises(ValueError):
        await vocab.allowed(db, "nonsense")
    fields = {r["field"] for r in await db.fetch("select distinct field from vocab.allowed")}
    assert fields <= records.STUDY_FIELDS.keys() | records.EXPERIMENT_FIELDS.keys()


async def test_no_time_to_look_for_similar_names(db, monkeypatch):
    monkeypatch.setattr(vocab, "NEAR_SECONDS", 0)
    known, typo = await vocab.match_taxa(db, ["Firmicutes", "Bacilus"])
    assert (known["status"], known["candidates"][0]["tax_id"], known["cut"]) == ("synonym", 1239, False)
    assert (typo["status"], typo["candidates"], typo["cut"]) == ("none", [], True)
    monkeypatch.undo()
    [typo] = await vocab.match_taxa(db, ["Bacilus"])  # the connection still works
    assert typo["candidates"] and not typo["cut"]


async def test_a_slow_search_is_stopped(db, monkeypatch):
    async def slow(db, *_):
        await db.fetch("select pg_sleep(30)")
    monkeypatch.setattr(vocab, "NEAR_SECONDS", 0.3)
    monkeypatch.setattr(vocab, "_search_taxa", slow)
    async with asyncio.timeout(5):
        assert [r["cut"] for r in await vocab.match_taxa(db, ["Bacilus", "Firmicutes", "Clostridum"])] == [True, False, True]
        assert await db.fetchval("select count(*) from pg_stat_activity where query like '%pg_sleep(30)%' "
                                 "and state = 'active' and pid <> pg_backend_pid()") == 0
