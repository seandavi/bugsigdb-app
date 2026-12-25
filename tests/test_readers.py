"""Readers can tell sandbox studies from BugSigDB's, everywhere they or their signatures show, and export them."""

import asyncio
import copy
import os
import re

import httpx
import pytest
from test_curation import (  # noqa: F401 (connect, db and pool are fixtures)
    ANA,
    LINEAGE,
    RITA,
    TRAITS,
    approved,
    blocked,
    connect,
    db,
    load,
    pool,
    upstream,
)

from bugsigdb_app import app as app_module
from bugsigdb_app import curation
from bugsigdb_app.export import export_rows, to_csv
from bugsigdb_app.load import read_csv, rebuild, store_source
from bugsigdb_app.records import HEADER, to_rows

pytestmark = pytest.mark.skipif("DATABASE_URL" not in os.environ, reason="needs Postgres: run `just test`")

PAGES = ["/", "/studies", "/conditions", "/condition/EFO:1", "/taxon/216851", "/search?q=paper&kind=study",
         "/search?q=b", "/study/100", "/study/100/experiment/1", "/study/100/experiment/1/signature/1"]


@pytest.fixture
async def client(pool, monkeypatch):  # noqa: F811
    """The app on the test database, without its lifespan (which the MCP server allows once per process)."""
    monkeypatch.setitem(app_module.state, "pool", pool)
    monkeypatch.setattr(app_module.app.state, "pool", pool, raising=False)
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


async def test_taxon_and_condition_pages_say_how_many(db, client):  # noqa: F811
    await publish(db)
    taxon = await page(client, "/taxon/216851")
    for said in ("Includes sandbox data, not part of BugSigDB: 2 of the 3 signatures counted here were curated",
                 "signatures 3 name Faecalibacterium itself 2 from sandbox", "3 studies 2 from sandbox", "New paper Sandbox, not BugSigDB",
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
    assert "IBD 2 signatures from sandbox" in await page(client, "/conditions")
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
    assert [c["n_sandbox_signatures"] for c in card["conditions"]] == [2]
    assert {s["study_id"]: s["origin"] for s in card["signatures"]} == {
        "100": "sandbox", "101": "bugsigdb", "200": "sandbox"}
    assert [t["n_sandbox_signatures"] for t in await get("/api/taxa?q=faecali")] == [2]
    condition = await get("/api/conditions/EFO:1")
    assert [condition[f"n_sandbox_{k}"] for k in ("studies", "experiments", "signatures")] == [2, 2, 2]
    assert {s["study_id"]: s["origin"] for s in condition["studies"]} == {
        "100": "sandbox", "101": "bugsigdb", "200": "sandbox"}
    assert {t["name"]: t["n_sandbox_signatures"] for t in condition["taxa"]} == {"Faecalibacterium": 2}
    [row] = await get("/api/conditions")
    assert (row["n_sandbox_studies"], row["n_sandbox_signatures"]) == (2, 2)
    groups = {g["kind"]: g["results"] for g in (await get("/api/search?q=paper"))["groups"]}
    assert {x["key"]: x["origin"] for x in groups["study"]} == {"100": "sandbox", "101": "bugsigdb", "200": "sandbox"}
    [hit] = (await get("/api/search?q=216851"))["groups"][0]["results"]
    assert hit["n_sandbox_signatures"] == 2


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


async def test_race_export_during_a_refresh(connect, pool):  # noqa: F811
    """A refresh makes the source tables anew: an export that started first on an old snapshot would be empty."""
    refresh = await connect()
    tx = refresh.transaction()
    await tx.start()
    await store_source(refresh, [upstream("101")], TRAITS)
    export = asyncio.create_task(export_rows(pool))
    assert await blocked(export)
    await rebuild(refresh)
    await tx.commit()
    sandbox, rows = await export
    assert (sandbox, rows) == ([], [upstream("101")])
    assert read_csv("".join(to_csv("x", rows))) == rows
