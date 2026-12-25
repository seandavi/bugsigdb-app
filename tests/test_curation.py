"""The curation core against a small database of its own, with real connections (`just up`)."""

import asyncio
import copy
import os
from datetime import UTC, datetime
from urllib.parse import urlsplit

import asyncpg
import pytest

from bugsigdb_app import curation, queries
from bugsigdb_app.checks import check
from bugsigdb_app.curation import Actor, Frozen, HasErrors, NotAllowed, Stale
from bugsigdb_app.load import LOCK, rebuild, store_source
from bugsigdb_app.records import HEADER, to_rows

pytestmark = pytest.mark.skipif("DATABASE_URL" not in os.environ, reason="needs Postgres: run `just test`")

ANA, BEN = Actor("Ana"), Actor("Ben")
RITA, REX = Actor("Rita", reviewer=True), Actor("Rex", reviewer=True)
DB = "bugsigdb_curation_test"

FAECALI = ("2|1239|216851", "d__Bacteria|p__Bacillota|g__Faecalibacterium")
NEW = ("2|1239|999", "d__Bacteria|p__Bacillota|g__Novelia")  # not in the upstream rows below
LINEAGE = {216851: FAECALI, 999: NEW}


def upstream(study_id: str = "100", **changes: str) -> dict[str, str]:
    return dict.fromkeys(HEADER, "NA") | {
        "BSDB ID": f"bsdb:{study_id}/1/1", "Study": f"Study {study_id}", "PMID": study_id, "DOI": f"10.1/{study_id}",
        "Title": f"Paper {study_id}", "Study design": "case-control", "Experiment": "Experiment 1",
        "Host species": "Homo sapiens", "Condition": "IBD", "EFO ID": "EFO:1", "Group 0 name": "Controls",
        "Group 1 name": "Cases", "Signature page name": "Signature 1", "Source": "Table 1",
        "Abundance in Group 1": "increased", "NCBI Taxonomy IDs": FAECALI[0], "MetaPhlAn taxon names": FAECALI[1],
    } | {k.replace("_", " "): v for k, v in changes.items()}


TRAITS = [(tax_id, "gram stain", "positive", None, None, None, 1.0, None, None) for tax_id in (216851, 999, 12345)]


async def load(conn: asyncpg.Connection, *rows: dict[str, str]) -> None:
    """What `python -m bugsigdb_app.load` does once it has fetched the exports."""
    async with conn.transaction():
        await store_source(conn, list(rows), TRAITS)
        await rebuild(conn)


def new_record(study_id: str = "200", **fields: str) -> dict:
    return {"study_id": study_id, "fields": {"title": "New paper", "design": "case-control", "pmid": study_id} | fields,
            "experiments": []}


def with_taxa(record: dict, *tax_ids: int) -> dict:
    return record | {"experiments": [{
        "n": 1, "fields": {"host_species": "Homo sapiens", "condition": "IBD", "condition_ids": "EFO:1",
                           "group0": "Controls", "group1": "Cases"},
        "signatures": [{"n": 1, "fields": {"direction": "decreased", "source": "Figure 2"},
                        "taxa": [{"tax_id": t} for t in tax_ids]}]}]}


def database_url() -> str:
    return urlsplit(os.environ["DATABASE_URL"])._replace(path=f"/{DB}").geturl()


@pytest.fixture
async def connect():
    """Opens connections to a fresh database, loaded over an older `bsdb` schema as on the public site."""
    admin = await asyncpg.connect(os.environ["DATABASE_URL"])
    await admin.execute(f"drop database if exists {DB} with (force)")
    await admin.execute(f"create database {DB}")
    opened = []

    async def connect() -> asyncpg.Connection:
        opened.append(await asyncpg.connect(database_url()))
        return opened[-1]

    conn = await connect()
    await conn.execute("create schema bsdb; create table bsdb.source_row (old text); create table bsdb.study (old text)")
    await load(conn, upstream("100"))
    yield connect
    for c in opened:
        await c.close(timeout=5)
    await admin.execute(f"drop database {DB} with (force)")
    await admin.close()


@pytest.fixture
async def db(connect):
    return await connect()


@pytest.fixture
async def pool(connect):
    async with asyncpg.create_pool(database_url(), min_size=1) as pool:
        yield pool


async def submitted(db, study_id: str = "200", *tax_ids: int, **fields: str) -> dict:
    await curation.start(db, ANA, study_id, new_record(study_id, **fields))
    await curation.save(db, ANA, study_id, with_taxa(new_record(study_id, **fields), *tax_ids or [999]), 1, LINEAGE)
    return await curation.submit(db, ANA, study_id, None, 2)


async def approved(db, study_id: str = "200", *tax_ids: int, **fields: str) -> dict:
    s = await submitted(db, study_id, *tax_ids, **fields)
    return await curation.approve(db, RITA, study_id, s["last_event"])


async def blocked(task: asyncio.Task) -> bool:
    return not (await asyncio.wait([task], timeout=0.3))[0]


async def test_a_paper_from_draft_to_published_page_and_export(pool):
    s = await curation.start(pool, ANA, "200", new_record())
    assert (s["state"], s["curator"], s["latest_version"], s["events"], s["last_event"]) == ("draft", "Ana", 1, [], None)
    record = with_taxa(new_record(), 999, 216851)
    s = await curation.save(pool, ANA, "200", record, 1, LINEAGE)
    assert (s["latest_version"], s["record"], s["lineage"]) == (2, record, LINEAGE)
    s = await curation.submit(pool, ANA, "200", None, 2, "ready")
    s = await curation.return_(pool, RITA, "200", s["last_event"], "wrong direction")
    assert s["state"] == "returned"
    record = copy.deepcopy(record)
    record["experiments"][0]["signatures"][0]["fields"]["direction"] = "increased"
    s = await curation.save(pool, ANA, "200", record, 2, LINEAGE)
    s = await curation.submit(pool, ANA, "200", s["last_event"], 3)
    assert curation.diff(s["versions"][1]["record"], s["record"]) == [
        {"path": "experiments/1/signatures/1/direction", "old": "decreased", "new": "increased"}]
    assert await queries.get_study(pool, "200") is None
    s = await curation.approve(pool, RITA, "200", s["last_event"], "good")
    assert (s["state"], s["published_version"], s["overtaken"]) == ("published", 3, False)
    assert [(e["actor"], e["from_state"], e["to_state"], e["comment"], e["version"]) for e in s["events"]] == [
        ("Ana", "draft", "submitted", "ready", 2), ("Rita", "submitted", "returned", "wrong direction", 2),
        ("Ana", "returned", "submitted", None, 3), ("Rita", "submitted", "published", "good", 3)]

    page = await queries.get_study(pool, "200")
    assert (page["origin"], page["title"], page["n_signatures"]) == ("sandbox", "New paper", 1)
    assert (await queries.get_study(pool, "100"))["origin"] == "bugsigdb"
    # a taxon BugSigDB has never used comes with its place in the tree and its traits
    card = await queries.get_taxon(pool, 999)
    assert (card["name"], card["n_increased"], len(card["traits"])) == ("Novelia", 1, 1)
    assert [t["name"] for t in card["lineage"]] == ["Bacteria", "Bacillota"]
    assert await pool.fetchval("select count(*) from bsdb.trait") == 2  # not that of 12345, which no study has

    [(_, published, lineage)] = await curation.published(pool)
    [row] = to_rows(published, lineage)
    assert list(row) == HEADER
    assert (row["BSDB ID"], row["Abundance in Group 1"], row["NCBI Taxonomy IDs"], row["DOI"]) == (
        "bsdb:200/1/1", "increased", f"{NEW[0]};{FAECALI[0]}", "NA")


async def test_a_pooled_connection_is_left_clean(pool):
    async with pool.acquire() as c:
        await approved(c)
        assert await c.fetchval("show search_path") == '"$user", public'


async def test_starting(db):
    for record in (new_record("100"), new_record("200", pmid="100"), new_record("200", doi="https://doi.org/10.1/100"),
                   new_record("200", doi="10.1/100 \n")):
        with pytest.raises(NotAllowed, match="as study 100"):
            await curation.start(db, ANA, record["study_id"], record)
    await curation.start(db, ANA, "200", new_record())
    with pytest.raises(NotAllowed, match="already being curated"):
        await curation.start(db, BEN, "200", new_record())
    with pytest.raises(NotAllowed, match="no study 300"):
        await curation.start_correction(db, ANA, "300")
    with pytest.raises(Frozen, match="Ana is already working"):
        await curation.start_correction(db, BEN, "200")
    assert await curation.get(db, "300") is None


@pytest.mark.parametrize("break_it", [
    lambda r: r.update(study_id="201"),
    lambda r: r["fields"].update(titel="typo"),
    lambda r: r["fields"].update(title=""),
    lambda r: r["experiments"].append(r["experiments"][0]),
    lambda r: r["experiments"][0]["signatures"][0]["taxa"].append({"tax_id": 5}),  # no lineage
    lambda r: r["experiments"][0]["signatures"][0]["taxa"].append({"tax_id": None, "name": "a,b"}),
    lambda r: r["experiments"][0]["signatures"][0]["taxa"].append({"tax_id": 998}),  # not a number in its lineage
    lambda r: r["experiments"][0]["signatures"][0]["taxa"].append({"tax_id": 2**31}),
    lambda r: r["experiments"][0].update(n=2**31),
    lambda r: r["experiments"][0]["signatures"][0].update(n=2**31),
    lambda r: r["experiments"][0].update(n=True),
])
async def test_records_that_could_never_be_published_are_not_saved(db, break_it):
    await curation.start(db, ANA, "200", new_record())
    record = copy.deepcopy(with_taxa(new_record(), 999))
    break_it(record)
    with pytest.raises(ValueError):
        await curation.save(db, ANA, "200", record, 1, LINEAGE | {
            998: ("bad|998", "d__Bacteria|g__X"), 2**31: (f"2|{2**31}", "d__Bacteria|g__X")})
    assert (await curation.get(db, "200"))["latest_version"] == 1


async def test_na_is_saved_as_missing(db):
    await curation.start(db, ANA, "200", new_record(title=" NA "))
    record = with_taxa(new_record(title="NA"), 999)
    record["experiments"][0]["fields"]["group0"] = "NA"
    record["experiments"][0]["signatures"][0]["fields"]["source"] = "NA"
    s = await curation.save(db, ANA, "200", record, 1, LINEAGE)
    assert [v["record"]["fields"]["title"] for v in s["versions"]] == [None, None]
    with pytest.raises(HasErrors) as e:
        await curation.submit(db, ANA, "200", None, 2)
    assert [f.path for f in e.value.findings] == ["title", "experiments/1/group0", "experiments/1/signatures/1/source"]
    s = await submitted(db, "300")
    with pytest.raises(NotAllowed, match="write a comment"):
        await curation.return_(db, RITA, "300", s["last_event"], "NA")
    with pytest.raises(ValueError, match="bad study ID"):
        await curation.start(db, ANA, "NA", new_record("NA"))


async def test_who_may_do_what_and_when(db):
    await curation.start(db, ANA, "200", new_record())
    with pytest.raises(HasErrors) as e:
        await curation.submit(db, ANA, "200", None, 1)
    assert [f.path for f in e.value.findings] == ["experiments"]
    record = with_taxa(new_record(), 999)
    with pytest.raises(NotAllowed, match="Only Ana"):
        await curation.save(db, BEN, "200", record, 1, LINEAGE)
    await curation.save(db, ANA, "200", record, 1, LINEAGE)
    with pytest.raises(NotAllowed, match="Only Ana"):
        await curation.submit(db, BEN, "200", None, 2)
    for act in (curation.approve, curation.return_):
        with pytest.raises(Frozen, match="is draft"):
            await act(db, RITA, "200", None, "x")
    event = (await curation.submit(db, ANA, "200", None, 2))["last_event"]
    for act in (curation.approve, curation.return_):
        with pytest.raises(NotAllowed, match="Only a reviewer"):
            await act(db, BEN, "200", event, "x")
    with pytest.raises(Frozen, match="submitted"):
        await curation.save(db, ANA, "200", record, 2, LINEAGE)
    with pytest.raises(Frozen, match="already submitted"):
        await curation.submit(db, ANA, "200", event, 2)
    with pytest.raises(NotAllowed, match="write a comment"):
        await curation.return_(db, RITA, "200", event, " ")
    with pytest.raises(NotAllowed, match="not being curated"):
        await curation.comment(db, BEN, "300", None, "hello")
    s = await curation.comment(db, BEN, "200", event, "hello")
    assert (s["state"], s["events"][-1]["comment"]) == ("submitted", "hello")
    s = await curation.approve(db, RITA, "200", s["last_event"])
    for act in (curation.approve, curation.return_):
        with pytest.raises(Frozen, match="is published"):
            await act(db, RITA, "200", s["last_event"], "x")
    with pytest.raises(Frozen, match="published"):
        await curation.save(db, ANA, "200", record, 2, LINEAGE)


async def test_nobody_approves_their_own_work_since_the_last_publication(db):
    await curation.start(db, REX, "200", new_record())
    await curation.save(db, REX, "200", with_taxa(new_record(), 999), 1, LINEAGE)
    event = (await curation.submit(db, REX, "200", None, 2))["last_event"]
    with pytest.raises(NotAllowed, match="someone else"):
        await curation.approve(db, REX, "200", event)
    await curation.approve(db, RITA, "200", event)
    # Ana corrects it: Rex wrote nothing since it was published, so now they may approve
    s = await curation.start_correction(db, ANA, "200")
    assert (s["state"], s["curator"], s["latest_version"], s["published_version"]) == ("draft", "Ana", 3, 2)
    record = with_taxa(new_record(title="Corrected"), 999)
    await curation.save(db, ANA, "200", record, 3, LINEAGE)
    s = await curation.submit(db, ANA, "200", s["last_event"], 4)
    assert await db.fetchval("select title from bsdb.study where study_id = '200'") == "New paper"  # until approved
    await curation.approve(db, REX, "200", s["last_event"])
    assert await db.fetchval("select title from bsdb.study where study_id = '200'") == "Corrected"


async def test_correcting_a_bugsigdb_study_until_bugsigdb_changes_it(db):
    s = await curation.start_correction(db, ANA, "100")
    assert to_rows(s["record"], s["lineage"]) == [upstream("100")]
    record = copy.deepcopy(s["record"])
    record["fields"]["title"] = "Corrected"
    await curation.save(db, ANA, "100", record, 1, LINEAGE)
    s = await curation.submit(db, ANA, "100", None, 2)
    await curation.approve(db, RITA, "100", s["last_event"])
    shown = "select title, origin from bsdb.study where study_id = '100'"
    assert tuple(await db.fetchrow(shown)) == ("Corrected", "sandbox")
    for same in ({}, {"Curation method": "Manual", "Reviewer": "Someone"},
                 {"NCBI_Taxonomy_IDs": "216851", "MetaPhlAn_taxon_names": "g__Faecalibacterium"}):
        await load(db, upstream("100", **same), upstream("101"))
        assert tuple(await db.fetchrow(shown)) == ("Corrected", "sandbox")
    await load(db, upstream("100", Quality_control_tag="Retracted paper"))
    assert tuple(await db.fetchrow(shown)) == ("Paper 100", "bugsigdb")
    await load(db, upstream("100", Title="Fixed at the source"))
    assert tuple(await db.fetchrow(shown)) == ("Fixed at the source", "bugsigdb")
    s = await curation.get(db, "100")
    assert (s["state"], s["overtaken"]) == ("published", True)
    # correcting it again starts from what BugSigDB has now, and the old correction doesn't come back
    s = await curation.start_correction(db, BEN, "100")
    assert (s["record"]["fields"]["title"], s["overtaken"], s["published_version"]) == ("Fixed at the source", False, None)
    await rebuild(db)
    assert tuple(await db.fetchrow(shown)) == ("Fixed at the source", "bugsigdb")


@pytest.mark.parametrize("theirs", [
    upstream("200"), upstream("201", PMID="200"), upstream("201", DOI="https://doi.org/10.1/NEW"),
    upstream("201", DOI="10.1/new ")])
async def test_bugsigdb_overtakes_a_study_first_curated_here(db, theirs):
    await approved(db, doi="10.1/new")
    await load(db, upstream("100"))
    assert await db.fetchval("select origin from bsdb.study where study_id = '200'") == "sandbox"
    await load(db, upstream("100"), theirs)
    assert await db.fetchval("select count(*) from bsdb.study where origin = 'sandbox'") == 0
    assert [s["overtaken"] for s in await curation.queue(db)] == [True]
    # BugSigDB dropping it again brings nothing back without another review
    await load(db, upstream("100"))
    assert await studies(db) == {"100"}
    s = await curation.start_correction(db, BEN, "200")
    assert (s["record"]["fields"]["title"], s["overtaken"], s["published_version"]) == ("New paper", False, None)
    await rebuild(db)
    assert await studies(db) == {"100"}
    s = await curation.submit(db, BEN, "200", s["last_event"], 3)
    await curation.approve(db, RITA, "200", s["last_event"])
    assert await studies(db) == {"100", "200"}


async def test_a_study_with_a_doi_typed_with_a_trailing_space_is_overtaken(db):
    await approved(db, doi="10.1/new ")
    await load(db, upstream("100"), upstream("201", DOI="10.1/new"))
    assert await db.fetchval("select count(*) from bsdb.study where origin = 'sandbox'") == 0


async def test_a_correction_stays_overtaken_when_bugsigdb_goes_back(db):
    s = await curation.start_correction(db, ANA, "100")
    record = copy.deepcopy(s["record"])
    record["fields"]["title"] = "Corrected"
    await curation.save(db, ANA, "100", record, 1, LINEAGE)
    s = await curation.submit(db, ANA, "100", None, 2)
    await curation.approve(db, RITA, "100", s["last_event"])
    # a second correction is under way when BugSigDB changes the study: approving it doesn't bring it back either
    s = await curation.start_correction(db, ANA, "100")
    shown = "select title, origin from bsdb.study where study_id = '100'"
    await load(db, upstream("100", Title="B"))
    assert tuple(await db.fetchrow(shown)) == ("B", "bugsigdb")
    await load(db, upstream("100"))
    assert tuple(await db.fetchrow(shown)) == ("Paper 100", "bugsigdb")
    s = await curation.submit(db, ANA, "100", s["last_event"], 3)
    s = await curation.approve(db, RITA, "100", s["last_event"])
    assert s["overtaken"]
    assert tuple(await db.fetchrow(shown)) == ("Paper 100", "bugsigdb")
    # only a new correction does, once approved
    s = await curation.start_correction(db, ANA, "100")
    assert (s["record"]["fields"]["title"], s["overtaken"]) == ("Paper 100", False)
    await curation.save(db, ANA, "100", record, 4, LINEAGE)
    s = await curation.submit(db, ANA, "100", s["last_event"], 5)
    assert tuple(await db.fetchrow(shown)) == ("Paper 100", "bugsigdb")
    await curation.approve(db, RITA, "100", s["last_event"])
    assert tuple(await db.fetchrow(shown)) == ("Corrected", "sandbox")


async def test_a_draft_with_a_wrong_pmid_is_not_overtaken_for_good(db):
    await curation.start(db, ANA, "200", new_record())
    s = await curation.save(db, ANA, "200", with_taxa(new_record(pmid="100"), 999), 1, LINEAGE)
    assert s["overtaken"]
    await load(db, upstream("100"))
    s = await curation.save(db, ANA, "200", with_taxa(new_record(), 999), 2, LINEAGE)
    assert not s["overtaken"]


def today() -> str:
    now = datetime.now(UTC)
    return f"{now.day} {now:%B %Y}"


CREDITS = ("Review state", "Curator", "Curated date", "State", "Revision editor", "Reviewer")


async def credits(db, study_id: str) -> dict[str, tuple]:
    """CREDITS of each row of a published study, by BSDB ID; the site must have the same."""
    [(record, lineage)] = [(r, li) for id_, r, li in await curation.published(db) if id_ == study_id]
    rows = to_rows(record, lineage)
    site = {r["bsdb_id"]: tuple(r)[1:] for r in await db.fetch(
        "select bsdb_id, curator, curated_date, state, revision_editor, reviewer from bsdb.signature where study_id = $1",
        study_id)}
    out = {r["BSDB ID"]: tuple(r[c] for c in CREDITS) for r in rows}
    assert site == {k: tuple(None if x == "NA" else x for x in v[1:]) for k, v in out.items()}
    return out


async def test_credits_of_a_study_first_curated_here(db):
    s = await approved(db)
    assert await credits(db, "200") == {"bsdb:200/1/1": ("Reviewed", "Ana", today(), "Complete", "NA", "Rita")}
    stored = s["record"]
    assert "curator" not in stored["experiments"][0]["signatures"][0]["fields"] and "review_state" not in stored["fields"]
    # a comment is not a review
    s = await curation.comment(db, BEN, "200", s["last_event"], "nice")
    # Ben changes something else, and adds a signature; whatever the draft says about who did what is ignored
    s = await curation.start_correction(db, BEN, "200")
    record = copy.deepcopy(s["record"])
    record["experiments"][0]["signatures"][0]["fields"]["curator"] = "Mallory"
    record["experiments"][0]["signatures"].append(record["experiments"][0]["signatures"][0] | {"n": 2})
    s = await curation.save(db, BEN, "200", record, 3, LINEAGE)
    s = await curation.submit(db, BEN, "200", s["last_event"], 4)
    await curation.approve(db, REX, "200", s["last_event"])
    assert await credits(db, "200") == {
        "bsdb:200/1/1": ("Reviewed", "Ana", today(), "Complete", "NA", "Rita"),
        "bsdb:200/1/2": ("Reviewed", "Ben", today(), "Complete", "Ben", "Rex")}


async def test_credits_of_a_correction(db):
    theirs = {"Curator": "Zoe", "Curated date": "10 January 2021", "State": "Complete", "Revision editor": "WikiWorks,Zoe",
              "Reviewer": "Yan", "Review state": "Incorrect"}
    rows = [upstream("100") | theirs | {"BSDB ID": f"bsdb:100/1/{n}", "Signature page name": f"Signature {n}"}
            for n in (1, 2, 3)]
    await load(db, *rows)
    s = await curation.start_correction(db, ANA, "100")
    record = copy.deepcopy(s["record"])
    one, two, three = record["experiments"][0]["signatures"]
    two["fields"]["source"] = "Table 2"
    three["taxa"] = [{"tax_id": 999}]
    record["experiments"][0]["signatures"].append(copy.deepcopy(one) | {"n": 4})
    await curation.save(db, ANA, "100", record, 1, LINEAGE)
    s = await curation.submit(db, ANA, "100", None, 2)
    await curation.approve(db, RITA, "100", s["last_event"])
    changed = ("Reviewed", "Zoe", "10 January 2021", "Complete", "Ana,WikiWorks,Zoe", "Rita")
    assert await credits(db, "100") == {
        "bsdb:100/1/1": ("Reviewed", "Zoe", "10 January 2021", "Complete", "WikiWorks,Zoe", "Yan"),
        "bsdb:100/1/2": changed, "bsdb:100/1/3": changed,
        "bsdb:100/1/4": ("Reviewed", "Ana", today(), "Complete", "Ana", "Rita")}
    # overtaken, then corrected again from what BugSigDB has now: the first correction leaves no credits
    await load(db, *(r | {"Title": "B"} for r in rows))
    s = await curation.start_correction(db, BEN, "100")
    record = copy.deepcopy(s["record"])
    record["experiments"][0]["signatures"][0]["fields"]["source"] = "Table 9"
    s = await curation.save(db, BEN, "100", record, 3, LINEAGE)
    s = await curation.submit(db, BEN, "100", s["last_event"], 4)
    await curation.approve(db, REX, "100", s["last_event"])
    assert [c[4:] for c in (await credits(db, "100")).values()] == [
        ("Ben,WikiWorks,Zoe", "Rex"), ("WikiWorks,Zoe", "Yan"), ("WikiWorks,Zoe", "Yan")]


async def test_an_unchanged_signature_has_bugsigdbs_current_reviewer(db):
    old = [upstream("100", Reviewer="Yan"), upstream("100", Reviewer="Yan", **{
        "BSDB ID": "bsdb:100/1/2", "Signature page name": "Signature 2", "Abundance in Group 1": "decreased"})]
    await load(db, *old)
    s = await curation.start_correction(db, ANA, "100")
    s["record"]["fields"]["title"] = "Better title"
    await curation.save(db, ANA, "100", s["record"], 1, s["lineage"])
    s = await curation.submit(db, ANA, "100", None, 2)
    await load(db, *(r | {"Reviewer": "Zoe"} for r in old))  # not a change of content
    await curation.approve(db, RITA, "100", s["last_event"])
    (_, record, _), = await curation.published(db)
    assert record["fields"]["title"] == "Better title"
    assert [x["fields"]["reviewer"] for x in record["experiments"][0]["signatures"]] == ["Zoe", "Zoe"]


async def test_an_overtaken_study_is_not_revived_while_bugsigdb_has_the_paper_under_another_id(db):
    await approved(db, "200", doi="10.1/same")
    await load(db, upstream("201", DOI="10.1/same", **{"Quality control tag": "Retracted paper"}))
    with pytest.raises(NotAllowed, match="201"):
        await curation.start_correction(db, ANA, "200")


async def test_an_undecided_name_never_reaches_a_reviewer(db):
    await curation.start(db, ANA, "200", new_record())
    record = with_taxa(new_record(), 999)
    odd = {"tax_id": None, "name": "odd", "undecided": True}
    record["experiments"][0]["signatures"][0]["taxa"].append(odd)
    s = await curation.save(db, ANA, "200", record, 1, LINEAGE)
    assert s["record"] == record
    with pytest.raises(HasErrors, match="1 error"):
        await curation.submit(db, ANA, "200", None, 2)
    # keeping it is only a warning, and the export has it as BugSigDB writes such names
    del odd["undecided"]
    await curation.save(db, ANA, "200", record, 2, LINEAGE)
    s = await curation.submit(db, ANA, "200", None, 3)
    await curation.approve(db, RITA, "200", s["last_event"])
    [(_, published, lineage)] = await curation.published(db)
    [row] = to_rows(published, lineage)
    assert (row["NCBI Taxonomy IDs"], row["MetaPhlAn taxon names"]) == (NEW[0] + ";", NEW[1] + ",odd")


async def test_a_name_with_its_lineage_but_no_id_survives_a_correction(db):
    """The dump can have such a name: it is one taxon, not two."""
    theirs = upstream("100", NCBI_Taxonomy_IDs=FAECALI[0] + ";", MetaPhlAn_taxon_names=FAECALI[1] + ",g__Unknown|s__Unknown species")
    await load(db, theirs)
    s = await curation.start_correction(db, ANA, "100")
    s["record"]["fields"]["title"] = "Corrected"
    await curation.save(db, ANA, "100", s["record"], 1, s["lineage"])
    s = await curation.submit(db, ANA, "100", None, 2)
    await curation.approve(db, RITA, "100", s["last_event"])
    [(_, published, lineage)] = await curation.published(db)
    assert to_rows(published, lineage)[0]["MetaPhlAn taxon names"] == theirs["MetaPhlAn taxon names"]


async def test_discarding_a_study_never_published_here(db):
    await curation.start(db, ANA, "200", new_record())
    s = await curation.save(db, ANA, "200", with_taxa(new_record(), 999), 1, LINEAGE)
    with pytest.raises(NotAllowed, match="Only Ana"):
        await curation.discard(db, REX, "200", None, 2)
    with pytest.raises(Stale):
        await curation.discard(db, ANA, "200", None, 1)
    s = await curation.submit(db, ANA, "200", None, 2)
    with pytest.raises(Frozen, match="submitted"):
        await curation.discard(db, ANA, "200", s["last_event"], 2)
    s = await curation.return_(db, RITA, "200", s["last_event"], "not this paper")
    with pytest.raises(Stale):
        await curation.discard(db, ANA, "200", None, 2)
    assert await curation.discard(db, ANA, "200", s["last_event"], 2) is None
    assert (await curation.get(db, "200"), await curation.queue(db)) == (None, [])
    assert await db.fetchval("select (select count(*) from curation.version) + (select count(*) from curation.event)") == 0
    assert (await curation.start(db, BEN, "200", new_record()))["latest_version"] == 1  # anyone can start it again
    # a correction that BugSigDB overtook: gone too, and the next one starts from what BugSigDB has now
    await curation.start_correction(db, ANA, "100")
    await load(db, upstream("100", Title="B"))
    assert (await curation.get(db, "100"))["overtaken"]
    assert await curation.discard(db, ANA, "100", None, 1) is None
    s = await curation.start_correction(db, ANA, "100")
    assert (s["record"]["fields"]["title"], s["overtaken"]) == ("B", False)


async def test_discarding_a_correction_of_a_published_study(db):
    s = await approved(db)
    before = await credits(db, "200")
    with pytest.raises(Frozen, match="no draft"):
        await curation.discard(db, ANA, "200", s["last_event"], 2)
    s = await curation.start_correction(db, REX, "200")
    s = await curation.save(db, REX, "200", with_taxa(new_record(title="Worse"), 216851), 3, LINEAGE)
    s = await curation.discard(db, REX, "200", s["last_event"], 4)
    assert (s["state"], s["overtaken"], s["record"]["fields"]["title"]) == ("published", False, "New paper")
    assert [v["record"]["fields"]["title"] for v in s["versions"]] == ["New paper", "New paper", "New paper", "Worse", "New paper"]
    assert [(e["actor"], e["from_state"], e["to_state"]) for e in s["events"]][2:] == [("Rex", "draft", "published")]
    # nothing changes for readers, now or after a rebuild, nor who gets credit
    await rebuild(db)
    assert await credits(db, "200") == before
    assert await db.fetchval("select title from bsdb.study where study_id = '200'") == "New paper"
    # Rex wrote nothing of the next correction, so they can approve it
    s = await curation.start_correction(db, BEN, "200")
    assert s["record"]["fields"]["title"] == "New paper"
    s = await curation.save(db, BEN, "200", with_taxa(new_record(), 216851), 6, LINEAGE)
    s = await curation.submit(db, BEN, "200", s["last_event"], 7)
    await curation.approve(db, REX, "200", s["last_event"])
    assert await credits(db, "200") == {"bsdb:200/1/1": ("Reviewed", "Ana", today(), "Complete", "Ben", "Rex")}


async def test_discarding_brings_no_overtaken_publication_back(db):
    await approved(db)
    await load(db, upstream("100"), upstream("200", Title="Theirs"))
    for _ in range(2):
        s = await curation.start_correction(db, ANA, "200")
        assert (s["record"]["fields"]["title"], s["overtaken"]) == ("Theirs", False)
        s = await curation.discard(db, ANA, "200", s["last_event"], s["latest_version"])
        assert (s["state"], s["overtaken"], s["record"]["fields"]["title"]) == ("published", True, "New paper")
        await rebuild(db)
        assert await db.fetchval("select title from bsdb.study where study_id = '200'") == "Theirs"
    # a second correction under way when BugSigDB overtakes the first
    s = await curation.start_correction(db, ANA, "100")
    s = await curation.submit(db, ANA, "100", None, 1)
    s = await curation.approve(db, RITA, "100", s["last_event"])
    s = await curation.start_correction(db, ANA, "100")
    await load(db, upstream("100", Title="B"))
    s = await curation.discard(db, ANA, "100", s["last_event"], 2)
    assert (s["state"], s["overtaken"]) == ("published", True)
    assert (await curation.start_correction(db, ANA, "100"))["record"]["fields"]["title"] == "B"


async def test_credits_after_discarding_what_was_to_replace_an_overtaken_publication(db):
    await db.execute("alter table curation.study drop column if exists published_upstream_version")
    await rebuild(db)  # as the first load after an update does
    await approved(db)
    await load(db, upstream("100"), upstream("200", Curator="Zoe"))
    s = await curation.start_correction(db, BEN, "200")
    await curation.discard(db, BEN, "200", s["last_event"], 3)
    # BugSigDB drops it, so the next correction starts from what Ana wrote
    await load(db, upstream("100"))
    s = await curation.start_correction(db, BEN, "200")
    s = await curation.save(db, BEN, "200", with_taxa(new_record(), 216851), 5, LINEAGE)
    s = await curation.submit(db, BEN, "200", s["last_event"], 6)
    await curation.approve(db, REX, "200", s["last_event"])
    assert await credits(db, "200") == {"bsdb:200/1/1": ("Reviewed", "Ana", today(), "Complete", "Ben", "Rex")}


async def test_queue_filters(db):
    await submitted(db)
    await curation.start(db, BEN, "300", new_record("300"))
    assert [s["study_id"] for s in await curation.queue(db)] == ["200", "300"]
    assert [s["study_id"] for s in await curation.queue(db, state="submitted")] == ["200"]
    assert [s["study_id"] for s in await curation.queue(db, curator="Ben")] == ["300"]


async def test_a_failed_build_publishes_nothing(db, monkeypatch):
    s = await submitted(db)
    monkeypatch.setattr("bugsigdb_app.load.POST", "select 1/0")
    with pytest.raises(asyncpg.DivisionByZeroError):
        await curation.approve(db, RITA, "200", s["last_event"])
    s = await curation.get(db, "200")
    assert (s["state"], s["published_version"], len(s["events"])) == ("submitted", None, 1)
    assert await db.fetchval("select count(*) from bsdb.study") == 1


async def test_race_refresh_then_approval(connect):
    refresh, reviewer = await connect(), await connect()
    s = await submitted(reviewer)
    tx = refresh.transaction()
    await tx.start()
    await load(refresh, upstream("100"), upstream("101"))
    approval = asyncio.create_task(curation.approve(reviewer, RITA, "200", s["last_event"]))
    assert await blocked(approval)
    await tx.commit()
    await approval
    assert await studies(reviewer) == {"100", "101", "200"}


async def test_race_approval_then_refresh(connect):
    refresh, reviewer = await connect(), await connect()
    s = await submitted(reviewer)
    tx = reviewer.transaction()
    await tx.start()
    await curation.approve(reviewer, RITA, "200", s["last_event"])
    loading = asyncio.create_task(load(refresh, upstream("100"), upstream("101")))
    assert await blocked(loading)
    await tx.commit()
    await loading
    assert await studies(reviewer) == {"100", "101", "200"}


async def test_race_two_studies_approved_during_a_refresh(connect):
    """All three have read what is published before any of them swaps in its result, unless they take turns."""
    refresh, one, two = await connect(), await connect(), await connect()
    a, b = await submitted(one, "200"), await submitted(one, "300")
    await asyncio.gather(curation.approve(one, RITA, "200", a["last_event"]), rebuild(refresh),
                         curation.approve(two, REX, "300", b["last_event"]))
    assert await studies(one) == {"100", "200", "300"}


@pytest.mark.parametrize("act", ["save", "comment"])
async def test_race_a_refresh_overtakes_a_study_someone_is_working_on(connect, act):
    """Each locks the study's row and reads what the refresh replaces: without a common order that is a deadlock."""
    refresh, curator = await connect(), await connect()
    s = await curation.start_correction(curator, ANA, "100")
    s = await curation.submit(curator, ANA, "100", None, 1)
    s = await curation.approve(curator, RITA, "100", s["last_event"])
    if act == "save":
        s = await curation.start_correction(curator, ANA, "100")
    tx = refresh.transaction()
    await tx.start()
    await store_source(refresh, [upstream("100", Title="B")], TRAITS)
    task = asyncio.create_task({
        "save": lambda: curation.save(curator, ANA, "100", s["record"], 2, s["lineage"]),
        "comment": lambda: curation.comment(curator, ANA, "100", s["last_event"], "hello")}[act]())
    assert await blocked(task)
    await rebuild(refresh)
    await tx.commit()
    s = await task
    assert (s["overtaken"], s["record"]["fields"]["title"]) == (True, "Paper 100")


async def test_race_correcting_an_overtaken_study_during_a_rebuild(connect):
    refresh, curator = await connect(), await connect()
    s = await curation.start_correction(curator, ANA, "100")
    s = await curation.submit(curator, ANA, "100", None, 1)
    await curation.approve(curator, RITA, "100", s["last_event"])
    await load(refresh, upstream("100", Title="B"))
    tx = refresh.transaction()
    await tx.start()
    await refresh.execute(LOCK)
    await refresh.execute("lock table bsdb.source_row in access exclusive mode")  # as the first step of SWAP does
    correction = asyncio.create_task(curation.start_correction(curator, BEN, "100"))
    assert await blocked(correction)
    await rebuild(refresh)
    await tx.commit()
    assert (await correction)["record"]["fields"]["title"] == "B"


async def studies(conn) -> set[str]:
    return {r["study_id"] for r in await conn.fetch("select study_id from bsdb.study")}


async def test_race_two_saves(connect):
    one, two = await connect(), await connect()
    await curation.start(one, ANA, "200", new_record())
    tx = one.transaction()
    await tx.start()
    await curation.save(one, ANA, "200", new_record(title="First"), 1, {})
    second = asyncio.create_task(curation.save(two, ANA, "200", new_record(title="Second"), 1, {}))
    assert await blocked(second)
    await tx.commit()
    with pytest.raises(Stale) as e:
        await second
    assert [(v["n"], v["record"]["fields"]["title"]) for v in e.value.since] == [(2, "First")]
    assert (await curation.get(two, "200"))["record"]["fields"]["title"] == "First"


async def test_race_two_starts(connect):
    one, two = await connect(), await connect()
    results = await asyncio.gather(curation.start_correction(one, ANA, "100"), curation.start_correction(two, BEN, "100"),
                                   return_exceptions=True)
    assert sorted(type(r).__name__ for r in results) in (["NotAllowed", "dict"], ["Frozen", "dict"])
    assert len((await curation.get(one, "100"))["versions"]) == 1


async def test_stale_approval_after_a_resubmission(connect):
    slow, other = await connect(), await connect()
    seen = await submitted(other)
    s = await curation.return_(other, REX, "200", seen["last_event"], "check the title")
    await curation.save(other, ANA, "200", with_taxa(new_record(title="Changed"), 999), 2, LINEAGE)
    await curation.submit(other, ANA, "200", s["last_event"], 3)
    with pytest.raises(Stale) as e:
        await curation.approve(slow, RITA, "200", seen["last_event"])
    assert [(x["actor"], x["to_state"]) for x in e.value.since] == [("Rex", "returned"), ("Ana", "submitted")]
    assert (await curation.get(slow, "200"))["published_version"] is None


async def test_stale_submit_after_a_save_in_another_tab(db):
    await curation.start(db, ANA, "200", new_record())
    await curation.save(db, ANA, "200", with_taxa(new_record(), 999), 1, LINEAGE)
    await curation.save(db, ANA, "200", with_taxa(new_record(title="Other tab"), 999), 2, LINEAGE)
    with pytest.raises(Stale) as e:
        await curation.submit(db, ANA, "200", None, 2)
    assert [(v["n"], v["record"]["fields"]["title"]) for v in e.value.since] == [(3, "Other tab")]
    assert (await curation.get(db, "200"))["state"] == "draft"


async def test_race_two_approvals(connect):
    one, two = await connect(), await connect()
    event = (await submitted(one))["last_event"]
    results = await asyncio.gather(curation.approve(one, RITA, "200", event), curation.approve(two, REX, "200", event),
                                   return_exceptions=True)
    assert sorted(type(r).__name__ for r in results) == ["Stale", "dict"]


def test_diff():
    old = with_taxa(new_record(), 999, 216851, 216851)
    new = copy.deepcopy(old)
    new["fields"]["title"] = "Other"
    new["experiments"][0]["fields"]["shannon"] = "increased"
    new["experiments"][0]["signatures"][0]["taxa"] = [{"tax_id": 216851}, {"tax_id": 5}]
    added = copy.deepcopy(old["experiments"][0]) | {"n": 2}
    new["experiments"].append(added)
    assert curation.diff(old, old) == []
    assert curation.diff(old, new) == [
        {"path": "title", "old": "New paper", "new": "Other"},
        {"path": "experiments/2", "old": None, "new": added},
        {"path": "experiments/1/shannon", "old": None, "new": "increased"},
        {"path": "experiments/1/signatures/1/taxa", "added": [{"tax_id": 5}],
         "removed": [{"tax_id": 999}, {"tax_id": 216851}]}]


def test_the_test_record_only_has_warnings():
    assert {f.level for f in check(with_taxa(new_record(), 999))} == {"warning"}
