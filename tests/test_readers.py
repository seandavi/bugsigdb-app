"""Readers can tell sandbox studies from BugSigDB's, everywhere they or their signatures show, and export them."""

import asyncio
import copy
import itertools
import json
import os
import re
import shutil
import threading
from collections import Counter
from pathlib import Path

import asyncpg
import httpx
import pytest
from test_curation import (  # noqa: F401 (connect, db and pool are fixtures)
    ANA,
    FAECALI,
    LINEAGE,
    RITA,
    TRAITS,
    approved,
    blocked,
    connect,
    database_url,
    db,
    load,
    new_record,
    pool,
    upstream,
    with_taxa,
)

from bugsigdb_app import app as app_module
from bugsigdb_app import curation, export, web
from bugsigdb_app.load import LOCK, read_csv, rebuild, store_source
from bugsigdb_app.records import HEADER, to_rows

pytestmark = pytest.mark.skipif("DATABASE_URL" not in os.environ, reason="needs Postgres: run `just test`")

PAGES = ["/", "/studies", "/conditions", "/condition/EFO:1", "/taxon/216851", "/search?q=paper&kind=study",
         "/search?q=b", "/study/100", "/study/100/experiment/1", "/study/100/experiment/1/signature/1",
         "/matrix", "/matrix/studies/EFO:1/216851"]

EXPORT = "/export/full_dump.csv"
# answers that take several statements, and those that take one but read several tables
SEVERAL = ["/", "/api/taxa/216851", "/api/studies/100", "/api/studies/100/experiments/1", "/api/conditions/EFO:1",
           "/api/studies/100/experiments/1/signatures/1", EXPORT]
LISTS = ["/api/search?q=paper", "/api/taxa?q=faecali", "/api/studies", "/api/conditions"]

# what BugSigDB has once it overtakes the correction that `publish` makes
OVERTAKING = [upstream(study_id, Title="Theirs", Group_0_name="Others", Condition="Colitis",
                       Abundance_in_Group_1="decreased") for study_id in ("100", "101")]


@pytest.fixture
async def client(pool, monkeypatch):  # noqa: F811
    """The app on the test database, without its lifespan (which the MCP server allows once per process)."""
    monkeypatch.setitem(app_module.state, "pool", pool)
    monkeypatch.setattr(app_module.app.state, "pool", pool, raising=False)
    monkeypatch.setattr(export, "_building", asyncio.Lock())  # one that has been waited for belongs to its event loop
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app_module.app), base_url="http://test") as c:
        yield c


async def publish(db) -> None:  # noqa: F811
    """Study 100 corrected here, study 200 first curated here, study 101 as BugSigDB has it."""
    await load(db, upstream("100"), upstream("101"))
    s = await curation.start_correction(db, ANA, "100")
    record = copy.deepcopy(s["record"])
    record["fields"]["title"] = "Paper 100, corrected"
    await curation.save(db, ANA, "100", record, 1, LINEAGE)
    s = await curation.submit(db, ANA, "100", None, 2)
    await curation.approve(db, RITA, "100", s["last_event"])
    await approved(db, "200", 999, 216851, title="New paper")


def text(html: str) -> str:
    """What a reader sees: no tags, single spaces."""
    return " ".join(re.sub(r"<[^>]+>", " ", html).split())


async def page(client, path: str) -> str:
    r = await client.get(path)
    assert r.status_code == 200, path
    return text(r.text)


async def test_with_nothing_published_no_page_mentions_a_sandbox(db, client):  # noqa: F811
    await load(db, upstream("100"), upstream("101"))
    for path in PAGES:
        r = await client.get(path)
        assert r.status_code == 200 and "sandbox" not in r.text.lower() and "sbx" not in r.text, path
    r = await client.get("/study/100")
    assert 'href="https://bugsigdb.org/Study_100"' in r.text


async def test_study_experiment_and_signature_pages(db, client):  # noqa: F811
    await publish(db)
    for part in ("", "/experiment/1", "/experiment/1/signature/1"):
        r = await client.get(f"/study/100{part}")
        assert "Sandbox correction. This is not BugSigDB's version of this study." in text(r.text)
        assert 'href="https://bugsigdb.org/Study_100">See the original on BugSigDB' in r.text
        assert "<title>Sandbox:" in r.text and "BugSigDB ↗" not in r.text.replace("on BugSigDB ↗", "")
        new = await client.get(f"/study/200{part}")
        assert "Sandbox study. This is not part of BugSigDB." in text(new.text)
        assert "bugsigdb.org/Study" not in new.text and "See the original" not in new.text
        theirs = await client.get(f"/study/101{part}")
        assert "Sandbox study." not in theirs.text and "Sandbox correction" not in theirs.text
        assert "BugSigDB ↗" in theirs.text
    # 101's signature shares a taxon with the two sandbox ones, and its counts say so
    theirs = await page(client, "/study/101/experiment/1/signature/1")
    assert "Faecalibacterium genus 3 2 from sandbox" in theirs and "ranked by how many signatures" in theirs
    assert "Paper 100, corrected Sandbox, not BugSigDB" in theirs and "New paper Sandbox, not BugSigDB" in theirs


async def test_which_way_a_direction_points(db, client):  # noqa: F811
    """The dump's 'Abundance in Group 1' is about group 1, the cases, compared with group 0, the reference."""
    await load(db, upstream("100"))  # increased, cases against controls
    study = await page(client, "/study/100")
    assert "▲ means higher in Cases than in Controls, and ▼ means lower" in study and "second group" not in study
    assert "Cases vs Controls" in study
    assert "▲ Increased in Cases" in await page(client, "/study/100/experiment/1")
    assert "▲ increased in Cases vs Controls" in await page(client, "/study/100/experiment/1/signature/1")
    said = "(the cases) differs from"
    for told in (app_module.mcp.instructions, (await client.get("/api/openapi.json")).json()["info"]["description"]):
        assert said in told and "increased means more in group1" in told


async def test_names_without_an_id_are_shown_and_counted(db, client):  # noqa: F811
    ids, names = f"{FAECALI[0]};;", f"{FAECALI[1]},Invented_9,"  # the dump also has some with neither ID nor name
    await load(db, upstream("100", NCBI_Taxonomy_IDs=ids, MetaPhlAn_taxon_names=names), upstream("101"))
    assert "▲ 3 taxa, 2 with no NCBI ID" in await page(client, "/study/100")
    experiment = await page(client, "/study/100/experiment/1")
    assert "3 taxa, 2 with no NCBI ID" in experiment
    assert "Faecalibacterium Name not given no NCBI ID Invented_9 no NCBI ID" in experiment
    signature = await client.get("/study/100/experiment/1/signature/1")
    assert "3 taxa ▲ increased in Cases" in text(signature.text) and "1/1: 3 taxa increased in Cases" in signature.text
    assert "2 of the 3 taxa have no NCBI ID" in text(signature.text) and "<li><span>Invented_9</span> <span" in signature.text
    for path in ("", "/experiments/1", "/experiments/1/signatures/1"):
        x = (await client.get(f"/api/studies/100{path}")).json()
        x = x["experiments"][0] if "experiments" in x and not path else x
        x = x["signatures"][0] if "signatures" in x else x
        assert ([t["tax_id"] for t in x["taxa"]], x["names_without_id"], x["n_without_id"]) == (
            [216851], [None, "Invented_9"], 2), path
    assert (await app_module.get_signature("100", 1, 1))["n_without_id"] == 2
    assert "names_without_id" in app_module.mcp.instructions
    for path in ("/study/101", "/study/101/experiment/1", "/study/101/experiment/1/signature/1"):
        assert "no NCBI ID" not in await page(client, path)
    assert (await client.get("/taxon/216851")).status_code == 200


async def test_a_taxon_listed_twice_says_so_and_counts_once(db, client):  # noqa: F811
    await load(db, upstream("100", NCBI_Taxonomy_IDs=f"{FAECALI[0]};{FAECALI[0]}",
                            MetaPhlAn_taxon_names=f"{FAECALI[1]},{FAECALI[1]}"), upstream("101"))
    assert "1 taxon · Table 1 Faecalibacterium listed twice" in await page(client, "/study/100/experiment/1")
    assert "Faecalibacterium genus listed twice 2" in await page(client, "/study/100/experiment/1/signature/1")
    for study_id, n in (("100", 2), ("101", 1)):
        [taxon] = (await app_module.get_signature(study_id, 1, 1))["taxa"]
        assert taxon["n_listed"] == n
    assert (await client.get("/api/taxa/216851")).json()["n_signatures"] == 2
    assert "listed" not in await page(client, "/study/101/experiment/1")


async def test_pages_show_words_not_codes(db, client):  # noqa: F811
    await load(db, upstream("100", MHT_correction="FALSE", Study_design="case-control,prospective cohort",
                            Body_site="Feces,Saliva", UBERON_ID="UBERON:1,UBERON:2", Statistical_test="LEfSe,T-Test")
               | {"16S variable region": "34"})
    study = await page(client, "/study/100")
    assert "case-control, prospective cohort" in study and "Feces, Saliva" in study and "1 · 1 signature Each" in study
    experiment = await page(client, "/study/100/experiment/1")
    assert "16S region V3-V4" in experiment and "Corrected for multiple testing No" in experiment
    assert "Feces, Saliva · LEfSe, T-Test" in await page(client, "/study/100/experiment/1/signature/1")
    assert "1 signature · 1 study" in await page(client, "/")


async def test_the_export_is_linked_and_says_what_is_in_it(db, client):  # noqa: F811
    await load(db, upstream("100"))
    link = f'<a href="{EXPORT}" rel="nofollow">Download all signatures as CSV</a>'
    assert (await client.get("/studies")).text.count(link) == 2 and link in (await client.get("/")).text  # and the footer
    await publish(db)
    assert "full export, and those of the sandbox studies, which the first line of the file names" in await page(client, "/studies")


async def test_taxon_and_condition_pages_say_how_many(db, client):  # noqa: F811
    await publish(db)
    taxon = await page(client, "/taxon/216851")
    for said in ("Includes sandbox data, not part of BugSigDB: 2 of the 3 signatures counted here were curated",
                 "signatures 2 from sandbox 3 name Faecalibacterium itself 2 from sandbox",
                 "▲ 2 ▼ 1 ▲ 1 ▼ 1 from sandbox 67% of", "IBD 3 studies 1 2 ▲ 1 ▼ 1 from sandbox 2 studies from sandbox", "3 studies 2 from sandbox", "New paper Sandbox, not BugSigDB",
                 "Paper 100, corrected Sandbox, not BugSigDB"):
        assert said in taxon, said
    assert "Paper 101 Sandbox" not in taxon
    assert "Novelia 1 1 from sandbox" in await page(client, "/taxon/1239")  # a subtaxon
    condition = await page(client, "/condition/EFO:1")
    for said in ("Includes sandbox data, not part of BugSigDB: 2 of the 3 signatures counted here, from 2 studies",
                 "3 studies 2 from sandbox 3 experiments 2 from sandbox 3 signatures 2 from sandbox",
                 "genus 2 signatures from sandbox", "New paper Sandbox, not BugSigDB"):
        assert said in condition, said
    assert "Paper 101 Sandbox" not in condition


async def test_lists_and_search(db, client):  # noqa: F811
    await publish(db)
    studies = await page(client, "/studies")
    assert "2 sandbox studies curated on this site, not part of BugSigDB" in studies
    assert "New paper Sandbox, not BugSigDB" in studies and "corrected Sandbox, not BugSigDB" in studies
    assert "Paper 101 Sandbox" not in studies
    assert "IBD EFO:1 3 2 from sandbox 3 2 from sandbox 3 2 from sandbox" in await page(client, "/conditions")
    home = await page(client, "/")
    assert "Includes sandbox data, not part of BugSigDB: 2 signatures from 2 studies" in home
    assert "3 signatures · 3 studies 2 signatures from sandbox" in home
    found = await page(client, "/search?q=paper&kind=study")
    assert "New paper Sandbox, not BugSigDB" in found and "Paper 101 Sandbox" not in found
    everything = await page(client, "/search?q=b")
    assert "Faecalibacterium genus NCBI 216851 · 3 signatures 2 from sandbox" in everything
    assert "IBD EFO:1 · 3 signatures 2 from sandbox" in everything


async def test_api_fields(db, client):  # noqa: F811
    await publish(db)

    async def get(path: str):
        r = await client.get(path)
        assert r.status_code == 200, path
        return r.json()

    for part in ("", "/experiments/1", "/experiments/1/signatures/1"):
        for study_id, origin, original in (("100", "sandbox", "https://bugsigdb.org/Study_100"),
                                           ("200", "sandbox", None), ("101", "bugsigdb", None)):
            x = await get(f"/api/studies/{study_id}{part}")
            assert (x["origin"], x["original_url"]) == (origin, original), (study_id, part)
    similar = (await get("/api/studies/101/experiments/1/signatures/1"))["similar"]
    assert {x["study_id"]: x["origin"] for x in similar} == {"100": "sandbox", "200": "sandbox"}
    assert {s["study_id"]: s["origin"] for s in await get("/api/studies")} == {
        "100": "sandbox", "101": "bugsigdb", "200": "sandbox"}
    card = await get("/api/taxa/216851")
    assert (card["n_signatures"], card["n_sandbox_signatures"], card["n_sandbox_studies"]) == (3, 2, 2)
    counts = ("n_direct", "n_sandbox_direct", "n_increased", "n_sandbox_increased", "n_decreased", "n_sandbox_decreased")
    assert [card[k] for k in counts] == [3, 2, 2, 1, 1, 1]
    [on_card] = card["conditions"]
    assert {k: v for k, v in on_card.items() if k.startswith("n_sandbox")} == {
        "n_sandbox_signatures": 2, "n_sandbox_studies": 2, "n_sandbox_increased": 1, "n_sandbox_decreased": 1}
    assert {s["study_id"]: s["origin"] for s in card["signatures"]} == {
        "100": "sandbox", "101": "bugsigdb", "200": "sandbox"}
    [taxon] = await get("/api/taxa?q=faecali")
    assert [taxon[f"n_sandbox_{k}"] for k in ("signatures", "increased", "decreased")] == [2, 1, 1]
    condition = await get("/api/conditions/EFO:1")
    assert [condition[f"n_sandbox_{k}"] for k in ("studies", "experiments", "signatures")] == [2, 2, 2]
    assert {s["study_id"]: s["origin"] for s in condition["studies"]} == {
        "100": "sandbox", "101": "bugsigdb", "200": "sandbox"}
    assert {t["name"]: t["n_sandbox_signatures"] for t in condition["taxa"]} == {"Faecalibacterium": 2}
    [row] = await get("/api/conditions")
    assert [row[f"n_sandbox_{k}"] for k in ("studies", "experiments", "signatures")] == [2, 2, 2]
    groups = {g["kind"]: g["results"] for g in (await get("/api/search?q=paper"))["groups"]}
    assert {x["key"]: x["origin"] for x in groups["study"]} == {"100": "sandbox", "101": "bugsigdb", "200": "sandbox"}
    [hit] = (await get("/api/search?q=216851"))["groups"][0]["results"]
    assert hit["n_sandbox_signatures"] == 2


async def suggestions(answer: str) -> list[str]:
    """What the search box shows for an answer of /api/search, one string per line."""
    script = await asyncio.create_subprocess_exec(
        "node", Path(__file__).with_name("suggestions.cjs"), web.HERE / "static/app.js",
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE)
    out, _ = await script.communicate(answer.encode())
    return json.loads(out)


needs_node = pytest.mark.skipif(shutil.which("node") is None, reason="needs Node.js")


async def test_an_exact_id_says_whose_study_it_leads_to(db, client):  # noqa: F811
    await publish(db)
    for study_id, origin in (("200", "sandbox"), ("101", "bugsigdb"), ("300", None)):
        found = (await client.get(f"/api/search?q=bsdb:{study_id}/1/1")).json()
        assert (found["redirect"], found["origin"]) == (f"/study/{study_id}/experiment/1/signature/1", origin)
        r = await client.get(f"/search?q=bsdb:{study_id}/1/1")
        assert (r.status_code, r.headers["location"]) == (303, found["redirect"])
    for missing in ("200/1/99", "200/99"):
        assert (await client.get(f"/api/search?q=bsdb:{missing}")).json()["origin"] is None
    assert (await client.get("/api/search?q=paper")).json()["origin"] is None


async def test_search_totals_say_how_many_are_from_the_sandbox(db, client):  # noqa: F811
    await publish(db)
    [group] = (await client.get("/api/search?q=paper&per_kind=1")).json()["groups"]
    assert (group["total"], group["n_sandbox"]) == (3, 2)
    assert [x["origin"] for x in group["results"]] == ["bugsigdb"]  # so nothing else says it
    assert "3 results for “paper” 2 from sandbox" in await page(client, "/search?q=paper&kind=study")
    # a taxon or condition that BugSigDB has too is not there because of the sandbox
    for q, n in (("novelia", 1), ("faecali", 0), ("ibd", 0)):
        assert [(g["total"], g["n_sandbox"]) for g in (await client.get(f"/api/search?q={q}")).json()["groups"]] == [(1, n)]


async def publish_without_signatures(db) -> None:  # noqa: F811
    """Study 300, with two experiments and no signature, on a condition of its own."""
    record = with_taxa(new_record("300", title="Fatigue in mice"))
    experiment = record["experiments"][0]
    experiment["signatures"] = []
    experiment["fields"] |= {"condition": "Fatigue", "condition_ids": "EFO:9"}
    record["experiments"].append(copy.deepcopy(experiment) | {"n": 2})
    await curation.start(db, ANA, "300", new_record("300"))
    await curation.save(db, ANA, "300", record, 1, {})
    s = await curation.submit(db, ANA, "300", None, 2)
    await curation.approve(db, RITA, "300", s["last_event"])


async def test_a_condition_with_experiments_but_no_signatures(db, client):  # noqa: F811
    await publish(db)
    await publish_without_signatures(db)
    row = (await client.get("/api/conditions?q=fatigue")).json()[0]
    assert [row[f"n_sandbox_{k}"] for k in ("studies", "experiments", "signatures")] == [1, 2, 0]
    group = next(g for g in (await client.get("/api/search?q=fatigue")).json()["groups"] if g["kind"] == "condition")
    assert (group["n_sandbox"], group["results"][0]["n_sandbox_studies"]) == (1, 1)
    found = await page(client, "/search?q=fatigue")
    assert "2 results for “fatigue” 2 from sandbox" in found and "Conditions 1 1 from sandbox" in found
    assert "Fatigue EFO:9 · 0 signatures 1 study from sandbox" in found
    assert "Fatigue EFO:9 1 1 from sandbox 2 2 from sandbox 0" in await page(client, "/conditions")


@needs_node
async def test_suggestions_say_what_is_from_the_sandbox(db, client):  # noqa: F811
    await publish(db)
    await publish_without_signatures(db)

    async def suggested(q: str) -> list[str]:
        return await suggestions((await client.get(f"/api/search?per_kind=1&q={q}")).text)

    assert await suggested("bsdb:200/1/1") == ["Go to typed Sandbox, not BugSigDB"]
    assert await suggested("bsdb:101/1/1") == ["Go to typed"]
    assert await suggested("paper") == [
        "Studies · 3 2 from sandbox", "Paper 101 1 sig.", "All results for “typed” →"]
    assert "Fatigue EFO:9 1 study from sandbox 0 sig." in await suggested("fatigue")


async def test_mcp(db, client):  # noqa: F811
    await publish(db)
    assert "NOT part of BugSigDB" in app_module.mcp.instructions and "original_url" in app_module.mcp.instructions
    assert (await app_module.get_study("200"))["origin"] == "sandbox"
    assert (await app_module.get_experiment("100", 1))["original_url"] == "https://bugsigdb.org/Study_100"
    assert (await app_module.get_signature("101", 1, 1))["origin"] == "bugsigdb"
    assert (await app_module.get_taxon(216851))["n_sandbox_signatures"] == 2
    assert [s["origin"] for s in await app_module.search_studies("New paper")] == ["sandbox"]
    assert (await app_module.get_condition("EFO:1"))["n_sandbox_signatures"] == 2


async def exported(client, path: str = "/export/full_dump.csv") -> tuple[str, list[dict[str, str]], str]:
    """The comment line, the rows, and the file name."""
    r = await client.get(path)
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/csv")
    comment, header = r.text.split("\n")[:2]
    assert comment.startswith("# ") and header == ",".join(HEADER)
    return comment, read_csv(r.text), r.headers["content-disposition"].split('"')[1]


async def test_export_with_nothing_published_is_the_source_rows(db, client):  # noqa: F811
    theirs = [upstream("101", Title='Quotes " and, commas\nand a second line'), upstream("100")]
    await load(db, *theirs)
    comment, rows, name = await exported(client)
    assert rows == theirs and name == "full_dump.csv" and "sandbox" not in comment
    comment, rows, name = await exported(client, "/export/full_dump.csv?origin=sandbox")
    assert rows == [] and name == "sandbox_dump.csv"
    assert (await client.get("/export/full_dump.csv?origin=bugsigdb")).status_code == 422


def test_export_quotes_a_bare_carriage_return():
    """Python's csv writer does since 3.12.3, whatever its line ending is; unquoted, it would end the row."""
    row = upstream("100", Title="one\rtwo")
    text = export.to_csv("x", [row, row])
    assert '"one\rtwo"' in text and "\r\n" not in text and read_csv(text) == [row, row]


async def test_export_keeps_a_column_bugsigdb_adds(db, client):  # noqa: F811
    theirs = upstream("100") | {"New column": "x"}
    await load(db, theirs)
    r = await client.get("/export/full_dump.csv")
    assert read_csv(r.text) == [theirs]


async def test_export_with_studies_published(db, client):  # noqa: F811
    await publish(db)
    ours = [row for _, record, lineage in await curation.published(db) for row in to_rows(record, lineage)]
    assert [r["BSDB ID"] for r in ours] == ["bsdb:100/1/1", "bsdb:200/1/1"]
    comment, rows, name = await exported(client)
    assert rows == [upstream("101"), *ours] and name == "full_dump_with_sandbox.csv"
    assert "NOT part of BugSigDB, curated on this site: studies 100, 200" in comment
    comment, rows, name = await exported(client, "/export/full_dump.csv?origin=sandbox")
    assert rows == ours and "studies 100, 200" in comment
    # once BugSigDB changes a study corrected here, its own rows are back
    await load(db, upstream("100", Title="Fixed at the source"), upstream("101"))
    assert (await exported(client))[1][0]["Title"] == "Fixed at the source"
    assert [r["BSDB ID"] for r in (await exported(client, "/export/full_dump.csv?origin=sandbox"))[1]] == [
        "bsdb:200/1/1"]


async def test_export_is_made_once_per_published_state(db, client, monkeypatch):  # noqa: F811
    made, threads, build = [], set(), export.build

    def counting(published, source, sandbox_only):
        made.append((sandbox_only, len(published)))
        threads.add(threading.current_thread())
        return build(published, source, sandbox_only)

    monkeypatch.setattr(export, "build", counting)
    await load(db, upstream("100"))
    plain = {"accept-encoding": "identity"}
    downloads = await asyncio.gather(*(client.get(EXPORT, headers=plain if i % 2 else {}) for i in range(10)))
    assert made == [(False, 0)] and threading.current_thread() not in threads
    assert len({r.text for r in downloads}) == 1
    assert [r.headers.get("content-encoding") for r in downloads] == ["gzip", None] * 5
    await client.get(f"{EXPORT}?origin=sandbox")
    await approved(db, "200")  # a rebuild by an approval, then one by a refresh
    assert "bsdb:200/1/1" in (await client.get(EXPORT)).text and "bsdb:200/1/1" in (await client.get(EXPORT)).text
    assert "bsdb:200/1/1" in (await client.get(f"{EXPORT}?origin=sandbox")).text
    await load(db, upstream("100", Title="Theirs"))
    assert "Theirs" in (await client.get(EXPORT)).text
    assert made == [(False, 0), (True, 0), (False, 1), (True, 1), (False, 1)]


async def answer(client, path: str) -> str:
    r = await client.get(path)
    assert r.status_code == 200, path
    return r.text.split("\n", 1)[1] if path == EXPORT else r.text  # the export's first line has the time


@pytest.mark.parametrize("path", SEVERAL)
async def test_race_a_page_reads_one_snapshot(connect, client, monkeypatch, path):  # noqa: F811
    """BugSigDB overtakes a study corrected here between two reads of one page."""
    db, refresh = await connect(), await connect()  # noqa: F811
    await publish(db)
    before, fetch, loading = await answer(client, path), asyncpg.Connection.fetch, None

    async def fetch_after_a_refresh(self, *args, **kwargs):
        nonlocal loading
        if loading is None and self is not refresh:
            loading = asyncio.create_task(load(refresh, *OVERTAKING))
            await asyncio.wait([loading], timeout=0.5)
        return await fetch(self, *args, **kwargs)

    monkeypatch.setattr(asyncpg.Connection, "fetch", fetch_after_a_refresh)
    export._exports.clear()  # so that it is read again
    during = await answer(client, path)
    await loading
    assert during == before != await answer(client, path)


@pytest.mark.parametrize("path", [*SEVERAL, *LISTS])
async def test_race_a_reader_waiting_for_a_swap_holds_no_other_table(connect, client, path):  # noqa: F811
    """If it did, the swap could wait for that one while it waits for the swap: a deadlock."""
    swap = await connect()
    tables = [r[0] for r in await swap.fetch("select tablename from pg_tables where schemaname = 'bsdb'")]
    async with swap.transaction():
        await swap.execute("lock table bsdb.study in access exclusive mode")  # as the first step of SWAP does
        reading = asyncio.create_task(client.get(path))
        assert await blocked(reading)
        for table in tables:
            await swap.execute(f"lock table bsdb.{table} in access exclusive mode nowait")
    assert (await reading).status_code == 200


async def test_race_readers_wait_for_the_swap_of_a_refresh_only(connect, client):  # noqa: F811
    db, refresh = await connect(), await connect()  # noqa: F811
    await publish(db)
    before = {path: await answer(client, path) for path in [*SEVERAL, *LISTS]}
    tx = refresh.transaction()
    await tx.start()
    await store_source(refresh, OVERTAKING, TRAITS)
    async with asyncio.timeout(10):
        assert {path: await answer(client, path) for path in before} == before
    await rebuild(refresh)
    reading = [asyncio.create_task(answer(client, path)) for path in before]
    assert all([await blocked(r) for r in reading])
    await tx.commit()
    after = dict(zip(before, await asyncio.gather(*reading), strict=True))
    assert after == {path: await answer(client, path) for path in before}
    assert all(after[path] != before[path] for path in before)


async def test_race_many_readers_during_many_rebuilds(connect, client):  # noqa: F811
    """No error, so no deadlock, and every answer is wholly from one state or the other."""
    db, refresh, reviewer = await connect(), await connect(), await connect()  # noqa: F811
    await publish(db)
    # 100 stays corrected in both, but its taxon is in one more signature
    states = [[upstream("100"), upstream("101")], [upstream("100"), OVERTAKING[1], upstream("102")]]
    right = {path: set() for path in [*SEVERAL, *LISTS]}
    for state in states:
        await load(db, *state)
        for path, answers in right.items():
            answers.add(await answer(client, path))
    assert all(len(answers) == 2 for answers in right.values())
    done, answered = asyncio.Event(), Counter()

    async def read(paths: list[str]) -> None:
        for path in itertools.cycle(paths):
            assert await answer(client, path) in right[path], path
            answered[path] += 1
            if done.is_set():
                return

    async def write() -> None:
        try:
            for i in range(6):
                await asyncio.gather(load(refresh, *states[i % 2]), rebuild(reviewer))  # an approval is a rebuild
        finally:
            done.set()

    paths = list(right)
    await asyncio.gather(write(), *(read(paths[i:] + paths[:i]) for i in range(len(paths))))
    assert sum(answered.values()) > 100


async def test_race_the_vocabulary_load_takes_turns_with_rebuilds(db, monkeypatch):  # noqa: F811
    vocab_load = pytest.importorskip("bugsigdb_app.vocab_load")

    async def usage(conn):
        raise InterruptedError("free" if await db.fetchval(LOCK.replace("pg_adv", "pg_try_adv")) else "taken")

    monkeypatch.setenv("DATABASE_URL", database_url())
    monkeypatch.setattr(vocab_load, "usage", usage)
    with pytest.raises(InterruptedError, match="taken"):
        await vocab_load.main()
