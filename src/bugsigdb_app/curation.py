"""Curating studies here: saved versions, review states, and who may do what. No HTTP. See docs/design/curation.md.

Every function that changes something takes the acting person, does all of it or nothing in one transaction,
and returns the study as `get` does. When it refuses, it raises a `Refused` whose text can be shown to that person.
Each takes a pool or a connection first.
"""

import copy
import json
import re
from collections import Counter
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime
from typing import Any

import asyncpg

from bugsigdb_app.checks import Finding, check, split_values
from bugsigdb_app.load import LOCK, PROVENANCE, doi_key, na, rebuild
from bugsigdb_app.records import (
    EXPERIMENT_FIELDS,
    SIGNATURE_FIELDS,
    STUDY_FIELDS,
    Lineages,
    Record,
    from_rows,
    lineages,
    without_na,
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
    upstream_hash text,  -- bsdb.source_study.hash of what a correction started from; null: BugSigDB did not have it
    upstream_version integer,  -- the version that is a copy of what the correction started from
    overtaken_at timestamptz  -- when BugSigDB overtook the published version; only a new correction clears it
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
-- Only if it is missing: `alter table` keeps every reader of the table waiting until the rebuild is done.
do $$ begin
    if not exists (select from information_schema.columns where table_schema = 'curation' and table_name = 'study'
                   and column_name = 'published_upstream_version') then
        -- upstream_version of the overtaken publication that a correction is to replace, for when that is discarded
        alter table curation.study add column published_upstream_version integer;
    end if;
end $$;
"""

# BugSigDB wins: `overtaken` once it changed a study corrected here, or has a paper first curated here
STUDIES = f"""
    (select s.*, s.overtaken_at is not null or case when s.upstream_hash is null then exists (
                select 1 from bsdb.source_study u where u.study_id = s.study_id
                    or u.pmid = v.record->'fields'->>'pmid' or u.doi = {doi_key("v.record->'fields'->>'doi'")})
            else not exists (
                select 1 from bsdb.source_study u where u.study_id = s.study_id and u.hash = s.upstream_hash)
            end as overtaken
    from curation.study s join curation.version v
        on v.study_id = s.study_id and v.n = coalesce(s.published_version, s.latest_version)) s
"""

# Run by every rebuild, so that a publication stays overtaken even if BugSigDB goes back to what it had. Not for a
# study that is not published: its draft can still be changed, and approving it checks again.
RECORD_OVERTAKEN = f"""
update curation.study set overtaken_at = now() where overtaken_at is null and study_id in (
    select s.study_id from {STUDIES} where s.overtaken and s.published_version is not null)
"""

# The signature fields that say who did what: filled in by `published`, whatever a version has in them
CREDITS = {k for k, column in SIGNATURE_FIELDS.items() if column in PROVENANCE}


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
        if (upstream := await _in_bugsigdb(c, study_id, record)) is not None:
            raise NotAllowed(f"BugSigDB already has this paper, as study {upstream}. Start a correction instead.")
        await _create(c, actor, study_id)
        await _add_version(c, actor, study_id, 1, without_na(record), {})
        return await get(c, study_id)


async def start_correction(db: asyncpg.Pool | asyncpg.Connection, actor: Actor, study_id: str) -> dict[str, Any]:
    """A draft that starts from the study as the site shows it: the one published here, or BugSigDB's. If BugSigDB
    overtook the one published here and then dropped the study, it starts from what was published here."""
    async with _transaction(db) as c:
        study = await get(c, study_id)
        if study and study["state"] != "published":
            raise Frozen(f"{study['curator']} is already working on this study ({study['state']}).")
        upstream = []
        if study is None or study["overtaken"]:
            upstream = await c.fetch("""
                select r.row, u.hash from bsdb.source_row r cross join bsdb.source_study u
                where u.study_id = $1 and starts_with(r.bsdb_id, 'bsdb:' || $1 || '/') order by r.ord""", study_id)
        if upstream:
            rows = [json.loads(r["row"]) for r in upstream]
            record, lineage = from_rows(rows)[study_id], lineages(rows)
        elif study:
            base = study["versions"][study["published_version"] - 1]
            record, lineage = base["record"], base["lineage"]
            if study["overtaken"] and (other := await _in_bugsigdb(c, study_id, record)) is not None:
                raise NotAllowed(f"BugSigDB has this paper as study {other}. Correct that one instead.")
        else:
            raise NotAllowed(f"BugSigDB has no study {study_id} to correct.")
        if study is None:
            await _create(c, actor, study_id)
        n = study["latest_version"] + 1 if study else 1
        await c.execute("update curation.study set state = 'draft', curator = $2, latest_version = $3 where study_id = $1",
                        study_id, actor.name, n)
        if study is None or study["overtaken"]:
            await c.execute("""update curation.study set published_version = null, overtaken_at = null,
                                   upstream_hash = $2, upstream_version = coalesce($3, upstream_version),
                                   published_upstream_version = upstream_version
                               where study_id = $1""", study_id, *((upstream[0]["hash"], n) if upstream else (None, None)))
        await _add_version(c, actor, study_id, n, record, lineage)
        return await get(c, study_id)


async def save(db: asyncpg.Pool | asyncpg.Connection, actor: Actor, study_id: str, record: Record,
               base_version: int, lineage: Lineages, at: datetime | None = None) -> dict[str, Any]:
    """Save a new version of a draft. `lineage` needs every taxon in the record (`vocab.lineage`). With `at`, the time of
    the version it starts from, a draft discarded and started again is not taken for the same one."""
    _storable(study_id, record, lineage)
    async with _transaction(db) as c:
        study = await _locked(c, study_id)
        await _need_latest(c, study, base_version, at)
        if study["state"] not in ("draft", "returned"):
            raise Frozen(f"This study is {study['state']} and can't be edited.")
        _only_curator(study, actor)
        await _add_version(c, actor, study_id, base_version + 1, without_na(record), lineage)
        await c.execute("update curation.study set latest_version = $2 where study_id = $1", study_id, base_version + 1)
        return await get(c, study_id)


async def submit(db: asyncpg.Pool | asyncpg.Connection, actor: Actor, study_id: str, last_event: int | None,
                 version: int, comment: str | None = None, at: datetime | None = None) -> dict[str, Any]:
    """Hand a draft to the reviewers. `last_event` is the ID of the last event the person saw, None if there was none;
    `version` is the version they saw, since a save is not an event, and `at` its time, as in `save`."""
    async with _transaction(db) as c:
        study = await _locked(c, study_id, last_event)
        await _need_latest(c, study, version, at)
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


async def discard(db: asyncpg.Pool | asyncpg.Connection, actor: Actor, study_id: str, last_event: int | None,
                  version: int, at: datetime | None = None) -> dict[str, Any] | None:
    """Give up a draft, naming what the person saw as `submit` does. A study never published here is deleted, and None
    returned. Otherwise its last publication is copied to a new version and is the published one again; the draft stays in
    the history. If a correction had replaced an overtaken publication, that one is overtaken again."""
    async with _transaction(db) as c:
        study = await _locked(c, study_id, last_event)
        await _need_latest(c, study, version, at)
        if study["state"] not in ("draft", "returned"):
            raise Frozen(f"This study is {study['state']}, so there is no draft to discard.")
        _only_curator(study, actor)
        last = await c.fetchrow("""
            select v.* from curation.version v join curation.event e on e.study_id = v.study_id and e.version = v.n
            where v.study_id = $1 and e.to_state = 'published' order by v.n desc limit 1""", study_id)
        if last is None:
            for table in ("event", "version", "study"):
                await c.execute(f"delete from curation.{table} where study_id = $1", study_id)
            return None
        await _add_version(c, actor, study_id, version + 1, json.loads(last["record"]), _lineage(last["lineage"]))
        study = await c.fetchrow("""
            update curation.study set latest_version = $2, published_version = $2,
                overtaken_at = case when published_version is null then now() else overtaken_at end,
                upstream_version = case when published_version is null then published_upstream_version else upstream_version end
            where study_id = $1 returning *""", study_id, version + 1)
        # `study` still has the draft's state, so the event says what it was
        return await _record_event(c, study, actor, "published", None)


async def comment(db: asyncpg.Pool | asyncpg.Connection, actor: Actor, study_id: str, last_event: int | None,
                  comment: str) -> dict[str, Any]:
    async with _transaction(db) as c:
        study = await _locked(c, study_id, last_event)
        _need_comment(comment)
        return await _record_event(c, study, actor, study["state"], comment)


async def get(db: asyncpg.Pool | asyncpg.Connection, study_id: str) -> dict[str, Any] | None:
    """The study's row in curation.study plus `overtaken`, `versions` and `events` (oldest first), `last_event` (its
    ID, for the next transition), and the latest version's `record` and `lineage`."""
    row = await db.fetchrow(f"{HISTORIES} where s.study_id = $1", study_id)
    return _study(row) if row else None


# One statement, so that a reviewer never gets an old record with the event ID that approves a newer one, and an
# export never mixes the site before a refresh with the site after it.
# ponytail: every version's whole record; fetch them by number if histories get long
HISTORIES = f"""
    select s.*, array(select v from curation.version v where v.study_id = s.study_id order by n) as versions,
           array(select e from curation.event e where e.study_id = s.study_id order by id) as events
    from {STUDIES}"""


def _study(row: asyncpg.Record) -> dict[str, Any]:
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
    """What `load.rebuild` adds to BugSigDB's own studies, or puts in place of them, and what an export must use:
    unlike the stored versions, these records say who curated and reviewed what."""
    out = []
    for row in await conn.fetch(f"""
            select h.*, array(select r.row from bsdb.source_row r where h.upstream_hash is not null
                              and starts_with(r.bsdb_id, 'bsdb:' || h.study_id || '/') order by r.ord) as upstream
            from ({HISTORIES} where s.published_version is not null and not s.overtaken) h order by h.study_id"""):
        study = _study(row)
        upstream = from_rows(json.loads(r) for r in row["upstream"]).get(study["study_id"])
        out.append((study["study_id"], _credited(study, upstream),
                    study["versions"][study["published_version"] - 1]["lineage"]))
    return out


def _credited(study: dict[str, Any], upstream: Record | None) -> Record:
    """The published version with CREDITS and the review state filled in, in the dump's own formats. Goes through the
    publications in order: a signature keeps the credits it had until a publication adds or changes it. `upstream`
    is BugSigDB's study as it is now: its content is what the correction started from, its credits may be newer."""
    start = study["upstream_version"] or 0
    before = upstream or (study["versions"][start - 1]["record"] if start else None)
    for event in study["events"]:
        if (event["from_state"], event["to_state"]) != ("submitted", "published") or event["version"] <= start:
            continue  # nobody gets credit for a comment, or for discarding a draft
        version = study["versions"][event["version"] - 1]
        record = copy.deepcopy(version["record"])
        record["fields"]["review_state"] = "Reviewed"
        old = before or {"fields": {}, "experiments": []}
        credits = {f"experiments/{e['n']}/signatures/{s['n']}": {k: s["fields"].get(k) for k in CREDITS}
                   for e in old["experiments"] for s in e["signatures"]}
        changes = [c["path"].rpartition("/") for c in diff(old, record)]
        changed = {path for path, _, field in changes if field not in CREDITS}
        for e in record["experiments"]:
            for s in e["signatures"]:
                path = f"experiments/{e['n']}/signatures/{s['n']}"
                credit = credits.get(path) or dict.fromkeys(CREDITS) | {
                    "curator": version["author"], "curated_date": f"{version['at'].day} {version['at']:%B %Y}",
                    "state": "Complete"}
                if path in changed or path not in credits:
                    credit["reviewer"] = event["actor"]
                    if before:
                        editors = split_values(credit["revision_editor"])
                        credit["revision_editor"] = ",".join(sorted({*editors, version["author"]}))
                s["fields"] |= credit
        before = record
    return before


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
    """Takes LOCK first: everything here locks a study's row and then reads bsdb.source_study, and a refresh replaces
    that table and then updates the rows of the studies it overtakes."""
    # ponytail: so a save waits for a running approval, a few seconds
    if isinstance(db, asyncpg.Pool):
        async with db.acquire() as c, _transaction(c):
            yield c
    else:
        async with db.transaction():
            await db.execute(LOCK)
            yield db


def _lineage(text: str) -> Lineages:
    return {int(k): tuple(v) for k, v in json.loads(text).items()}


MAX_INT = 2**31 - 1  # Postgres integer, the type of every number in `bsdb`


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
        need(all(type(n) is int and 0 < n <= MAX_INT for n in ns) and len(set(ns)) == len(ns), f"{what} numbers {ns}")

    need(record["study_id"] == study_id and na(study_id) and study_id.strip() == study_id and "/" not in study_id, "bad study ID")
    fields(record, STUDY_FIELDS)
    numbered(record["experiments"], "experiment")
    for e in record["experiments"]:
        fields(e, EXPERIMENT_FIELDS)
        numbered(e["signatures"], "signature")
        for s in e["signatures"]:
            fields(s, SIGNATURE_FIELDS)
            for t in s["taxa"]:
                if t["tax_id"] is None:
                    # the dump has names like "g__Unknown|s__Unknown species" too; what separates taxa can't be in one
                    need(not set(t["name"]) & set(",;"), f"taxon name {t['name']!r} has a separator in it")
                    continue
                ids, names = lineage.get(t["tax_id"], ("", ""))
                need(ids.split("|")[-1] == str(t["tax_id"]) and ids.count("|") == names.count("|")
                     and all(re.fullmatch("[1-9][0-9]*", i) and int(i) <= MAX_INT for i in ids.split("|"))
                     and not set(names) & set(",;"), f"no usable lineage for taxon {t['tax_id']}")


async def _in_bugsigdb(c: asyncpg.Connection, study_id: str, record: Record) -> str | None:
    """The ID of BugSigDB's own study of the same paper."""
    return await c.fetchval(
        f"select study_id from bsdb.source_study where study_id = $1 or pmid = $2 or doi = {doi_key('$3::text')}",
        study_id, record["fields"].get("pmid"), record["fields"].get("doi"))


async def _create(c: asyncpg.Connection, actor: Actor, study_id: str) -> None:
    if await c.fetchval("""
            insert into curation.study (study_id, state, curator, latest_version)
            values ($1, 'draft', $2, 1) on conflict do nothing returning 1""", study_id, actor.name) is None:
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


async def _need_latest(c: asyncpg.Connection, study: asyncpg.Record, version: int, at: datetime | None) -> None:
    if study["latest_version"] != version:
        newer = [v for v in (await get(c, study["study_id"]))["versions"] if v["n"] > version]
        raise Stale(f"This study is now at version {study['latest_version']}; you have version {version} open.", newer)
    if at and at != await c.fetchval("select at from curation.version where study_id = $1 and n = $2", study["study_id"], version):
        raise Stale("This draft was discarded and started again after you opened it.", [])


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
    if not (comment and na(comment.strip())):
        raise NotAllowed("Please write a comment.")
