"""Curating studies here: saved versions, review states, and who may do what. No HTTP. See docs/design/curation.md.

Every function that changes something takes the acting person, does all of it or nothing in one transaction,
and returns the study as `get` does. When it refuses, it raises a `Refused` whose text can be shown to that person.
Each takes a pool or a connection first.
"""

import json
from collections import Counter
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any

import asyncpg

from bugsigdb_app.checks import Finding, check
from bugsigdb_app.load import LOCK, doi_key, rebuild
from bugsigdb_app.records import (
    EXPERIMENT_FIELDS,
    SIGNATURE_FIELDS,
    STUDY_FIELDS,
    Lineages,
    Record,
    from_rows,
    lineages,
)

# Run by every rebuild; never drops anything.
SCHEMA = """
create schema if not exists curation;
create table if not exists curation.study (
    study_id text primary key,
    state text not null check (state in ('draft', 'submitted', 'returned', 'published')),
    curator text not null,
    latest_version integer not null,
    published_version integer,
    upstream_hash text  -- bsdb.source_study.hash of what a correction started from; null: first curated here
);
create table if not exists curation.version (
    study_id text not null references curation.study,
    n integer not null,
    record jsonb not null,
    lineage jsonb not null,  -- {"tax_id": [id_path, name_path]} of each of its taxa
    author text not null,
    at timestamptz not null default now(),
    primary key (study_id, n)
);
create table if not exists curation.event (  -- submission, return, approval, or comment (state unchanged)
    study_id text not null references curation.study,
    id bigint generated always as identity,
    actor text not null,
    from_state text not null,
    to_state text not null,
    comment text,
    version integer not null,
    at timestamptz not null default now(),
    primary key (study_id, id)
);
"""

# BugSigDB wins: true once it changed a study corrected here, or has a paper first curated here
STUDIES = f"""
    (select s.*, case when s.upstream_hash is null then exists (
                select 1 from bsdb.source_study u where u.study_id = s.study_id
                    or u.pmid = v.record->'fields'->>'pmid' or u.doi = {doi_key("v.record->'fields'->>'doi'")})
            else not exists (
                select 1 from bsdb.source_study u where u.study_id = s.study_id and u.hash = s.upstream_hash)
            end as overtaken
    from curation.study s join curation.version v
        on v.study_id = s.study_id and v.n = coalesce(s.published_version, s.latest_version)) s
"""


@dataclass(frozen=True)
class Actor:
    name: str
    reviewer: bool = False


class Refused(Exception):
    """Nothing was changed; the text says why."""


class NotAllowed(Refused):
    """Not for this person, or not for this study."""


class Frozen(Refused):
    """The study's state does not take this action."""


class Stale(Refused):
    """Someone else got there first. `since` has the versions or events the caller had not seen."""

    def __init__(self, message: str, since: list[dict[str, Any]]):
        super().__init__(message)
        self.since = since


class HasErrors(Refused):
    def __init__(self, findings: list[Finding]):
        super().__init__(f"{len(findings)} error{'s' * (len(findings) != 1)} to fix before this can be submitted")
        self.findings = findings


async def start(db: asyncpg.Pool | asyncpg.Connection, actor: Actor, study_id: str, record: Record) -> dict[str, Any]:
    """A new draft of a paper BugSigDB does not have. The record can't have taxa yet: `save` brings their lineage."""
    _storable(study_id, record, {})
    async with _transaction(db) as c:
        upstream = await c.fetchval(
            f"select study_id from bsdb.source_study where study_id = $1 or pmid = $2 or doi = {doi_key('$3::text')}",
            study_id, record["fields"].get("pmid"), record["fields"].get("doi"))
        if upstream is not None:
            raise NotAllowed(f"BugSigDB already has this paper, as study {upstream}. Start a correction instead.")
        await _create(c, actor, study_id, None)
        await _add_version(c, actor, study_id, 1, record, {})
        return await get(c, study_id)


async def start_correction(db: asyncpg.Pool | asyncpg.Connection, actor: Actor, study_id: str) -> dict[str, Any]:
    """A draft that starts from the study as the site shows it: the one published here, or BugSigDB's."""
    async with _transaction(db) as c:
        row = await c.fetchrow("select * from curation.study where study_id = $1 for update", study_id)
        study = row and await get(c, study_id)
        if study and study["state"] != "published":
            raise Frozen(f"{study['curator']} is already working on this study ({study['state']}).")
        if study and not study["overtaken"]:
            base = study["versions"][study["published_version"] - 1]
            n = study["latest_version"] + 1
            await c.execute("""update curation.study set state = 'draft', curator = $2, latest_version = $3
                               where study_id = $1""", study_id, actor.name, n)
            await _add_version(c, actor, study_id, n, base["record"], base["lineage"])
            return await get(c, study_id)
        # rows and hash in one query, so that they belong together
        upstream = await c.fetch("""
            select r.row, u.hash from bsdb.source_row r cross join bsdb.source_study u
            where u.study_id = $1 and starts_with(r.bsdb_id, 'bsdb:' || $1 || '/') order by r.ord""", study_id)
        if not upstream:
            raise NotAllowed(f"BugSigDB has no study {study_id} to correct.")
        rows = [json.loads(r["row"]) for r in upstream]
        if study:  # overtaken: start over from BugSigDB's, which is what the site shows already
            n = study["latest_version"] + 1
            await c.execute("""update curation.study set state = 'draft', curator = $2, latest_version = $3,
                               published_version = null, upstream_hash = $4 where study_id = $1""",
                            study_id, actor.name, n, upstream[0]["hash"])
        else:
            n = 1
            await _create(c, actor, study_id, upstream[0]["hash"])
        await _add_version(c, actor, study_id, n, from_rows(rows)[study_id], lineages(rows))
        return await get(c, study_id)


async def save(db: asyncpg.Pool | asyncpg.Connection, actor: Actor, study_id: str, record: Record,
               base_version: int, lineage: Lineages) -> dict[str, Any]:
    """Save a new version of a draft. `lineage` needs every taxon in the record (`vocab.lineage`)."""
    _storable(study_id, record, lineage)
    async with _transaction(db) as c:
        study = await _locked(c, study_id)
        if study["latest_version"] != base_version:
            newer = [v for v in (await get(c, study_id))["versions"] if v["n"] > base_version]
            raise Stale(f"This study is now at version {study['latest_version']}; you were editing version "
                        f"{base_version}.", newer)
        if study["state"] not in ("draft", "returned"):
            raise Frozen(f"This study is {study['state']} and can't be edited.")
        _only_curator(study, actor)
        await _add_version(c, actor, study_id, base_version + 1, record, lineage)
        await c.execute("update curation.study set latest_version = $2 where study_id = $1", study_id, base_version + 1)
        return await get(c, study_id)


async def submit(db: asyncpg.Pool | asyncpg.Connection, actor: Actor, study_id: str, last_event: int | None,
                 comment: str | None = None) -> dict[str, Any]:
    """Hand a draft to the reviewers. `last_event` is the ID of the last event the person saw, None if there was none."""
    async with _transaction(db) as c:
        study = await _locked(c, study_id, last_event)
        if study["state"] not in ("draft", "returned"):
            raise Frozen(f"This study is already {study['state']}.")
        _only_curator(study, actor)
        errors = [f for f in check((await get(c, study_id))["record"]) if f.level == "error"]
        if errors:
            raise HasErrors(errors)
        return await _record_event(c, study, actor, "submitted", comment)


async def return_(db: asyncpg.Pool | asyncpg.Connection, actor: Actor, study_id: str, last_event: int | None,
                  comment: str) -> dict[str, Any]:
    """Send a submitted study back to its curator, saying why."""
    async with _transaction(db) as c:
        study = await _locked(c, study_id, last_event)
        _reviewable(study, actor)
        _need_comment(comment)
        return await _record_event(c, study, actor, "returned", comment)


async def approve(db: asyncpg.Pool | asyncpg.Connection, actor: Actor, study_id: str, last_event: int | None,
                  comment: str | None = None) -> dict[str, Any]:
    """Publish a submitted study: rebuilds the site's data in the same transaction, which takes a few seconds."""
    async with _transaction(db) as c:
        await c.execute(LOCK)  # before the study's row: see LOCK
        study = await _locked(c, study_id, last_event)
        _reviewable(study, actor)
        if await c.fetchval("""
                select exists (select 1 from curation.version where study_id = $1 and author = $2 and n > coalesce(
                    (select max(version) from curation.event where study_id = $1 and to_state = 'published'), 0))""",
                            study_id, actor.name):
            raise NotAllowed("You wrote part of this study, so someone else has to approve it.")
        await c.execute("update curation.study set published_version = latest_version where study_id = $1", study_id)
        await _record_event(c, study, actor, "published", comment)
        await rebuild(c)
        return await get(c, study_id)


async def comment(db: asyncpg.Pool | asyncpg.Connection, actor: Actor, study_id: str, last_event: int | None,
                  comment: str) -> dict[str, Any]:
    async with _transaction(db) as c:
        study = await _locked(c, study_id, last_event)
        _need_comment(comment)
        return await _record_event(c, study, actor, study["state"], comment)


async def get(db: asyncpg.Pool | asyncpg.Connection, study_id: str) -> dict[str, Any] | None:
    """The study's row in curation.study plus `overtaken`, `versions` and `events` (oldest first), `last_event` (its
    ID, for the next transition), and the latest version's `record` and `lineage`."""
    # One statement, so that a reviewer never gets an old record with the event ID that approves a newer one.
    # ponytail: every version's whole record; fetch them by number if histories get long
    row = await db.fetchrow(f"""
        select s.*, array(select v from curation.version v where v.study_id = s.study_id order by n) as versions,
               array(select e from curation.event e where e.study_id = s.study_id order by id) as events
        from {STUDIES} where s.study_id = $1""", study_id)
    if row is None:
        return None
    versions = [dict(v) | {"record": json.loads(v["record"]), "lineage": _lineage(v["lineage"])} for v in row["versions"]]
    events = [dict(e) for e in row["events"]]
    return {**dict(row), "versions": versions, "events": events, "last_event": events[-1]["id"] if events else None,
            "record": versions[-1]["record"], "lineage": versions[-1]["lineage"]}


async def queue(db: asyncpg.Pool | asyncpg.Connection, state: str | None = None,
                curator: str | None = None) -> list[dict[str, Any]]:
    """Studies being curated, the longest untouched first."""
    return [dict(r) for r in await db.fetch(f"""
        select s.*, v.record->'fields'->>'title' as title,
               greatest(v.at, (select max(at) from curation.event e where e.study_id = s.study_id)) as updated_at
        from {STUDIES} join curation.version v on v.study_id = s.study_id and v.n = s.latest_version
        where ($1::text is null or s.state = $1) and ($2::text is null or s.curator = $2)
        order by updated_at, s.study_id""", state, curator)]


async def published(conn: asyncpg.Connection) -> list[tuple[str, Record, Lineages]]:
    """What `load.rebuild` adds to BugSigDB's own studies, or puts in place of them."""
    return [(r["study_id"], json.loads(r["record"]), _lineage(r["lineage"])) for r in await conn.fetch(f"""
        select s.study_id, v.record, v.lineage
        from {STUDIES} join curation.version v on v.study_id = s.study_id and v.n = s.published_version
        where not s.overtaken order by s.study_id""")]


def diff(old: Record, new: Record) -> list[dict[str, Any]]:
    """What changed, by the paths `checks` uses: `{"path", "old", "new"}` for a field ("title",
    "experiments/1/condition") or for a whole experiment or signature added (old is None) or removed (new is None),
    and `{"path": "experiments/1/signatures/2/taxa", "added", "removed"}`. The order of taxa is not a change."""
    changes: list[dict[str, Any]] = []

    def fields(path: str, a: dict, b: dict) -> None:
        a, b = a["fields"], b["fields"]
        changes.extend({"path": path + k, "old": a.get(k), "new": b.get(k)} for k in a | b if a.get(k) != b.get(k))

    def pairs(path: str, a: list[dict], b: list[dict]) -> list[tuple[str, dict, dict]]:
        before, after = {x["n"]: x for x in a}, {x["n"]: x for x in b}
        both = []
        for n in sorted(before | after):
            if n in before and n in after:
                both.append((f"{path}{n}/", before[n], after[n]))
            else:
                changes.append({"path": f"{path}{n}", "old": before.get(n), "new": after.get(n)})
        return both

    fields("", old, new)
    for path, e0, e1 in pairs("experiments/", old["experiments"], new["experiments"]):
        fields(path, e0, e1)
        for path_s, s0, s1 in pairs(f"{path}signatures/", e0["signatures"], e1["signatures"]):
            fields(path_s, s0, s1)
            t0, t1 = (Counter(tuple(sorted(t.items())) for t in s["taxa"]) for s in (s0, s1))
            if t0 != t1:
                changes.append({"path": f"{path_s}taxa", "added": [dict(t) for t in (t1 - t0).elements()],
                                "removed": [dict(t) for t in (t0 - t1).elements()]})
    return changes


@asynccontextmanager
async def _transaction(db: asyncpg.Pool | asyncpg.Connection) -> AsyncIterator[asyncpg.Connection]:
    if isinstance(db, asyncpg.Pool):
        async with db.acquire() as c, c.transaction():
            yield c
    else:
        async with db.transaction():
            yield db


def _lineage(text: str) -> Lineages:
    return {int(k): tuple(v) for k, v in json.loads(text).items()}


def _storable(study_id: str, record: Record, lineage: Lineages) -> None:
    """ValueError if the record could be saved but never published: a mistake of the calling code, not the curator's
    (those are `checks`)."""
    def need(ok: bool, what: str) -> None:
        if not ok:
            raise ValueError(f"study {study_id}: {what}")

    def fields(item: dict, known: dict) -> None:
        need(item["fields"].keys() <= known.keys(), f"unknown fields {item['fields'].keys() - known.keys()}")
        need(all(v is None or isinstance(v, str) and v for v in item["fields"].values()), "a blank field must be None")

    def numbered(items: list[dict], what: str) -> None:
        ns = [i["n"] for i in items]
        need(all(isinstance(n, int) and n > 0 for n in ns) and len(set(ns)) == len(ns), f"{what} numbers {ns}")

    need(record["study_id"] == study_id and study_id.strip() == study_id != "" and "/" not in study_id, "bad study ID")
    fields(record, STUDY_FIELDS)
    numbered(record["experiments"], "experiment")
    for e in record["experiments"]:
        fields(e, EXPERIMENT_FIELDS)
        numbered(e["signatures"], "signature")
        for s in e["signatures"]:
            fields(s, SIGNATURE_FIELDS)
            for t in s["taxa"]:
                if t["tax_id"] is None:
                    need(not set(t["name"]) & set(",;|"), f"taxon name {t['name']!r} has a separator in it")
                    continue
                ids, names = lineage.get(t["tax_id"], ("", ""))
                need(ids.split("|")[-1] == str(t["tax_id"]) and ids.count("|") == names.count("|")
                     and not set(names) & set(",;"), f"no usable lineage for taxon {t['tax_id']}")


async def _create(c: asyncpg.Connection, actor: Actor, study_id: str, upstream_hash: str | None) -> None:
    if await c.fetchval("""
            insert into curation.study (study_id, state, curator, latest_version, upstream_hash)
            values ($1, 'draft', $2, 1, $3) on conflict do nothing returning 1""",
                        study_id, actor.name, upstream_hash) is None:
        raise NotAllowed(f"Study {study_id} is already being curated here.")


async def _add_version(c: asyncpg.Connection, actor: Actor, study_id: str, n: int, record: Record,
                       lineage: Lineages) -> None:
    used = {t["tax_id"] for e in record["experiments"] for s in e["signatures"] for t in s["taxa"]} - {None}
    await c.execute(
        "insert into curation.version (study_id, n, record, lineage, author) values ($1, $2, $3, $4, $5)",
        study_id, n, json.dumps(record), json.dumps({t: lineage[t] for t in used}), actor.name)


_ANY = object()


async def _locked(c: asyncpg.Connection, study_id: str, last_event: Any = _ANY) -> asyncpg.Record:
    """The study's row, locked until the transaction ends, if `last_event` is still its last."""
    study = await c.fetchrow("select * from curation.study where study_id = $1 for update", study_id)
    if study is None:
        raise NotAllowed(f"Study {study_id} is not being curated here.")
    if last_event is not _ANY:
        events = [dict(e) for e in await c.fetch(
            "select * from curation.event where study_id = $1 order by id", study_id)]
        if last_event != (events[-1]["id"] if events else None):
            raise Stale(f"This study has changed since you opened it. It is now {study['state']}.",
                        [e for e in events if e["id"] > (last_event or 0)])
    return study


async def _record_event(c: asyncpg.Connection, study: asyncpg.Record, actor: Actor, to_state: str,
                        comment: str | None) -> dict[str, Any]:
    await c.execute("""insert into curation.event (study_id, actor, from_state, to_state, comment, version)
                       values ($1, $2, $3, $4, $5, $6)""",
                    study["study_id"], actor.name, study["state"], to_state, comment, study["latest_version"])
    await c.execute("update curation.study set state = $2 where study_id = $1", study["study_id"], to_state)
    return await get(c, study["study_id"])


def _only_curator(study: asyncpg.Record, actor: Actor) -> None:
    if actor.name != study["curator"]:
        raise NotAllowed(f"Only {study['curator']}, who started this draft, can do that.")


def _reviewable(study: asyncpg.Record, actor: Actor) -> None:
    if study["state"] != "submitted":
        raise Frozen(f"This study is {study['state']}, not waiting for review.")
    if not actor.reviewer:
        raise NotAllowed("Only a reviewer can do that.")


def _need_comment(comment: str) -> None:
    if not (comment and comment.strip()):
        raise NotAllowed("Please write a comment.")
