"""The matrix of taxa by conditions counts studies, and says what they report."""

import os

import pytest
from test_curation import ANA, LINEAGE, NEW, RITA, connect, db, load, pool, upstream  # noqa: F401 (fixtures)
from test_readers import client, page  # noqa: F401 (client is a fixture)

from bugsigdb_app import curation

pytestmark = pytest.mark.skipif("DATABASE_URL" not in os.environ, reason="needs Postgres: run `just test`")

SPECIES = {"NCBI_Taxonomy_IDs": "2|1239|216851|853",
           "MetaPhlAn_taxon_names": "d__Bacteria|p__Bacillota|g__Faecalibacterium|s__Faecalibacterium prausnitzii"}
CELL = "/matrix/studies/EFO:1/216851"


def signature(n: str, direction: str, **changes: str) -> dict[str, str]:
    return upstream(n.split("/")[0], BSDB_ID=f"bsdb:{n}", Abundance_in_Group_1=direction,
                    **{"Body_site": "Feces", **changes})


async def load_small_case(db) -> None:  # noqa: F811
    await load(
        db,
        signature("100/1/1", "increased"), signature("100/2/1", "increased", **SPECIES),  # one study, twice up
        signature("101/1/1", "increased"), signature("101/2/1", "decreased", **SPECIES),  # both, the species down
        signature("102/1/1", "decreased", Body_site="feces,Saliva", UBERON_ID="UBERON:1,UBERON:2"),
        signature("103/1/NA", "NA"),  # an experiment without a signature: a study of the condition all the same
        signature("104/1/1", "decreased", Body_site="Saliva"),
        signature("105/1/1", "increased", EFO_ID="EFO:2", Condition="Colitis",
                  NCBI_Taxonomy_IDs=NEW[0], MetaPhlAn_taxon_names=NEW[1]))


async def test_a_cell_counts_each_study_once(db, client):  # noqa: F811
    await load_small_case(db)

    async def cells(query: str) -> tuple:
        m = (await client.get(f"/api/matrix?{query}")).json()
        return ({c["name"]: c["n_studies"] for c in m["conditions"]},
                {t["name"]: [c and tuple(c[k] for k in ("increased", "decreased", "both", "n_studies"))
                             for c in t["cells"]] for t in m["taxa"]})

    assert await cells("") == ({"IBD": 4, "Colitis": 1}, {"Faecalibacterium": [(1, 1, 1, 3), None], "Novelia": [None, (1, 0, 0, 1)]})
    assert await cells("rank=species") == ({"IBD": 4, "Colitis": 1}, {"Faecalibacterium prausnitzii": [(1, 1, 0, 2), None]})
    assert await cells("site=saliva&rank=phylum") == ({"IBD": 2}, {"Bacillota": [(0, 2, 0, 2)]})
    assert await cells("c=coli&t=faecalibacterium") == ({"Colitis": 1}, {"Faecalibacterium": [None]})
    assert (await cells("t=999"))[0] == {"Colitis": 1}  # without a choice, the conditions that report it


async def test_the_pages_say_it_in_words(db, client):  # noqa: F811
    await load_small_case(db)
    matrix = await page(client, "/matrix")
    assert "IBD 4 studies" in matrix and "Colitis 1 study" in matrix
    assert ("Faecalibacterium, IBD: ▼ 1 only decreased, ⇅ 1 both directions, ▲ 1 only increased, "
            "3 of 4 studies , mixed") in matrix
    assert "Novelia, Colitis: ▲ 1 only increased, 1 of 1 study , too few to say" in matrix
    assert "– no study reports it" in matrix and "sandbox" not in matrix.lower()
    cell = await page(client, CELL)
    assert "3 of 4 studies of this condition in feces report Faecalibacterium" in cell and "too few" not in cell
    assert ("Paper 101 year not recorded ⇅ Reports both directions ▲ increased in Cases compared with Controls , "
            "listed as Faecalibacterium Experiment 1") in cell
    assert "▼ decreased in Cases compared with Controls , listed as Faecalibacterium prausnitzii" in cell
    assert "too few studies to say" in await page(client, f"{CELL}?site=saliva")
    for path, link in (("/condition/EFO:1", "/matrix?site=feces&amp;c=EFO%3A1"),
                       ("/taxon/216851", "/matrix?site=feces&amp;rank=genus&amp;t=216851")):
        assert f'href="{link}"' in (await client.get(path)).text


async def test_odd_requests(db, client):  # noqa: F811
    await load_small_case(db)
    assert "No study in BugSigDB reports a taxon here" in await page(client, "/matrix?site=nowhere&t=216851")
    unclear = (await client.get("/matrix?c=i&t=bac")).text  # both fit several: answering one keeps the other question
    assert "c=EFO%3A2&amp;t=bac" in unclear
    for path in ("/matrix/studies/EFO:1/99999999999", "/taxon/99999999999", "/condition/%00"):
        assert (await client.get(path)).status_code == 404


async def test_sandbox_studies_are_marked(db, client):  # noqa: F811
    await load_small_case(db)
    record = (await curation.start_correction(db, ANA, "102"))["record"]
    record["fields"]["title"] = "Corrected"
    await curation.save(db, ANA, "102", record, 1, LINEAGE)
    await curation.approve(db, RITA, "102", (await curation.submit(db, ANA, "102", None, 2))["last_event"])
    matrix = await page(client, "/matrix")
    assert "Includes sandbox data, not part of BugSigDB" in matrix and "IBD 4 studies 1 from sandbox" in matrix
    assert "3 of 4 studies , mixed 1 from sandbox" in matrix
    assert (await client.get("/api/matrix")).json()["taxa"][0]["cells"][0]["n_sandbox_studies"] == 1
    cell = await page(client, CELL)
    assert "Of the 4, 1 is sandbox data" in cell and "1 study from sandbox" in cell and "Corrected year not recorded Sandbox, not BugSigDB" in cell
