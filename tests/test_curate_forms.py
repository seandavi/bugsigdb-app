"""Reading the curation forms, without a browser. The pages themselves are tested in test_curate_browser."""

import copy
import json
import os
from datetime import UTC, datetime
from html.parser import HTMLParser
from types import SimpleNamespace
from urllib.parse import urlencode

import asyncpg
import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from bugsigdb_app import curate_forms, curate_web, curation, papers
from bugsigdb_app.curate_forms import Form, Typed
from bugsigdb_app.curation import Actor
from bugsigdb_app.load import parse_bsdb_id
from bugsigdb_app.records import from_rows, lineages

needs_data = pytest.mark.skipif("DATABASE_URL" not in os.environ, reason="needs a loaded database: run `just test`")


class Controls(HTMLParser):
    """What a browser would post from the page if nobody touched it."""

    def __init__(self, page: str):
        super().__init__()
        self.pairs, self.select, self.text = [], None, None
        self.feed(page)

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "input" and a.get("name") and (a.get("type") not in ("checkbox", "radio") or "checked" in a):
            self.pairs.append((a["name"], a.get("value") or ""))
        elif tag == "select":
            self.select = [a["name"], None]
        elif tag == "option" and self.select and (self.select[1] is None or "selected" in a):
            self.select[1] = a["value"]
        elif tag == "textarea":
            self.text = [a["name"], ""]

    def handle_data(self, data):
        if self.text:
            self.text[1] += data

    def handle_endtag(self, tag):
        if tag == "select":
            self.pairs.append(tuple(self.select))
            self.select = None
        elif tag == "textarea":
            self.pairs.append((self.text[0], self.text[1].removeprefix("\n").replace("\n", "\r\n")))
            self.text = None


@needs_data
async def test_saving_an_untouched_form_changes_nothing(monkeypatch):
    """For real studies of BugSigDB: 1 in 25 of them, or as many as EVERY says (1: all, a few minutes)."""
    async def no_match(db, names):
        return [{"input": n, "status": "none", "candidates": [], "cut": False} for n in names]

    async def no_lists(db):
        return {}

    monkeypatch.setattr(curate_web, "allowed", no_lists)  # CI does not load the vocabularies
    monkeypatch.setattr(curate_forms.vocab, "match_taxa", no_match)
    conn = await asyncpg.connect(os.environ["DATABASE_URL"])
    try:
        rows: dict[str, list] = {}
        for r in await conn.fetch("select bsdb_id, row from bsdb.source_row order by ord"):
            rows.setdefault(parse_bsdb_id(r["bsdb_id"])[0], []).append(json.loads(r["row"]))
    finally:
        await conn.close()
    ana = Actor("Ana")
    request = Request({"type": "http", "method": "GET", "path": "/", "headers": [], "query_string": b"",
                       "app": SimpleNamespace(state=SimpleNamespace(pool=None))})
    checked = 0
    for study_id in list(rows)[::int(os.environ.get("EVERY", "25"))]:
        record, lineage = from_rows(rows[study_id])[study_id], lineages(rows[study_id])
        for s in [s for e in record["experiments"] for s in e["signatures"]][:1]:  # some dumps have such names too
            s["taxa"].append({"tax_id": None, "name": "g__Unknown|s__Unknown species"})
        study = {"study_id": study_id, "record": record, "lineage": lineage, "latest_version": 1,
                 "versions": [{"n": 1, "at": datetime.now(UTC), "record": record, "lineage": lineage}]}
        page = await curate_web._paper_page(request, ana, record["fields"], study)
        form = Form(urlencode(Controls(page.body.decode()).pairs))
        new = copy.deepcopy(record)
        new["fields"] = await curate_forms.read_fields(None, curate_forms.PAPER, record["fields"], form, Typed())
        new["experiments"] = []
        for e in record["experiments"]:
            page = await curate_web._experiment_page(request, study, ana, str(e["n"]), e, Typed(), [])
            form = Form(urlencode(Controls(page.body.decode()).pairs))
            again, typed = await curate_forms.read_experiment(None, e, form)
            assert (typed.asks, typed.unseen) == ({}, set())
            new["experiments"].append(again)
            checked += 1
        assert curation.diff(record, new) == [], study_id
    assert checked


def experiment(*signatures: dict, **fields: str) -> dict:
    return {"n": 1, "fields": {"group0": "Controls", "n0": "22"} | fields, "signatures": list(signatures)}


def taxa(n: int, *tax_ids: int, **fields: str) -> dict:
    return {"n": n, "fields": {"direction": "increased"} | fields, "taxa": [{"tax_id": t} for t in tax_ids]}


@pytest.mark.parametrize("mine, theirs, merged, asked", [
    # each changed something else
    (experiment(taxa(1, 1), group0="A"), experiment(taxa(1, 1, 2), n0="23"), experiment(taxa(1, 1, 2), group0="A", n0="23"), []),
    # the same change twice, and the taxa in another order
    (experiment(taxa(1, 3, 2), n0="23"), experiment(taxa(1, 2, 3), n0="23"), experiment(taxa(1, 2, 3), n0="23"), []),
    # different changes of the same field, or of the same list
    (experiment(taxa(1, 1), n0="24"), experiment(taxa(1, 1), n0="23"), experiment(taxa(1, 1), n0="24"), ["n0"]),
    (experiment(taxa(1, 1, 2)), experiment(taxa(1, 1, 3)), experiment(taxa(1, 1, 2)), ["signatures/1/taxa"]),
    # a name and its ID are one value
    (experiment(taxa(1, 1), condition="A", condition_ids="EFO:1"), experiment(taxa(1, 1), condition="B", condition_ids="EFO:2"),
     experiment(taxa(1, 1), condition="A", condition_ids="EFO:1"), ["condition"]),
    # each added a signature: both stay
    (experiment(taxa(1, 1), taxa(2, 2)), experiment(taxa(1, 1), taxa(2, 3)), experiment(taxa(1, 1), taxa(2, 3), taxa(3, 2)), []),
    (experiment(taxa(1, 1), taxa(2, 2)), experiment(taxa(1, 1), taxa(2, 2)), experiment(taxa(1, 1), taxa(2, 2)), []),
    # it was removed there: no question unless it was changed here
    (experiment(taxa(1, 1), n0="23"), experiment(), experiment(n0="23"), []),
    (experiment(taxa(1, 1, 2)), experiment(), experiment(taxa(1, 1, 2)), ["signatures/1"]),
])
def test_merge(mine, theirs, merged, asked):
    base = experiment(taxa(1, 1))
    typed = Typed(rows={s["n"]: [] for s in mine["signatures"]})
    assert curate_forms.merge(base, copy.deepcopy(mine), theirs, Form(""), typed) == (merged, asked)
    # asked again until there is an answer
    question = [("conflict", path) for path in asked]
    for answer, result in ((None, (merged, asked)), ("mine", (merged, [])), ("theirs", (theirs, []))) if asked else ():
        form = Form(urlencode(question + [(f"keep.{path}", answer) for path in asked if answer]))
        assert curate_forms.merge(theirs, copy.deepcopy(merged), theirs, form, copy.deepcopy(typed)) == result


def test_merge_a_removal():
    base, mine = experiment(taxa(1, 1)), experiment(taxa(1, 1, 5))
    for theirs, asked in ((base, []), (experiment(taxa(1, 1, 2)), ["signatures/1"])):
        typed = Typed(removed={1})
        e, open_ = curate_forms.merge(base, mine, theirs, Form(""), typed)
        assert (open_, typed.removed, e) == (asked, {1}, theirs if asked else mine)
    typed = Typed(removed={1})
    form = Form(urlencode([("conflict", "signatures/1"), ("keep.signatures/1", "theirs")]))
    assert curate_forms.merge(theirs, theirs, theirs, form, typed) == (theirs, [])
    assert not typed.removed


@pytest.mark.parametrize("mine, shown, now, removed, asked", [
    (experiment(n0="24"), experiment(n0="23"), experiment(n0="25"), set(), "n0"),
    (experiment(n0="23"), experiment(n0="23"), experiment(n0="25"), set(), "n0"),  # typed what was shown, too
    (experiment(taxa(1, 1, 2)), experiment(taxa(1, 1, 3)), experiment(taxa(1, 1, 4)), set(), "signatures/1/taxa"),
    # removed there, and then put back; removed here, and then changed or removed there
    (experiment(taxa(1, 1, 2)), experiment(), experiment(taxa(1, 1, 3)), set(), "signatures/1"),
    (experiment(taxa(1, 1, 2)), experiment(taxa(1, 1, 2)), experiment(taxa(1, 1, 3)), {1}, "signatures/1"),
    (experiment(taxa(1, 1, 2)), experiment(taxa(1, 1, 2)), experiment(), {1}, "signatures/1"),
])
def test_merge_asks_again_if_the_other_tabs_value_is_not_the_one_shown(mine, shown, now, removed, asked):
    typed = Typed(rows={1: []}, removed=removed)
    form = Form(urlencode([("conflict", asked), (f"keep.{asked}", "theirs")]))
    e, open_ = curate_forms.merge(shown, copy.deepcopy(mine), now, form, typed)
    assert open_ == [asked]
    # what the new question shows as theirs is what the same answer takes then
    assert curate_forms.merge(now, e, now, form, typed) == (now, [])


def test_merge_keeps_mine_where_it_is_what_was_shown_as_theirs():
    mine, form = experiment(n0="23"), Form(urlencode([("conflict", "n0"), ("keep.n0", "mine")]))
    assert curate_forms.merge(experiment(n0="23"), mine, experiment(n0="25"), form, Typed()) == (mine, ["n0"])


async def test_a_name_without_an_id_keeps_its_exact_text(monkeypatch):
    async def no_match(db, names):
        return [{"input": n, "status": "none", "candidates": [], "cut": False} for n in names]

    monkeypatch.setattr(curate_forms.vocab, "match_taxa", no_match)
    name = "g__Unknown|s__Unknown species"
    old = [{"tax_id": None, "name": name}, {"tax_id": None, "name": "a", "undecided": True}]
    typed = Typed()
    form = Form(urlencode([("s1.t.1", f"keep|{name}"), ("s1.t.2", "keep|a"), ("s1.paste", "f__B|g__C")]))
    assert await curate_forms.read_taxa(None, old, form, 1, typed) == [
        {"tax_id": None, "name": name}, {"tax_id": None, "name": "a"}, {"tax_id": None, "name": "g__C", "undecided": True}]
    assert [r["written"] for r in await curate_forms.rows(None, old)] == [name, "a"]
    assert curate_forms.last_level(name) == "s__Unknown species"


@pytest.mark.parametrize("text, paper", [
    ("12345678", {"pmid": "12345678"}), (" PMID: 0123 ", {"pmid": "123"}),
    ("https://pubmed.ncbi.nlm.nih.gov/12345678/", {"pmid": "12345678"}),
    ("https://doi.org/10.1234/a.b-c?x=1", {"doi": "10.1234/a.b-c"}), ("doi:10.1234/abc.", {"doi": "10.1234/abc"}),
    ("PMC123456", None), ("asthma", None), ("", None), ("0", None)])
def test_identify_a_paper(text, paper):
    assert papers.identify(text) == paper


def test_a_citation_is_written_as_bugsigdb_does():
    assert papers.citation({
        "pmid": "1", "title": "An invented <i>title</i>.", "pubYear": "2026", "journalInfo": {"journal": {"title": "J"}},
        "authorList": {"author": [{"lastName": "van Noone", "initials": "AB"}, {"collectiveName": "The Group"}]},
        "keywordList": {"keyword": ["b", "a"]}}) == {
        "pmid": "1", "doi": None, "title": "An invented <i>title</i>", "authors": "van Noone A.B., The Group",
        "journal": "J", "year": "2026", "keywords": "a, b"}
    assert papers.citation({"doi": "10.1/x"})["title"] is None


def test_a_pasted_table_gives_its_first_column():
    assert curate_forms._lines("Taxon A\t0.1\n\n  \tB b\t2\r\ng__\nC, D\n") == ["Taxon A", "B b", "C", "D"]


def test_only_this_site_can_post_and_only_the_server_says_who():
    app = FastAPI()
    app.include_router(curate_web.router)
    client = TestClient(app, follow_redirects=False)
    ana = {"person": "Ana", "next": "/curate/study/1"}
    for headers in ({}, {"origin": "https://evil.example"}, {"sec-fetch-site": "cross-site", "origin": "http://testserver"},
                    {"sec-fetch-site": "same-site"}):
        assert client.post("/curate/person", data=ana, headers=headers).status_code == 403
    r = client.post("/curate/person", data=ana, headers={"sec-fetch-site": "same-origin"})
    assert (r.status_code, r.headers["location"]) == (303, "/curate/study/1")
    assert "HttpOnly" in r.headers["set-cookie"] and "SameSite=lax" in r.headers["set-cookie"]
    signed = r.cookies[curate_web.COOKIE]
    here = {"origin": "http://testserver"}  # what a browser sends where it leaves out sec-fetch-site: plain http
    assert client.post("/curate/person", data=ana | {"next": "//evil.example"}, headers=here).headers["location"] == "/curate"
    for cookie, who in ((signed, "Ana"), ("Ana", None), (signed.replace("Ana", "Rita"), None), ("", None)):
        found = curate_web.person(Request({"type": "http", "headers": [(b"cookie", f"{curate_web.COOKIE}={cookie}".encode())]}))
        assert (found and found.name) == who
    client.cookies.clear()
    assert client.get("/curate/study/1").headers["location"] == "/curate?next=/curate/study/1"


@needs_data
def test_the_public_site_has_no_curation_pages(monkeypatch):
    monkeypatch.delenv("CURATION", raising=False)
    from bugsigdb_app.app import app
    client = TestClient(app)  # not started: its MCP server can only start once, in test_pages
    assert client.get("/curate").status_code == 404
    assert client.post("/curate/person", data={"person": "Ana"}).status_code == 404


def test_a_form_opened_in_a_discarded_correction_is_not_for_the_next_one():
    versions = [{"n": n, "at": datetime(2026, 1, n, tzinfo=UTC)} for n in range(1, 6)]
    # published as 2, corrected as 3, discarded (4 is 2 again), corrected again as 5
    events = [{"version": 2, "from_state": "submitted", "to_state": "published"},
              {"version": 4, "from_state": "draft", "to_state": "published"}]

    def opened(n: int):
        return curate_web.opened({"versions": versions, "events": events},
                                 Form(urlencode({"version": curate_web.version_token(versions[n - 1])})))

    assert opened(3) is None
    assert opened(5) == versions[4]
