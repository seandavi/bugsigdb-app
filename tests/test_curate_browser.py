"""Charter tasks 1 to 7 in a real browser, on the tiny vocabularies of test_vocab and papers that do not exist.

Needs `uv run playwright install chromium` once.
"""

import asyncio
import os
import re
import socket
import subprocess
import sys
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor

import asyncpg
import pytest
from playwright.sync_api import Browser, Page, expect, sync_playwright
from test_curation import load, upstream
from test_vocab import build_vocab, execute, new_database

pytestmark = pytest.mark.skipif("DATABASE_URL" not in os.environ, reason="needs Postgres: run `just test`")

SERVE = """
import sys, uvicorn
from bugsigdb_app import papers

PAPERS = {p: {"pmid": p, "doi": f"10.1234/{p}", "title": f"An invented paper about asthma, number {p}",
              "authors": "Nobody A., Noone B.C.", "journal": "Journal of invented results", "year": "2026", "keywords": None}
          for p in ("90000001", "90000002", "90000003", "90000004", "90000005")}

async def lookup(paper):
    if paper.get("pmid") == "90000009":
        raise papers.Unavailable
    return PAPERS.get(paper.get("pmid"))

papers.lookup = lookup
from bugsigdb_app.app import app
uvicorn.run(app, port=int(sys.argv[1]), log_level="warning")
"""

VALUES = {"Statistical test": "LEfSe", "Sequencing type": "16S", "Sequencing platform": "Illumina", "Matched on": "age",
          "Confounders controlled for": "sex", "Location of subjects": "China", "Body site": "Feces",
          "UBERON ID": "UBERON:0001988"}


async def prepare(url: str) -> None:
    conn = await asyncpg.connect(url)
    try:
        await load(conn, upstream("100") | VALUES)
    finally:
        await conn.close()


@pytest.fixture(scope="module")
def database(tmp_path_factory):
    with new_database() as url:
        asyncio.run(prepare(url))
        build_vocab(tmp_path_factory.mktemp("vocab"), url)
        yield url


@pytest.fixture(scope="module")
def site(database):
    """The address of an app of its own."""
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    server = subprocess.Popen([sys.executable, "-c", SERVE, str(port)],
                              env=os.environ | {"DATABASE_URL": database, "CURATION": "1"})
    try:
        for _ in range(100):
            try:
                urllib.request.urlopen(f"http://127.0.0.1:{port}/healthz")
                break
            except OSError:
                time.sleep(0.1)
        yield f"http://127.0.0.1:{port}"
    finally:
        server.terminate()
        server.wait()


@pytest.fixture(scope="module")
def browser():
    with sync_playwright() as p:
        browser = p.chromium.launch()
        yield browser
        browser.close()


def as_person(browser: Browser, site: str, name: str, **options) -> Page:
    page = browser.new_context(base_url=site, **options).new_page()
    page.set_default_timeout(8000)
    page.on("dialog", lambda d: d.accept())
    page.goto("/curate")
    page.get_by_role("button", name=name).click()
    expect(page.get_by_role("heading", name="Curate a paper")).to_be_visible()
    return page


def start(page: Page, pmid: str) -> None:
    page.goto("/curate")
    page.get_by_label("Start with the paper’s PMID or DOI").fill(pmid)
    page.get_by_role("button", name="Find the paper").click()
    expect(page.get_by_text("An invented paper about asthma").first).to_be_visible()
    pick(page, "Study design", "case-control")
    page.get_by_role("button", name="Start curating this paper").click()


def pick(page: Page, label: str, typed: str) -> None:
    """With the keyboard alone: type, wait for the list, Enter."""
    box = page.get_by_label(label, exact=True)
    box.focus()
    page.keyboard.type(typed)
    expect(box).to_have_attribute("aria-activedescendant", re.compile("list-0"))
    page.keyboard.press("Enter")
    expect(box).to_have_value("")


def add_experiment(page: Page, higher: str = "Faecalibacterium", lower: str = "Nitrospira") -> None:
    page.get_by_role("link", name="Add the first experiment").click()
    page.get_by_label("Group 1: the group of interest").fill("Cases")
    page.get_by_label("Group 0: the reference").fill("Controls")
    page.get_by_label("Number of subjects in group 1").fill("20")
    page.get_by_label("Number of subjects in group 0").fill("22")
    pick(page, "Host species", "human")
    pick(page, "Body site", "stool")
    pick(page, "Condition", "bronchial")
    for n, taxon in ((1, higher), (2, lower)):
        block = page.get_by_role("group", name=f"Signature {n}")
        block.get_by_label("Where in the paper").fill("Table 1")
        block.get_by_label("Paste a list, one name per line").fill(taxon)


def save(page: Page) -> None:
    page.get_by_role("button", name="Save experiment").click()


def test_the_charter_tasks(site, browser):
    ana, rita = as_person(browser, site, "Ana"), as_person(browser, site, "Rita")

    # 1. Curate a paper from its PMID: one comparison, taxa increased and decreased
    start(ana, "90000001")
    add_experiment(ana, higher="Faecalibacterium\nFaecalibacterium prausnitzii", lower="Clostridium difficile")
    one = ana.get_by_role("group", name="Signature 1")
    expect(one.get_by_label("Higher in Cases than in Controls")).to_be_checked()
    save(ana)
    # a name that matched under another one is shown before it is saved
    expect(ana.get_by_role("alert")).to_contain_text("Not saved yet: look at how the names you pasted were matched")
    two = ana.get_by_role("group", name="Signature 2")
    expect(two.get_by_label("Clostridioides difficile")).to_be_checked()
    expect(two.get_by_text("you wrote “Clostridium difficile”")).to_be_visible()
    expect(ana.get_by_label("Group 1: the group of interest")).to_have_value("Cases")
    save(ana)
    expect(ana.get_by_role("status").filter(has_text="Saved experiment 1")).to_be_visible()
    expect(ana.get_by_text("Lower in Cases than in Controls")).to_be_visible()

    # 3. A second experiment that differs from the first only in body site
    ana.get_by_role("link", name="Copy to a new experiment").click()
    expect(ana.get_by_label("Group 1: the group of interest")).to_have_value("Cases")
    ana.get_by_label("Feces").uncheck()
    pick(ana, "Body site", "oral")
    one = ana.get_by_role("group", name="Signature 1")
    one.get_by_label("Where in the paper").fill("Table 2")
    one.get_by_label("Paste a list, one name per line").fill("Faecalibacterium")
    save(ana)
    expect(ana.locator("#experiment-2 summary")).to_contain_text("oral cavity · asthma")
    expect(ana.locator("#experiment-1 summary")).to_contain_text("Feces · asthma")

    # 4. Leave, come back, and finish the draft
    ana.context.pages[0].goto("about:blank")
    ana.goto("/curate")
    ana.get_by_role("link", name="An invented paper about asthma, number 90000001").click()
    ana.get_by_label("Note to the reviewer").fill("First one from me")
    ana.get_by_role("button", name="Send to review").click()
    expect(ana.get_by_role("heading", name="Waiting for review")).to_be_visible()

    # 5. As a reviewer: find it, spot the wrong direction, send it back saying why
    rita.goto("/curate")
    rita.get_by_role("link", name="An invented paper about asthma, number 90000001").click()
    expect(rita.get_by_text("Higher in Cases than in Controls").first).to_be_visible()
    rita.get_by_role("button", name="Send back to Ana").click()
    expect(rita.get_by_role("alert")).to_contain_text("Please write a comment")
    rita.get_by_label("What Ana should know").fill("Experiment 2, signature 1: Table 2 says lower, not higher.")
    rita.get_by_role("button", name="Send back to Ana").click()
    expect(rita.get_by_text("Rita sent this back")).to_be_visible()

    # 6. As the curator: find out what was wrong, fix it, resubmit
    ana.goto("/curate")
    expect(ana.get_by_role("heading", name="Sent back to you")).to_be_visible()
    ana.get_by_role("link", name="An invented paper about asthma, number 90000001").click()
    expect(ana.locator(".notice").get_by_text("Table 2 says lower, not higher")).to_be_visible()
    ana.get_by_role("link", name="Edit experiment 2").click()
    ana.get_by_label("Lower in Cases than in Controls").check()
    save(ana)
    ana.get_by_role("button", name="Send to review").click()
    expect(ana.get_by_role("heading", name="Waiting for review")).to_be_visible()

    # 7. As the reviewer: see only what changed, and approve
    rita.goto("/curate")
    rita.get_by_role("link", name="An invented paper about asthma, number 90000001").click()
    changed = rita.locator("#changes")
    expect(changed.locator("dt")).to_have_text(["Signature 1, direction"])
    expect(changed.locator("del")).to_have_text("Higher in Cases than in Controls")
    expect(changed.locator("ins")).to_have_text("Lower in Cases than in Controls")
    expect(rita.locator("#experiment-1")).not_to_be_visible()  # the rest is folded away
    rita.get_by_role("button", name="Approve and publish").click()
    rita.get_by_role("link", name="See it as readers do").click()
    expect(rita.get_by_role("heading", name="An invented paper about asthma, number 90000001")).to_be_visible()


def test_pasted_names_that_need_a_choice(site, browser):
    page = as_person(browser, site, "Ben")
    start(page, "90000002")
    add_experiment(page, higher="Taxon\tp\nFaecalibacterum\t0.01\nBacillus\t0.02\nNitrospira\t0.03\n999\nNo such thing at all\t0.04")
    one = page.get_by_role("group", name="Signature 1")
    one.get_by_role("button", name="Match these names").click()
    tally = one.locator(".tally")
    expect(tally).to_contain_text("4 of 6 still need your choice")
    one.get_by_role("group", name="Faecalibacterum").get_by_label("Faecalibacterium genus").check()
    one.get_by_role("group", name="Bacillus").get_by_label("Bacillus genus").first.check()
    one.get_by_role("group", name="“Taxon”").get_by_label("Leave it out").check()
    expect(one.get_by_role("group", name="Nitrospira").get_by_label("Nitrospira genus")).to_be_checked()
    expect(one.get_by_role("checkbox", name="Faecalibacterium prausnitzii")).to_be_checked()  # 999 was merged into it
    save(page)
    # a name nobody knows is kept, and marked
    expect(page.locator("#experiment-1").get_by_text("No such thing at all (no NCBI ID)")).to_be_visible()
    expect(page.locator("#experiment-1 .names").first.locator("li")).to_have_count(5)
    expect(page.get_by_text("Some taxa have no NCBI ID")).to_be_visible()


def test_the_term_picker_by_keyboard(site, browser):
    page = as_person(browser, site, "Ben")
    start(page, "90000003")
    page.get_by_role("link", name="Add the first experiment").click()
    box = page.get_by_role("combobox", name="Condition")
    box.focus()
    page.keyboard.type("a")
    page.keyboard.type("sthma")
    expect(page.get_by_role("option").first).to_have_attribute("aria-selected", "true")
    page.keyboard.press("Escape")
    expect(box).to_have_attribute("aria-expanded", "false")
    page.keyboard.press("ArrowDown")  # opens it again
    expect(box).to_have_attribute("aria-expanded", "true")
    page.keyboard.press("Enter")
    picked = page.get_by_role("checkbox", name="asthma EFO:0000001")
    expect(picked).to_be_checked()
    expect(box).to_be_focused()
    page.keyboard.press("Shift+Tab")
    expect(picked).to_be_focused()
    page.keyboard.press("Space")
    expect(picked).not_to_be_checked()
    # half a word and Enter neither picks nor saves
    box.fill("xyzzy")
    page.keyboard.press("Enter")
    expect(page.get_by_text("Nothing found for “xyzzy”")).to_be_visible()
    save(page)
    expect(page.get_by_role("alert")).to_contain_text("Not saved yet")
    expect(box).to_have_value("xyzzy")


def test_nothing_typed_is_lost(site, browser):
    page = as_person(browser, site, "Ana")
    start(page, "90000004")
    add_experiment(page)
    # no connection
    page.context.set_offline(True)
    save(page)
    expect(page.locator(".savebar")).to_contain_text("No connection. Nothing you typed is lost")
    page.context.set_offline(False)
    # the browser is closed before saving
    page.wait_for_timeout(600)
    page.goto("/curate")
    page.goto("/curate/study/90000004/experiment/new")
    expect(page.get_by_label("Group 1: the group of interest")).to_have_value("")
    page.get_by_role("button", name="Bring it back").click()
    expect(page.get_by_label("Group 1: the group of interest")).to_have_value("Cases")
    expect(page.get_by_label("asthma EFO:0000001")).to_be_checked()
    save(page)
    expect(page.get_by_role("status").filter(has_text="Saved experiment 1")).to_be_visible()
    # another tab saves first
    page.goto("/curate/study/90000004/experiment/1")
    other = page.context.new_page()
    other.goto("/curate/study/90000004/experiment/1")
    other.get_by_label("Number of subjects in group 0").fill("23")
    save(other)
    expect(other.get_by_text("Saved experiment 1")).to_be_visible()
    page.get_by_label("Group 1: the group of interest").fill("Patients")
    save(page)
    alert = page.get_by_role("alert")
    expect(alert).to_contain_text("now at version 3; you have version 2 open")
    expect(alert.locator("ins")).to_have_text("23")
    expect(page.get_by_label("Group 1: the group of interest")).to_have_value("Patients")
    save(page)
    expect(page.locator("#experiment-1").get_by_text("Higher in Patients than in Controls")).to_be_visible()


def test_without_script(site, browser):
    page = as_person(browser, site, "Rex", java_script_enabled=False)
    page.goto("/curate/new?paper=90000009")
    expect(page.get_by_role("alert")).to_contain_text("Europe PMC does not answer")
    page.get_by_label("Title").fill("A paper typed by hand")
    page.get_by_label("Study design").fill("Case-control")
    page.get_by_role("button", name="Start curating this paper").click()
    page.get_by_role("link", name="Add the first experiment").click()
    page.get_by_label("Condition").fill("wheeze")
    page.get_by_label("Host species").fill("human")
    save(page)
    expect(page.get_by_text("Which one is “wheeze”?")).to_be_visible()
    expect(page.get_by_label("Homo sapiens")).to_be_checked()
    page.get_by_role("radio", name="Asthma").check()
    save(page)
    expect(page.get_by_text("Saved experiment 1")).to_be_visible()
    expect(page.locator("#experiment-1 summary")).to_contain_text("asthma")


def test_correcting_a_bugsigdb_study(site, database, browser):
    page = as_person(browser, site, "Ben")
    page.get_by_label("Start with the paper’s PMID or DOI").fill("https://pubmed.ncbi.nlm.nih.gov/100/")
    page.get_by_role("button", name="Find the paper").click()
    expect(page.get_by_role("heading", name="BugSigDB already has this paper")).to_be_visible()
    page.get_by_role("button", name="Correct this study").click()
    page.get_by_role("link", name="Edit experiment 1").click()
    page.get_by_label("Where in the paper").fill("Table 3")
    save(page)
    changed = page.locator("#changes")
    expect(changed).to_contain_text("What changed from BugSigDB’s version")
    expect(changed.locator("dt")).to_have_text(["Signature 1, where in the paper"])
    expect(page.get_by_text("BugSigDB has this study now, or changed it")).not_to_be_visible()
    with ThreadPoolExecutor() as thread:  # Playwright runs a loop of its own in this one
        thread.submit(asyncio.run, execute(database, "update bsdb.source_study set hash = 'x' where study_id = '100'")).result()
    page.reload()
    expect(page.get_by_text("BugSigDB has this study now, or changed it")).to_be_visible()
    page.goto("/curate")
    expect(page.get_by_role("link", name="Paper 100")).to_contain_text("Newer in BugSigDB")


@pytest.mark.parametrize("scheme", ["light", "dark"])
def test_pages_fit_a_phone(site, browser, scheme):
    page = as_person(browser, site, "Rex", viewport={"width": 360, "height": 740}, color_scheme=scheme)
    paths = ["/curate", "/curate/new?paper=90000003"]
    if scheme == "light":
        start(page, "90000005")
    paths += ["/curate/study/90000005", "/curate/study/90000005/paper", "/curate/study/90000005/experiment/new"]
    for path in paths:
        page.goto(path)
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth"), path
