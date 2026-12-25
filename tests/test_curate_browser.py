"""Charter tasks 1 to 7 in a real browser, on the tiny vocabularies of test_vocab and papers that do not exist.

Needs `uv run playwright install chromium` once.
"""

import asyncio
import os
import re
import socket
import subprocess
import sys
import threading
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor

import asyncpg
import pytest
from playwright.sync_api import Browser, Locator, Page, Route, expect, sync_playwright
from test_curation import ANA, load, upstream
from test_vocab import build_vocab, execute, new_database

from bugsigdb_app import curation
from bugsigdb_app.load import LOCK

pytestmark = pytest.mark.skipif("DATABASE_URL" not in os.environ, reason="needs Postgres: run `just test`")

SERVE = """
import sys, uvicorn
from bugsigdb_app import papers

PAPERS = {p: {"pmid": p, "doi": f"10.1234/{p}", "title": f"An invented paper about asthma, number {p}",
              "authors": "Nobody A., Noone B.C.", "journal": "Journal of invented results", "year": "2026", "keywords": None}
          for p in map(str, range(90000001, 90000040)) if p != "90000009"}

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
    """With the keyboard alone: type, wait for the list, go to the first if it is only a suggestion, Enter."""
    box = page.get_by_label(label, exact=True)
    box.focus()
    page.keyboard.type(typed)
    expect(box).to_have_attribute("aria-expanded", "true")
    if not box.get_attribute("aria-activedescendant"):
        page.keyboard.press("ArrowDown")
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


def draft(page: Page, pmid: str) -> None:
    """A study with one complete experiment."""
    start(page, pmid)
    add_experiment(page, lower="g__Nitrospira")  # without the g__, a class was called that too: a question
    save(page)
    expect(page.get_by_text("Saved experiment 1")).to_be_visible()


def signature(page: Page, n: int) -> Locator:
    return page.get_by_role("group", name=f"Signature {n}", exact=True)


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
    expect(two.get_by_text("You wrote “Clostridium difficile”")).to_be_visible()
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
    expect(rita.locator(".next blockquote")).to_have_text("First one from me")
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
    # two genera of this name: the bacteria, and stick insects
    bacillus = one.get_by_role("group", name="Bacillus")
    expect(bacillus.locator(".opt small")).to_contain_text(
        ["genus, Bacillota, bacteria, NCBI ID 1386", "genus, Arthropoda, animals, NCBI ID 55087"])
    bacillus.get_by_label("Bacillus genus, Bacillota, bacteria").check()
    odd = one.get_by_role("group", name="No such thing at all")
    expect(odd.get_by_label("Decide later")).to_be_checked()
    one.get_by_role("group", name="“Taxon”").get_by_label("Leave it out").check()
    expect(one.get_by_role("group", name="Nitrospira").get_by_label("Nitrospira genus")).to_be_checked()
    expect(one.get_by_role("checkbox", name="Faecalibacterium prausnitzii")).to_be_checked()  # 999 was merged into it
    save(page)
    # an undecided name can be saved, but not sent to review
    shown = page.locator("#experiment-1")
    expect(shown.get_by_text("No such thing at all (not decided yet)")).to_be_visible()
    expect(shown.locator(".names").first.locator("li")).to_have_count(5)
    expect(page.get_by_text("1 pasted name is not decided yet")).to_be_visible()
    expect(page.get_by_role("button", name="Send to review")).not_to_be_visible()
    # keeping it is a choice
    page.get_by_role("link", name="Edit experiment 1").click()
    expect(tally).to_contain_text("1 of 5 still needs your choice")
    odd.get_by_label("Keep the name as written, without an NCBI ID").check()
    save(page)
    expect(shown.get_by_text("No such thing at all (no NCBI ID)")).to_be_visible()
    expect(page.get_by_text("Some taxa have no NCBI ID")).to_be_visible()
    page.get_by_role("link", name="Edit experiment 1").click()
    expect(odd.get_by_label("Keep the name as written, without an NCBI ID")).to_be_checked()
    expect(tally).to_contain_text("4 of 5 are matched to NCBI’s taxonomy, 1 kept without an ID")
    # the picker tells namesakes apart too
    box = one.get_by_label("Or add one taxon")
    box.fill("bacillus")
    expect(page.get_by_role("option").filter(has_text="Arthropoda, animals")).to_be_visible()
    page.get_by_role("link", name="Leave without saving").click()
    page.get_by_role("button", name="Send to review").click()
    expect(page.get_by_role("heading", name="Waiting for review")).to_be_visible()


def test_what_was_solved_is_not_marked_any_more(site, browser):
    page = as_person(browser, site, "Ben")
    start(page, "90000024")
    page.get_by_role("link", name="Add the first experiment").click()
    signature(page, 1).get_by_label("Paste a list").fill("Bacillus\nBacilus")
    signature(page, 1).get_by_role("button", name="Match these names").click()
    save(page)
    notice = page.locator(".notice.warn")
    expect(notice).to_contain_text(re.compile("Saved experiment 1. It is not complete: [0-9]+ to fix before review"))
    page.get_by_role("link", name="Edit experiment 1").click()
    one = signature(page, 1)
    # a link within the page neither reloads it nor asks to leave
    group1 = page.get_by_label("Group 1: the group of interest")
    group1.fill("Cases")
    expect(page.locator(".field:has(#f-group1) .finding")).to_have_count(0)
    expect(page.locator(".field:has(#f-group0) .finding")).to_have_count(1)
    one.get_by_role("link", name="Go to the first").click()
    expect(page.locator("#s1-t1")).to_be_focused()
    expect(group1).to_have_value("Cases")
    one.get_by_role("group", name="“Bacillus”").get_by_label("Bacillus genus, Bacillota").check()
    expect(one.locator(".tally")).to_contain_text("1 still needs your choice. Go to the first")
    expect(one.locator(".choice.open")).to_have_count(1)
    expect(one.locator(".taxa .finding").first).to_be_visible()
    one.get_by_role("link", name="Go to the first").click()
    expect(page.locator("#s1-t2")).to_be_focused()
    one.get_by_role("group", name="“Bacilus”").get_by_label("Leave it out").check()
    expect(one.locator(".tally")).to_have_text("You have chosen for every name.")
    expect(one.locator(".taxa .finding")).to_have_count(0)


@pytest.mark.parametrize("path", ["/curate", "/studies"])
def test_the_skip_link_moves_the_keyboard(site, browser, path):
    page = as_person(browser, site, "Ben")
    page.goto(path)
    page.keyboard.press("Tab")
    expect(page.get_by_role("link", name="Skip to content")).to_be_focused()
    page.keyboard.press("Enter")
    expect(page.locator("main")).to_be_focused()
    page.keyboard.press("Tab")
    expect(page.locator("main :focus")).to_have_count(1)


def test_leaving_while_a_study_is_published(site, database, browser):
    ana, rita = as_person(browser, site, "Ana"), as_person(browser, site, "Rita")
    draft(ana, "90000025")
    ana.get_by_role("button", name="Send to review").click()
    expect(ana.get_by_role("heading", name="Waiting for review")).to_be_visible()
    rita.goto("/curate/study/90000025")
    rita.get_by_label("What Ana should know").fill("Well done")
    asked = []
    rita.on("dialog", lambda d: asked.append(d.type))
    # refused, so there is still something to lose
    ana.get_by_text("History and comments").click()
    ana.get_by_label("Add a comment").fill("Wait")
    ana.get_by_role("button", name="Comment").click()
    expect(ana.locator(".history")).to_contain_text("Wait")
    rita.get_by_role("button", name="Approve and publish").click()
    expect(rita.get_by_role("alert")).to_contain_text("has changed since you opened it")
    rita.goto("/curate/study/90000025")
    assert asked == ["beforeunload"]
    asked.clear()
    rita.get_by_role("button", name="Bring it back").click()
    hold, held = threading.Event(), threading.Event()

    async def rebuild_slowly() -> None:
        conn = await asyncpg.connect(database)
        async with conn.transaction():
            await conn.execute(LOCK)
            held.set()
            await asyncio.to_thread(hold.wait)
        await conn.close()

    with ThreadPoolExecutor() as thread:
        try:
            running = thread.submit(asyncio.run, rebuild_slowly())
            assert held.wait(10)
            rita.get_by_role("button", name="Approve and publish").click()
            expect(rita.locator("#decide [data-status]")).to_have_text("Publishing. This takes a few seconds…")
            rita.goto("/curate")
            expect(rita.get_by_role("link", name="number 90000025")).to_contain_text("Being published")
        finally:
            hold.set()
        running.result()
    assert asked == []
    waiting = ana.get_by_role("heading", name="Waiting for review")
    for _ in range(40):  # it goes on without the page that asked for it
        ana.reload()
        if not waiting.is_visible():
            break
        time.sleep(0.25)
    expect(ana.get_by_role("heading", name="Published")).to_be_visible()


def test_a_name_can_always_be_kept_as_written(site, browser):
    page = as_person(browser, site, "Ben")
    start(page, "90000022")
    # one with suggestions, one with none, and one that matched under another name
    add_experiment(page, higher="Faecalibacterium_2\nNo such thing\nClostridium difficile\n853", lower="g__Nitrospira")
    one = signature(page, 1)
    one.get_by_role("button", name="Match these names").click()
    kept = "Keep the name as written, without an NCBI ID"
    expect(one.get_by_role("group", name="Faecalibacterium_2").get_by_label("Faecalibacterium genus")).to_be_visible()
    for name in ("Faecalibacterium_2", "No such thing", "Clostridium difficile"):
        one.get_by_role("group", name=name).get_by_label(kept).check()
    # and with the picker, which offers it last and never by itself
    box = one.get_by_label("Or add one taxon")
    for name in ("Bacillus_9", "Bacillus_10", "Xyzzy"):
        box.fill(name)
        option = page.get_by_role("option", name=f"{name} keep it as written, without an NCBI ID")
        expect(option).to_have_attribute("aria-selected", "false")
        option.click()
        expect(one.get_by_role("checkbox", name=name)).to_be_checked()
    save(page)
    names = page.locator("#experiment-1 .names").first.locator("li")
    expect(names).to_have_text([*(f"{n} (no NCBI ID)" for n in ("Faecalibacterium_2", "No such thing", "Clostridium difficile")),
                                "Faecalibacterium prausnitzii", *(f"{n} (no NCBI ID)" for n in ("Bacillus_9", "Bacillus_10", "Xyzzy"))])
    expect(page.get_by_role("button", name="Send to review")).to_be_visible()


def test_the_term_picker_by_keyboard(site, browser):
    page = as_person(browser, site, "Ben")
    start(page, "90000003")
    page.get_by_role("link", name="Add the first experiment").click()
    box = page.get_by_role("combobox", name="Condition")
    box.focus()
    # a suggestion is not taken for the answer
    page.keyboard.type("asthm")
    option = page.locator(".suggest").get_by_role("option").first
    expect(option).to_contain_text("asthma")
    expect(option).to_have_attribute("aria-selected", "false")
    page.keyboard.press("Enter")
    expect(box).to_have_value("asthm")
    page.keyboard.type("a")
    expect(option).to_have_attribute("aria-selected", "true")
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
    # so too in a list the page has whole, which also says how often BugSigDB uses each
    test = page.get_by_role("combobox", name="Statistical test")
    test.fill("lef")
    expect(option).to_have_text("LEfSe 1 use")
    page.keyboard.press("Enter")
    expect(test).to_have_value("lef")
    test.fill("lefse")
    page.keyboard.press("Enter")
    expect(page.get_by_role("checkbox", name="LEfSe")).to_be_checked()
    # half a word and Enter neither picks nor saves
    box.fill("xyzzy")
    page.keyboard.press("Enter")
    expect(page.get_by_text("Nothing found for “xyzzy”")).to_be_visible()
    save(page)
    expect(page.get_by_role("alert")).to_contain_text("Not saved yet")
    expect(box).to_have_value("xyzzy")


@pytest.mark.parametrize("width, height, pmid", [(1280, 900, "90000026"), (390, 844, "90000027")])
def test_suggestions_open_clear_of_the_save_bar(site, browser, width, height, pmid):
    page = as_person(browser, site, "Ben", viewport={"width": width, "height": height})
    start(page, pmid)
    page.get_by_role("link", name="Add the first experiment").click()
    many = [{"value": f"EFO:{n}|Term {n}", "label": f"Term {n}", "note": f"EFO:{n}", "n": 0, "exact": False} for n in range(8)]
    page.route("**/curate/find?*", lambda route: route.fulfill(json=many))
    box, options = page.get_by_role("combobox", name="Body site"), page.locator(".suggest").get_by_role("option")

    def spot(at: Locator) -> tuple[float, float]:
        """The middle of it, if nothing covers that."""
        r = at.bounding_box()
        x, y = r["x"] + r["width"] / 2, r["y"] + r["height"] / 2
        assert at.evaluate("(e, [x, y]) => e.contains(document.elementFromPoint(x, y))", [x, y])
        return x, y

    for mouse in (True, False):
        box.evaluate("""e => scrollBy(0, e.getBoundingClientRect().bottom + 4
                                         - document.querySelector(".savebar").getBoundingClientRect().top)""")
        page.mouse.click(*spot(box))
        page.keyboard.type("term")
        expect(options).to_have_count(8)
        rect = options.first.locator("..").bounding_box()
        assert rect["y"] + rect["height"] <= page.locator(".savebar").bounding_box()["y"]
        spot(box)
        if mouse:
            page.mouse.click(*spot(options.nth(3)))
        else:
            for _ in range(8):
                page.keyboard.press("ArrowDown")
            spot(options.last)
            page.keyboard.press("Enter")
        expect(page.get_by_role("checkbox", name="Term 3" if mouse else "Term 7")).to_be_checked()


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
    # bringing it back can fail too, and the page be closed again
    page.context.set_offline(True)
    page.get_by_role("button", name="Bring it back").click()
    expect(page.locator(".savebar")).to_contain_text("No connection")
    page.context.set_offline(False)
    page.goto("/curate/study/90000004/experiment/new")
    page.get_by_role("button", name="Bring it back").click()
    expect(page.get_by_label("Group 1: the group of interest")).to_have_value("Cases")
    expect(page.get_by_label("asthma EFO:0000001")).to_be_checked()
    save(page)
    expect(page.get_by_role("status").filter(has_text="Saved experiment 1")).to_be_visible()


def two_tabs(page: Page, pmid: str) -> tuple[Page, Page]:
    other = page.context.new_page()
    for tab in (page, other):
        tab.goto(f"/curate/study/{pmid}/experiment/1")
    return page, other


def test_two_tabs_that_change_different_things(site, browser):
    page = as_person(browser, site, "Ana")
    draft(page, "90000006")
    a, b = two_tabs(page, "90000006")
    b.get_by_label("Number of subjects in group 0").fill("23")
    signature(b, 1).get_by_label("Or add one taxon").fill("853")
    b.get_by_role("button", name="Add another signature").click()
    signature(b, 3).get_by_label("Where in the paper").fill("Table 9")
    save(b)
    expect(b.get_by_text("Saved experiment 1")).to_be_visible()

    a.get_by_label("Group 1: the group of interest").fill("Patients")
    a.get_by_role("button", name="Add another signature").click()  # shows what the other tab did, and asks nothing
    expect(a.get_by_label("Number of subjects in group 0")).to_have_value("23")
    expect(a.get_by_label("Group 1: the group of interest")).to_have_value("Patients")
    expect(a.get_by_text("Another tab saved changes here")).to_be_visible()
    expect(a.get_by_role("alert")).not_to_be_visible()
    signature(a, 4).get_by_label("Where in the paper").fill("Table 4")
    save(a)
    expect(a.get_by_text("Saved experiment 1")).to_be_visible()
    one = a.locator("#experiment-1")
    expect(one.locator("summary")).to_contain_text("Patients n=20 vs Controls n=23")
    expect(one.locator(".sigblock")).to_have_count(4)
    expect(one.locator(".sigblock").first).to_contain_text("Faecalibacterium prausnitzii")
    # and without a stop on the way
    a, b = two_tabs(a, "90000006")
    b.get_by_label("Number of subjects in group 0").fill("24")
    save(b)
    expect(b.get_by_text("Saved experiment 1")).to_be_visible()
    a.get_by_label("Group 1: the group of interest").fill("Cases")
    save(a)
    expect(a.get_by_text("Saved experiment 1, together with what another tab had saved")).to_be_visible()
    expect(a.locator("#experiment-1 summary")).to_contain_text("Cases n=20 vs Controls n=24")
    # the paper too
    a.goto("/curate/study/90000006/paper")
    b.goto("/curate/study/90000006/paper")
    for tab, label, text in ((b, "Journal", "Journal B"), (a, "Year", "2025")):
        tab.get_by_text("Correct the citation").click()
        tab.get_by_label(label, exact=True).fill(text)
        tab.get_by_role("button", name="Save the paper").click()
        expect(tab.locator(".notice.good")).to_contain_text("Saved")
    expect(a.locator(".taxon-ids")).to_contain_text("Journal B 2025")


def test_two_tabs_of_which_one_removes_the_experiment(site, browser):
    page = as_person(browser, site, "Ana")
    draft(page, "90000021")
    a, b = two_tabs(page, "90000021")
    a.get_by_label("Number of subjects in group 0").fill("23")
    save(a)
    expect(a.get_by_text("Saved experiment 1")).to_be_visible()
    b.get_by_text("Remove this experiment").click()
    b.get_by_role("button", name="Yes, remove experiment 1").click()
    expect(b.get_by_role("alert")).to_contain_text("Not removed yet: experiment 1 was changed in another tab")
    expect(b.get_by_label("Number of subjects in group 0")).to_have_value("23")
    a.goto("/curate/study/90000021/experiment/1")
    b.get_by_text("Remove this experiment").click()
    b.get_by_role("button", name="Yes, remove experiment 1").click()
    expect(b.get_by_role("link", name="Add the first experiment")).to_be_visible()
    a.get_by_label("Group 1: the group of interest").fill("Patients")
    save(a)
    expect(a.get_by_role("alert")).to_contain_text("Experiment 1 was removed in another tab")
    save(a)
    expect(a.locator("#experiment-1 summary")).to_contain_text("Patients n=20 vs Controls n=23")
    expect(a.locator(".sigblock")).to_have_count(2)


@pytest.mark.parametrize("script", [True, False])
def test_two_tabs_that_change_the_same_thing(site, browser, script):
    pmid = "90000007" if script else "90000008"
    draft(as_person(browser, site, "Ana"), pmid)
    a, b = two_tabs(as_person(browser, site, "Ana", java_script_enabled=script), pmid)
    for tab, group0, taxon, source in ((b, "Healthy", "853", "Table 2"), (a, "Reference", "1386", "Table 1")):
        tab.get_by_label("Group 0: the reference").fill(group0)
        signature(tab, 1).get_by_label("Paste a list").fill(taxon)
        signature(tab, 1).get_by_label("Where in the paper").fill(source)
        save(tab)
    expect(b.get_by_text("Saved experiment 1")).to_be_visible()
    alert = a.get_by_role("alert")
    expect(alert).to_contain_text("Not saved yet: another tab changed the same thing")
    expect(alert.locator("legend")).to_have_text(["Group 0: the reference", "Signature 1, taxa"])
    expect(signature(a, 1).get_by_label("Where in the paper")).to_have_value("Table 2")  # not touched in tab a
    save(a)  # without an answer it asks again
    group0, taxa = alert.get_by_role("group").all()
    expect(taxa).to_contain_text("Mine, as below: 2 taxa, with Bacillus")
    expect(taxa).to_contain_text("The other tab’s: 2 taxa, with Faecalibacterium prausnitzii")
    b.goto(f"/curate/study/{pmid}/experiment/1")
    b.get_by_label("Group 0: the reference").fill("Volunteers")
    save(b)
    expect(b.get_by_text("Saved experiment 1")).to_be_visible()
    group0.get_by_label("The other tab’s: Healthy").check()
    taxa.get_by_label("The other tab’s").check()
    save(a)  # Healthy is not what the other tab has any more
    expect(alert.locator("legend")).to_have_text(["Group 0: the reference"])
    expect(alert).to_contain_text("The other tab’s: Volunteers")
    alert.get_by_label("Mine, as below: Reference").check()
    save(a)
    expect(a.get_by_text("Saved experiment 1")).to_be_visible()
    one = a.locator("#experiment-1")
    expect(one.locator("summary")).to_contain_text("vs Reference")
    expect(one.locator(".names").first.locator("li")).to_have_text(["Faecalibacterium", "Faecalibacterium prausnitzii"])


@pytest.mark.parametrize("script", [True, False])
def test_a_page_opened_as_someone_else(site, browser, script):
    pmid = "90000010" if script else "90000011"
    ana = as_person(browser, site, "Ana")
    draft(ana, pmid)
    ana.get_by_role("button", name="Send to review").click()
    expect(ana.get_by_role("heading", name="Waiting for review")).to_be_visible()

    rita = as_person(browser, site, "Rita", java_script_enabled=script)
    rita.goto(f"/curate/study/{pmid}")
    rita.get_by_label("What Ana should know").fill("Well done.\nThank you")
    other = rita.context.new_page()
    other.goto("/curate?next=/curate")
    other.get_by_role("button", name="Rex").click()
    expect(other.get_by_text("You are Rex")).to_be_visible()

    rita.get_by_role("button", name="Approve and publish").click()
    expect(rita.get_by_role("alert")).to_contain_text("Nothing was done: you opened that page as Rita, and now you are Rex")
    expect(rita.get_by_label("Your comment")).to_have_value("Well done.\nThank you")
    other.goto(f"/curate/study/{pmid}")
    expect(other.get_by_role("heading", name="Waiting for review")).to_be_visible()
    rita.context.clear_cookies()  # and nobody at all is the same
    rita.get_by_role("button", name="Be Rita again and go on").click()
    expect(rita.get_by_role("link", name="See it as readers do")).to_be_visible()
    rita.get_by_text("History and comments").click()
    expect(rita.locator(".history li").first).to_contain_text("Rita approved and published it")
    expect(rita.locator(".history li").first).to_contain_text("Well done.")
    expect(rita.get_by_text("You are Rita")).to_be_visible()


def test_a_long_form_sent_as_someone_else_keeps_everything(site, browser):
    ana = as_person(browser, site, "Ana")
    start(ana, "90000012")
    add_experiment(ana, higher="Faecalibacterium\nNo such thing")
    ana.context.clear_cookies()
    save(ana)
    expect(ana.get_by_role("alert")).to_contain_text("you opened that page as Ana, and now you are nobody")
    ana.get_by_role("button", name="Be Ana again and go on").click()
    expect(ana.get_by_role("alert")).to_contain_text("look at how the names you pasted were matched")
    # the form again, not the end of it: what was typed is still kept in the browser
    assert ana.evaluate("localStorage.getItem('curate Ana /curate/study/90000012/experiment/new ')")
    save(ana)
    expect(ana.get_by_text("Saved experiment 1")).to_be_visible()
    assert not ana.evaluate("localStorage.getItem('curate Ana /curate/study/90000012/experiment/new ')")


def test_the_form_is_locked_while_it_is_sent(site, browser):
    page = as_person(browser, site, "Ana")
    draft(page, "90000013")
    page.clock.install()
    page.goto("/curate/study/90000013/experiment/1")
    held: list[Route] = []
    page.route("**/experiment/1", lambda route: held.append(route) if route.request.method == "POST" else route.continue_())
    definition = page.get_by_label("What puts a subject in group 1")
    match = signature(page, 1).get_by_role("button", name="Match these names")

    def send() -> None:
        held.clear()
        with page.expect_request("**/experiment/1"):
            match.click()
        expect(definition).to_be_disabled()
        expect(page.locator(".savebar")).to_contain_text("Working…")
        page.clock.run_for(1000)  # the copy in the browser is not replaced by one of a locked form, which has no values
        assert "Diagnosed+by" in page.evaluate("localStorage.getItem('curate Ana /curate/study/90000013/experiment/1 ')")

    signature(page, 1).get_by_label("Paste a list").fill("853")
    definition.press_sequentially("Diagnosed by")
    send()
    held[0].abort()
    expect(page.locator(".savebar")).to_contain_text("No connection. Nothing you typed is lost")
    expect(definition).to_be_enabled()
    expect(definition).to_have_value("Diagnosed by")
    send()
    page.clock.run_for(60000)
    expect(page.locator(".savebar")).to_contain_text("No answer after a minute. What you typed is still here")
    expect(signature(page, 1).get_by_label("Paste a list")).to_have_value("853")
    definition.press_sequentially(" a doctor")
    send()
    held[0].continue_()
    expect(page.get_by_label("Faecalibacterium prausnitzii")).to_be_checked()
    expect(definition).to_be_enabled()
    expect(definition).to_have_value("Diagnosed by a doctor")


def test_saving_again_when_the_answer_got_lost_adds_nothing_twice(site, browser):
    page = as_person(browser, site, "Ana")
    start(page, "90000014")
    add_experiment(page, lower="g__Nitrospira")

    def lose(route: Route) -> None:
        route.fetch(max_redirects=0)
        route.abort()

    page.route("**/experiment/new", lose, times=1)
    save(page)
    expect(page.locator(".savebar")).to_contain_text("No connection")
    save(page)
    expect(page.get_by_text("Saved experiment 1")).to_be_visible()
    expect(page.locator(".exp")).to_have_count(1)


def test_signatures_are_numbered_from_1_when_first_saved(site, browser):
    page = as_person(browser, site, "Ana")
    start(page, "90000023")
    add_experiment(page, higher="", lower="853")
    signature(page, 1).get_by_label("Where in the paper").fill("")
    save(page)
    shown = page.locator("#experiment-1 .sigblock")
    expect(shown).to_have_count(1)
    expect(shown).to_contain_text("Signature 1 ▼ Lower in Cases than in Controls")
    # later, a removed one leaves a gap: the others may have been reviewed under their numbers
    page.get_by_role("link", name="Edit experiment 1").click()
    page.get_by_role("button", name="Add another signature").click()
    signature(page, 2).get_by_label("Higher in Cases than in Controls").check()
    signature(page, 2).get_by_label("Where in the paper").fill("Table 2")
    signature(page, 2).get_by_label("Paste a list").fill("1386")
    save(page)
    expect(shown).to_have_count(2)
    page.get_by_role("link", name="Edit experiment 1").click()
    signature(page, 1).get_by_label("Remove this signature when I save").check()
    save(page)
    expect(shown).to_have_count(1)
    expect(shown).to_contain_text("Signature 2")


def test_lost_typing_comes_back_on_its_own_paper(site, browser):
    page = as_person(browser, site, "Ana")
    title = page.get_by_label("Title")
    for pmid in ("90000015", "90000016"):
        page.goto(f"/curate/new?paper={pmid}")
        expect(page.get_by_role("button", name="Bring it back")).not_to_be_visible()
        page.get_by_text("Correct the citation").click()
        title.fill(f"Typed for {pmid}")
        page.wait_for_timeout(600)
    for pmid in ("90000015", "90000016"):
        page.goto(f"/curate/new?paper={pmid}")
        page.get_by_role("button", name="Bring it back").click()
        expect(title).to_have_value(f"Typed for {pmid}")
        expect(page.get_by_label("PMID")).to_have_value(pmid)


def test_a_search_that_takes_too_long_says_so(site, browser):
    page = as_person(browser, site, "Ana")
    draft(page, "90000030")
    page.get_by_role("link", name="Edit experiment 1").click()
    page.route("**/curate/find?*", lambda route: route.fulfill(status=503, json={"detail": "The search took too long."}))
    signature(page, 1).get_by_label("Or add one taxon").fill("Bacilus")
    expect(page.get_by_text("The search did not work or took too long")).to_be_visible()


def test_enter_never_picks_what_the_text_before_offered(site, browser):
    page = as_person(browser, site, "Ana")
    draft(page, "90000017")
    page.get_by_role("link", name="Edit experiment 1").click()
    one = signature(page, 1)
    box = one.get_by_label("Or add one taxon")
    box.fill("Faecalibacterium")
    options = page.locator(".suggest").get_by_role("option")
    expect(options.first).to_contain_text("Faecalibacterium")
    held: list[Route] = []
    page.route("**/curate/find?*", held.append)
    box.fill("Nitrospira")
    page.keyboard.press("Enter")
    expect(box).to_have_value("Nitrospira")
    expect(options).to_have_count(0)
    page.wait_for_timeout(300)
    for route in held:
        route.continue_()
    expect(options.first).to_contain_text("Nitrospira")
    # a genus, and the old name of a class: nothing is taken until one is chosen
    page.keyboard.press("Enter")
    expect(options.first).to_be_visible()
    page.keyboard.press("ArrowDown")
    page.keyboard.press("Enter")
    expect(one.get_by_role("checkbox", name=re.compile("^Nitrospir"))).to_be_checked()


def test_a_signature_to_remove_stays_until_the_save(site, browser):
    page = as_person(browser, site, "Ana")
    draft(page, "90000018")
    page.get_by_role("link", name="Edit experiment 1").click()
    signature(page, 1).get_by_label("Remove this signature when I save").check()
    signature(page, 2).get_by_label("Paste a list").fill("853")
    signature(page, 2).get_by_role("button", name="Match these names").click()
    expect(signature(page, 2).get_by_label("Faecalibacterium prausnitzii")).to_be_checked()
    expect(signature(page, 1).get_by_label("Remove this signature when I save")).to_be_checked()
    save(page)
    expect(page.get_by_text("Saved experiment 1")).to_be_visible()
    expect(page.locator(".sigblock")).to_have_count(1)
    expect(page.locator(".sigblock")).to_contain_text("Signature 2")


def test_a_reviewer_sees_that_a_new_paper_was_retracted(site, browser):
    ana = as_person(browser, site, "Ana")
    draft(ana, "90000019")
    ana.get_by_role("link", name="Edit the paper’s details").click()
    ana.get_by_text("Known problems with this paper").first.click()
    pick(ana, "Known problems with this paper", "retracted")
    ana.get_by_role("button", name="Save the paper").click()
    ana.get_by_role("button", name="Send to review").click()
    expect(ana.get_by_role("heading", name="Waiting for review")).to_be_visible()
    rita = as_person(browser, site, "Rita")
    rita.goto("/curate/study/90000019")
    expect(rita.get_by_text("Known problems with this paper: Retracted paper")).to_be_visible()


def test_discarding_a_draft(site, browser):
    page = as_person(browser, site, "Ana")
    draft(page, "90000020")
    old_tab = page.context.new_page()
    old_tab.goto("/curate/study/90000020/experiment/1")
    page.get_by_text("Discard this draft", exact=True).click()
    expect(page.get_by_text("You lose everything in it: 1 experiment with 2 signatures, all 2 saved versions")).to_be_visible()
    page.get_by_role("button", name="Yes, discard this draft").click()
    expect(page.get_by_text("The draft of 90000020 was discarded")).to_be_visible()
    expect(page.get_by_role("link", name="number 90000020")).not_to_be_visible()
    # a tab with the discarded draft can't overwrite a new one that happens to have the same version number
    draft(page, "90000020")
    old_tab.get_by_label("Group 0: the reference").fill("Old")
    save(old_tab)
    expect(old_tab.get_by_role("alert")).to_contain_text("This draft was discarded and started again")
    page.reload()
    expect(page.locator("#experiment-1 summary")).to_contain_text("vs Controls")


@pytest.mark.parametrize("act, pmid", [("save", "90000028"), ("submit", "90000029")])
def test_race_a_draft_discarded_and_started_again_while_it_is_sent(site, database, browser, act, pmid):
    page = as_person(browser, site, "Ana")
    draft(page, pmid)
    if act == "save":
        page.goto(f"/curate/study/{pmid}/experiment/1")
        page.get_by_label("Group 0: the reference").fill("Old")
    held = threading.Event()

    async def start_again() -> None:
        """What the other tab does, once the first has looked at the draft and waits for its turn."""
        conn = await asyncpg.connect(database)
        async with conn.transaction():
            await conn.execute(LOCK)
            held.set()
            while not await conn.fetchval("select exists (select from pg_locks where locktype = 'advisory' and not granted)"):
                await asyncio.sleep(0.05)
            s = await curation.get(conn, pmid)
            await curation.discard(conn, ANA, pmid, None, s["latest_version"])
            record = s["record"] | {"fields": s["record"]["fields"] | {"title": "Started again"}}
            await curation.start(conn, ANA, pmid, record | {"experiments": []})
            await curation.save(conn, ANA, pmid, record, 1, s["lineage"])
        await conn.close()

    with ThreadPoolExecutor() as thread:
        other = thread.submit(asyncio.run, asyncio.wait_for(start_again(), 30))
        assert held.wait(10)
        page.get_by_role("button", name="Save experiment" if act == "save" else "Send to review").click()
        other.result()
    expect(page.get_by_role("alert")).to_contain_text("This draft was discarded and started again")
    page.goto(f"/curate/study/{pmid}")
    expect(page.get_by_role("heading", name="Started again")).to_be_visible()
    expect(page.locator("#experiment-1 summary")).to_contain_text("vs Controls")
    expect(page.get_by_role("button", name="Send to review")).to_be_visible()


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
