"""Read-side queries. REST, MCP and the HTML pages all call these.

Signatures "of" a taxon include its descendants': a genus card covers its
species. bsdb.taxon_ancestor (closure, self at depth 0) makes that one join.

Studies published here have origin 'sandbox'. They count like any other, so whatever shows them or counts them
also says so: `origin` on a study or signature, `n_sandbox_*` beside a count.

A rebuild replaces every table here, so read them only in a `snapshot`.
"""

import math
import re
from collections import Counter
from collections.abc import AsyncIterator, Iterable
from contextlib import asynccontextmanager
from typing import Any
from urllib.parse import quote

import asyncpg


@asynccontextmanager
async def snapshot(pool: asyncpg.Pool) -> AsyncIterator[asyncpg.Connection]:
    """A connection on which every query sees the same rebuild. The lock is the one `load.SWAP` starts with: taken
    before anything else, so that a reader is wholly before a swap or wholly after it and the two can't deadlock,
    and before the snapshot, which would otherwise find the new tables empty."""
    async with pool.acquire() as c, c.transaction(isolation="repeatable_read", readonly=True):
        await c.execute("lock table bsdb.study in access share mode")
        yield c


async def _fetch(pool: asyncpg.Pool, sql: str, *args: Any) -> list[asyncpg.Record]:
    async with snapshot(pool) as c:
        return await c.fetch(sql, *args)


# signatures in the subtree of $1, one row per (signature, linked taxon)
SUBTREE = """
    from bsdb.taxon_ancestor a
    join bsdb.signature_taxon st on st.tax_id = a.tax_id
    join bsdb.signature_full s on s.bsdb_id = st.bsdb_id
    where a.ancestor_id = $1
"""


# `study_id = SANDBOX`: is it a sandbox study?
SANDBOX = "any(array(select study_id from bsdb.study where origin = 'sandbox'))"


def origin_of(study_id: str) -> str:
    """SQL column `origin` for the study named by the column `study_id`."""
    return f"case when {study_id} = {SANDBOX} then 'sandbox' else 'bugsigdb' end as origin"


# per taxon, its sandbox signatures and studies, its own and below. Join it (`using (tax_id)`) so that it is
# worked out once per query, from the sandbox side: a study page asks about thousands of taxa.
SANDBOX_TAXA = f"""(select sa.ancestor_id as tax_id, count(distinct sx.bsdb_id) as signatures,
           count(distinct sg.study_id) as studies,
           count(distinct sx.bsdb_id) filter (where sg.direction = 'increased') as increased,
           count(distinct sx.bsdb_id) filter (where sg.direction = 'decreased') as decreased
    from bsdb.signature sg join bsdb.signature_taxon sx using (bsdb_id)
    join bsdb.taxon_ancestor sa on sa.tax_id = sx.tax_id
    where sg.study_id = {SANDBOX} group by 1) as sandbox"""
N_SANDBOX_SIGNATURES = "coalesce(sandbox.signatures, 0) as n_sandbox_signatures"
N_SANDBOX_DIRECTIONS = ("coalesce(sandbox.increased, 0) as n_sandbox_increased, "
                        "coalesce(sandbox.decreased, 0) as n_sandbox_decreased")


def rows(rs) -> list[dict[str, Any]]:
    return [dict(r) for r in rs]


def wiki(*parts: str | None) -> str:
    return "https://bugsigdb.org/" + "/".join(quote((p or "").replace(" ", "_")) for p in parts)


async def _original_url(c, study_id: str) -> str | None:
    """BugSigDB's page of a study corrected here; None for a study first curated here."""
    name = await c.fetchval("""
        select r.row->>'Study' from bsdb.source_study u
        join bsdb.source_row r on starts_with(r.bsdb_id, 'bsdb:' || u.study_id || '/')
        where u.study_id = $1 limit 1""", study_id)
    return wiki(name) if name else None


async def get_taxon(pool: asyncpg.Pool, tax_id: int, signature_limit: int = 100) -> dict[str, Any] | None:
    """A taxon card: lineage, children, signature summary and list (own and descendants'), traits."""
    async with snapshot(pool) as c:
        taxon = await c.fetchrow(f"""
            select tax_id, name, rank, n_signatures, n_studies, n_increased, n_decreased, {N_SANDBOX_SIGNATURES},
                   coalesce(sandbox.studies, 0) as n_sandbox_studies, {N_SANDBOX_DIRECTIONS}
            from bsdb.taxon left join {SANDBOX_TAXA} using (tax_id) where tax_id = $1""", tax_id)
        if taxon is None:
            return None
        lineage = await c.fetch("""
            select t.tax_id, t.name, t.rank from bsdb.taxon_ancestor a join bsdb.taxon t on t.tax_id = a.ancestor_id
            where a.tax_id = $1 and a.depth > 0 order by a.depth desc""", tax_id)
        children = await c.fetch(f"""
            select tax_id, name, rank, n_signatures, {N_SANDBOX_SIGNATURES}
            from bsdb.taxon left join {SANDBOX_TAXA} using (tax_id)
            where parent_id = $1 order by n_signatures desc, name""", tax_id)
        direction = await c.fetch(f"""
            select coalesce(s.direction, 'NA') as direction, count(distinct s.bsdb_id) as n {SUBTREE}
            group by 1 order by n desc""", tax_id)
        direct = await c.fetchrow(f"""
            select count(*) as n_direct, count(*) filter (where s.study_id = {SANDBOX}) as n_sandbox_direct
            from bsdb.signature_taxon join bsdb.signature s using (bsdb_id) where tax_id = $1""", tax_id)
        conditions = await c.fetch(f"""
            select ec.ontology_id, cn.name as condition,
                   count(distinct s.bsdb_id) filter (where s.study_id = {SANDBOX}) as n_sandbox_signatures,
                   count(distinct s.study_id) filter (where s.study_id = {SANDBOX}) as n_sandbox_studies,
                   count(distinct s.bsdb_id) filter (
                       where s.direction = 'increased' and s.study_id = {SANDBOX}) as n_sandbox_increased,
                   count(distinct s.bsdb_id) filter (
                       where s.direction = 'decreased' and s.study_id = {SANDBOX}) as n_sandbox_decreased,
                   count(distinct s.bsdb_id) filter (where s.direction = 'increased') as increased,
                   count(distinct s.bsdb_id) filter (where s.direction = 'decreased') as decreased,
                   count(distinct s.study_id) as studies
            from bsdb.taxon_ancestor a
            join bsdb.signature_taxon st on st.tax_id = a.tax_id
            join bsdb.signature s on s.bsdb_id = st.bsdb_id
            join bsdb.experiment_condition ec on (ec.study_id, ec.experiment_id) = (s.study_id, s.experiment_id)
            join bsdb.condition cn on cn.ontology_id = ec.ontology_id
            where a.ancestor_id = $1
            group by ec.ontology_id, cn.name order by count(distinct s.bsdb_id) desc, cn.name limit 15""", tax_id)
        body_sites = await c.fetch(f"""
            select min(s.body_site) as body_site, count(distinct s.bsdb_id) as n,
                   count(distinct s.bsdb_id) filter (where s.study_id = {SANDBOX}) as n_sandbox_signatures
            {SUBTREE} and s.body_site is not null
            group by lower(s.body_site) order by n desc limit 8""", tax_id)
        # one row per signature; via_* names the closest linked taxon (the card's own, if linked)
        signatures = await c.fetch(f"""
            select * from (
                select distinct on (s.bsdb_id) s.bsdb_id, s.study_id, s.experiment_id, s.signature_id, s.pmid, s.title,
                       s.year, s.condition, s.body_site, s.host_species, s.group0, s.group1, s.direction,
                       st.tax_id as via_tax_id, vt.name as via_name, {origin_of('s.study_id')}
                from bsdb.taxon_ancestor a
                join bsdb.signature_taxon st on st.tax_id = a.tax_id
                join bsdb.signature_full s on s.bsdb_id = st.bsdb_id
                join bsdb.taxon vt on vt.tax_id = st.tax_id
                where a.ancestor_id = $1
                order by s.bsdb_id, a.depth
            ) x order by (via_tax_id = $1) desc, year desc nulls last, bsdb_id
            limit $2""", tax_id, signature_limit)
        traits = await c.fetch("""
            select attribute, value, attribute_type, evidence, frequency, score, attribute_source, confidence
            from bsdb.trait where tax_id = $1 order by attribute, score desc nulls last""", tax_id)
    return {
        **dict(taxon),
        **dict(direct),
        "lineage": rows(lineage),
        "children": rows(children),
        "signature_counts": {r["direction"]: r["n"] for r in direction},
        "conditions": rows(conditions),
        "body_sites": rows(body_sites),
        "signatures": rows(signatures),
        "traits": rows(traits),
    }


async def search_taxa(pool: asyncpg.Pool, q: str, limit: int = 20) -> list[dict[str, Any]]:
    """Taxa whose name contains `q` (case-insensitive) or with that NCBI ID, most-studied first."""
    return rows(await _fetch(pool, f"""
        select tax_id, name, rank, n_signatures as signatures, n_increased, n_decreased,
               {N_SANDBOX_SIGNATURES}, {N_SANDBOX_DIRECTIONS}
        from bsdb.taxon left join {SANDBOX_TAXA} using (tax_id)
        where name ilike '%' || $1 || '%' or tax_id::text = $1
        order by (lower(name) = lower($1)) desc, (lower(name) like lower($1) || '%') desc,
                 n_signatures desc, name
        limit $2""", q.strip(), limit))


async def top_taxa(c: asyncpg.Connection, rank: str, limit: int = 12) -> list[dict[str, Any]]:
    return rows(await c.fetch(f"""
        select tax_id, name, rank, n_signatures, n_studies, n_increased, n_decreased, {N_SANDBOX_SIGNATURES},
               {N_SANDBOX_DIRECTIONS}
        from bsdb.taxon left join {SANDBOX_TAXA} using (tax_id) where rank = $1 order by n_signatures desc limit $2""", rank, limit))


async def stats(c: asyncpg.Connection) -> dict[str, int]:
    return dict(await c.fetchrow(f"""
        select (select count(*) from bsdb.signature where study_id = {SANDBOX}) as n_sandbox_signatures,
               (select count(distinct study_id) from bsdb.signature where study_id = {SANDBOX}) as n_sandbox_studies,
               (select count(*) from bsdb.taxon) as taxa,
               (select count(*) from bsdb.signature) as signatures,
               (select count(distinct study_id) from bsdb.signature) as studies,
               (select count(distinct tax_id) from bsdb.trait) as taxa_with_traits"""))


def sign_test(up: int, down: int) -> float:
    """Two-sided exact binomial (sign) test of up vs down against p = 0.5."""
    n = up + down
    if n == 0:
        return 1.0
    k = min(up, down)
    return min(1.0, 2 * sum(math.comb(n, i) for i in range(k + 1)) / 2**n)


STUDY_SUMMARY = "select study_id, name, title, year, pmid, doi, journal, origin from bsdb.study where study_id = $1"

# per-signature taxa, most-studied first
SIGNATURE_TAXA = f"""
    select st.bsdb_id, t.tax_id, t.name, t.rank, st.n_listed, t.n_signatures, {N_SANDBOX_SIGNATURES}
    from bsdb.signature_taxon st join bsdb.taxon t using (tax_id) left join {SANDBOX_TAXA} using (tax_id)
    where st.bsdb_id = any($1::text[])
    order by st.bsdb_id, t.n_signatures desc, t.name
"""


async def _conditions_for(c, study_id: str) -> dict[int, list[dict]]:
    out: dict[int, list[dict]] = {}
    for r in await c.fetch("""
            select ec.experiment_id, ec.ontology_id, cn.name from bsdb.experiment_condition ec
            join bsdb.condition cn using (ontology_id) where ec.study_id = $1 order by cn.name""", study_id):
        out.setdefault(r["experiment_id"], []).append({"ontology_id": r["ontology_id"], "name": r["name"]})
    return out


async def _taxa_for(c, bsdb_ids: list[str]) -> dict[str, dict[str, Any]]:
    """What each signature lists: `taxa`, and the `names_without_id` (None: the dump has no name either), which are in
    no other table, so in no taxon's card or count."""
    out: dict[str, dict[str, Any]] = {i: {"taxa": [], "names_without_id": [], "n_without_id": 0} for i in bsdb_ids}
    for r in await c.fetch(SIGNATURE_TAXA, bsdb_ids):
        out[r["bsdb_id"]]["taxa"].append(
            {k: r[k] for k in ("tax_id", "name", "rank", "n_listed", "n_signatures", "n_sandbox_signatures")})
    for r in await c.fetch(
            "select bsdb_id, name from bsdb.signature_name where bsdb_id = any($1::text[]) order by name", bsdb_ids):
        out[r["bsdb_id"]]["names_without_id"].append(r["name"] or None)
        out[r["bsdb_id"]]["n_without_id"] += 1
    return out


async def get_study(pool: asyncpg.Pool, study_id: str) -> dict[str, Any] | None:
    """A study with its experiments, each with conditions and signatures (with taxa)."""
    async with snapshot(pool) as c:
        study = await c.fetchrow("select * from bsdb.study where study_id = $1", study_id)
        if study is None:
            return None
        experiments = rows(await c.fetch(
            "select * from bsdb.experiment where study_id = $1 order by experiment_id", study_id))
        sigs = rows(await c.fetch("""
            select bsdb_id, experiment_id, signature_id, name, direction, source, description
            from bsdb.signature where study_id = $1 order by experiment_id, signature_id""", study_id))
        conditions = await _conditions_for(c, study_id)
        taxa = await _taxa_for(c, [s["bsdb_id"] for s in sigs])
        original_url = await _original_url(c, study_id) if study["origin"] == "sandbox" else None
    for s in sigs:
        s |= taxa[s["bsdb_id"]]
    for e in experiments:
        e["conditions"] = conditions.get(e["experiment_id"], [])
        e["signatures"] = [s for s in sigs if s["experiment_id"] == e["experiment_id"]]
    return {**dict(study), "original_url": original_url, "experiments": experiments, "n_signatures": len(sigs)}


async def get_experiment(pool: asyncpg.Pool, study_id: str, experiment_id: int) -> dict[str, Any] | None:
    """An experiment: groups, methods, diversity, conditions, and its signatures with taxa."""
    async with snapshot(pool) as c:
        e = await c.fetchrow("select * from bsdb.experiment where study_id = $1 and experiment_id = $2",
                             study_id, experiment_id)
        if e is None:
            return None
        study = await c.fetchrow(STUDY_SUMMARY, study_id)
        sigs = rows(await c.fetch("""
            select bsdb_id, signature_id, name, direction, source, description, curator, curated_date, state
            from bsdb.signature where study_id = $1 and experiment_id = $2 order by signature_id""",
                                  study_id, experiment_id))
        conditions = (await _conditions_for(c, study_id)).get(experiment_id, [])
        siblings = await c.fetch(
            "select experiment_id, name from bsdb.experiment where study_id = $1 order by experiment_id", study_id)
        taxa = await _taxa_for(c, [s["bsdb_id"] for s in sigs])
        original_url = await _original_url(c, study_id) if study["origin"] == "sandbox" else None
    for s in sigs:
        s |= taxa[s["bsdb_id"]]
    return {**dict(e), "origin": study["origin"], "original_url": original_url,
            "study": dict(study), "conditions": conditions, "signatures": sigs,
            "experiments": rows(siblings)}


async def get_signature(pool: asyncpg.Pool, study_id: str, experiment_id: int, signature_id: int,
                        similar_limit: int = 10) -> dict[str, Any] | None:
    """A signature with its taxa, its experiment and study, and the most similar signatures (Jaccard)."""
    bsdb_id = f"bsdb:{study_id}/{experiment_id}/{signature_id}"
    async with snapshot(pool) as c:
        s = await c.fetchrow("select * from bsdb.signature where bsdb_id = $1", bsdb_id)
        if s is None:
            return None
        e = await c.fetchrow("""
            select experiment_id, name, condition, body_site, host_species, group0, group1, n0, n1,
                   sequencing_type, test from bsdb.experiment where study_id = $1 and experiment_id = $2""",
                             study_id, experiment_id)
        study = await c.fetchrow(STUDY_SUMMARY, study_id)
        conditions = (await _conditions_for(c, study_id)).get(experiment_id, [])
        taxa = (await _taxa_for(c, [bsdb_id]))[bsdb_id]
        # ponytail: Jaccard over directly linked taxa, scanned per request (~20 ms); precompute if it grows
        original_url = await _original_url(c, study_id) if study["origin"] == "sandbox" else None
        similar = await c.fetch(f"""
            with mine as (select tax_id from bsdb.signature_taxon where bsdb_id = $1),
            overlap as (
                select st.bsdb_id, count(*) as shared from bsdb.signature_taxon st
                join mine using (tax_id) where st.bsdb_id <> $1 group by st.bsdb_id
                having count(*) >= least(2, (select count(*) from mine))  -- one shared taxon says little
            ),
            sizes as (
                select bsdb_id, count(*) as n from bsdb.signature_taxon
                where bsdb_id in (select bsdb_id from overlap) group by bsdb_id
            )
            select o.bsdb_id, o.shared, round(o.shared::numeric / (z.n + (select count(*) from mine) - o.shared), 3)::float8
                   as jaccard, f.study_id, f.experiment_id, f.signature_id, f.direction, f.condition, f.title, f.year,
                   {origin_of('f.study_id')}
            from overlap o join sizes z using (bsdb_id) join bsdb.signature_full f using (bsdb_id)
            order by jaccard desc, o.shared desc limit $2""", bsdb_id, similar_limit)
    return {**dict(s), "origin": study["origin"], "original_url": original_url,
            "experiment": dict(e), "study": dict(study), "conditions": conditions,
            **taxa, "similar": rows(similar)}


async def search_studies(pool: asyncpg.Pool, q: str = "", limit: int = 50, offset: int = 0) -> list[dict[str, Any]]:
    """Studies whose title, authors, journal, PMID or DOI contain `q`; newest first."""
    return rows(await _fetch(pool, """
        select st.study_id, st.name, st.title, st.authors, st.journal, st.year, st.pmid, st.origin,
               (select count(*) from bsdb.experiment e where e.study_id = st.study_id) as n_experiments,
               (select count(*) from bsdb.signature s where s.study_id = st.study_id) as n_signatures
        from bsdb.study st
        where $1 = '' or concat_ws(' ', st.title, st.authors, st.journal, st.pmid, st.doi, st.study_id) ilike '%' || $1 || '%'
        order by st.year desc nulls last, st.study_id desc
        limit $2 offset $3""", q.strip(), limit, offset))


async def list_conditions(pool: asyncpg.Pool, q: str = "", limit: int = 2000) -> list[dict[str, Any]]:
    """Conditions (EFO/MONDO/... terms) by number of signatures."""
    return rows(await _fetch(pool, f"""
        select cn.ontology_id, cn.name,
               count(distinct ec.study_id) filter (where ec.study_id = {SANDBOX}) as n_sandbox_studies,
               count(distinct (ec.study_id, ec.experiment_id)) filter (
                   where ec.study_id = {SANDBOX}) as n_sandbox_experiments,
               count(s.bsdb_id) filter (where ec.study_id = {SANDBOX}) as n_sandbox_signatures,
               count(distinct ec.study_id) as n_studies,
               count(distinct (ec.study_id, ec.experiment_id)) as n_experiments,
               count(s.bsdb_id) as n_signatures
        from bsdb.condition cn
        join bsdb.experiment_condition ec using (ontology_id)
        left join bsdb.signature s on (s.study_id, s.experiment_id) = (ec.study_id, ec.experiment_id)
        where $1 = '' or cn.name ilike '%' || $1 || '%' or cn.ontology_id ilike $1
        group by cn.ontology_id, cn.name
        order by n_signatures desc, cn.name limit $2""", q.strip(), limit))


async def get_condition(pool: asyncpg.Pool, ontology_id: str, taxa_limit: int = 150,
                        min_signatures: int = 2, order: str = "consistency") -> dict[str, Any] | None:
    """A condition: its studies, body sites, and the taxa reported in its signatures, with how
    consistently each goes up or down (sign test). Counts are of directly linked taxa, not roll-ups."""
    async with snapshot(pool) as c:
        cond = await c.fetchrow("select ontology_id, name from bsdb.condition where ontology_id = $1", ontology_id)
        if cond is None:
            return None
        studies = await c.fetch("""
            select st.study_id, st.name, st.title, st.year, st.pmid, st.origin,
                   count(distinct ec.experiment_id) as n_experiments, count(s.bsdb_id) as n_signatures
            from bsdb.experiment_condition ec
            join bsdb.study st using (study_id)
            left join bsdb.signature s on (s.study_id, s.experiment_id) = (ec.study_id, ec.experiment_id)
            where ec.ontology_id = $1
            group by st.study_id order by st.year desc nulls last, st.study_id""", ontology_id)
        body_sites = await c.fetch(f"""
            select min(e.body_site) as body_site, count(*) as n,
                   count(*) filter (where ec.study_id = {SANDBOX}) as n_sandbox_experiments
            from bsdb.experiment_condition ec
            join bsdb.experiment e using (study_id, experiment_id)
            where ec.ontology_id = $1 and e.body_site is not null
            group by lower(e.body_site) order by n desc limit 8""", ontology_id)
        taxa = await c.fetch(f"""
            select t.tax_id, t.name, t.rank,
                   count(*) filter (where s.study_id = {SANDBOX}) as n_sandbox_signatures,
                   count(*) filter (where s.direction = 'increased') as increased,
                   count(*) filter (where s.direction = 'decreased') as decreased,
                   count(distinct s.study_id) as studies
            from bsdb.experiment_condition ec
            join bsdb.signature s on (s.study_id, s.experiment_id) = (ec.study_id, ec.experiment_id)
            join bsdb.signature_taxon st using (bsdb_id)
            join bsdb.taxon t using (tax_id)
            where ec.ontology_id = $1
            group by t.tax_id having count(*) >= $2""", ontology_id, min_signatures)
    taxa = rows(taxa)
    for t in taxa:
        t["p"] = sign_test(t["increased"], t["decreased"])
    if order == "signatures":  # most-reported first
        taxa.sort(key=lambda t: (-(t["increased"] + t["decreased"]), t["p"], t["name"]))
    else:  # most consistent direction first
        taxa.sort(key=lambda t: (t["p"], -(t["increased"] + t["decreased"]), t["name"]))
    n_sig = sum(s["n_signatures"] for s in studies)
    sandbox = [s for s in studies if s["origin"] == "sandbox"]
    return {**dict(cond), "n_studies": len(studies), "n_signatures": n_sig,
            "n_sandbox_studies": len(sandbox), "n_sandbox_signatures": sum(s["n_signatures"] for s in sandbox),
            "n_sandbox_experiments": sum(s["n_experiments"] for s in sandbox),
            "n_experiments": sum(s["n_experiments"] for s in studies),
            "studies": rows(studies), "body_sites": rows(body_sites),
            "n_taxa": len(taxa), "taxa": taxa[:taxa_limit]}


MATRIX_RANKS = ("genus", "species", "family", "phylum")
# An experiment that sampled several sites ('Feces,Saliva') counts for each of them. $1 is one site, in lowercase.
AT_SITE = "$1::text = any(string_to_array(lower(e.body_site), ','))"


def choose(terms: Iterable[str], known: list[dict[str, Any]], key: str) -> tuple[list, list[dict[str, Any]]]:
    """The `key`s of what a reader named by ID, name or part of a name; and the terms that fit none, or several."""
    chosen, unclear = [], []
    for term in dict.fromkeys(t.strip() for t in terms if t.strip()):
        low = term.lower()
        hits = ([x for x in known if str(x[key]).lower() == low] or [x for x in known if x["name"].lower() == low]
                or [x for x in known if low in x["name"].lower()])
        if len(hits) == 1:
            chosen.append(hits[0][key])
        else:
            unclear.append({"term": term, "n": len(hits), "matches": hits[:8]})
    return list(dict.fromkeys(chosen)), unclear


async def get_matrix(pool: asyncpg.Pool, site: str = "feces", rank: str = "genus", conditions: Iterable[str] = (),
                     taxa: Iterable[str] = (), n_conditions: int = 10, n_taxa: int = 25) -> dict[str, Any]:
    """Taxa by conditions at one body site. A cell has the number of studies that report the taxon only increased, only
    decreased, or both; descendants count for their taxon. `conditions` and `taxa` (any rank) are IDs or names; without
    them, those with the most studies. `choices` is what a form can offer."""
    site = site.strip().lower()
    async with snapshot(pool) as c:
        sites = rows(await c.fetch("""
            select mode() within group (order by x) as name, count(distinct study_id) as n_studies
            from bsdb.experiment, unnest(string_to_array(body_site, ',')) x group by lower(x) order by 2 desc, 1"""))
        known = rows(await c.fetch(f"""
            select cn.ontology_id, cn.name, count(distinct e.study_id) as n_studies,
                   count(distinct e.study_id) filter (where e.study_id = {SANDBOX}) as n_sandbox_studies
            from bsdb.condition cn join bsdb.experiment_condition ec using (ontology_id)
            left join bsdb.experiment e on (e.study_id, e.experiment_id) = (ec.study_id, ec.experiment_id) and {AT_SITE}
            group by 1, 2 order by 3 desc, 2""", site))
        known_taxa = rows(await c.fetch(
            "select tax_id, name, rank, n_studies from bsdb.taxon where n_studies > 0 order by n_studies desc, name"))
        cols, unclear_conditions = choose(conditions, known, "ontology_id")
        tax_ids, unclear_taxa = choose(taxa, known_taxa, "tax_id")
        chosen = {"conditions": cols, "taxa": tax_ids}
        if not cols and not tax_ids:
            cols = [x["ontology_id"] for x in known[:n_conditions] if x["n_studies"]]
        counts = await c.fetch(f"""
            with sig as materialized (
                select ec.ontology_id, s.study_id, s.bsdb_id, s.direction from bsdb.experiment e
                join bsdb.experiment_condition ec using (study_id, experiment_id)
                join bsdb.signature s using (study_id, experiment_id)
                where {AT_SITE} and s.direction is not null and ($2::text[] = '{{}}' or ec.ontology_id = any($2))
            ), counted as materialized (
                select a.tax_id, a.ancestor_id from bsdb.taxon_ancestor a join bsdb.taxon t on t.tax_id = a.ancestor_id
                where case when $3::int[] = '{{}}' then t.rank = $4 else t.tax_id = any($3) end
            ), reported as (
                select ontology_id, ancestor_id as tax_id, study_id, study_id = {SANDBOX} as sandbox,
                       bool_or(direction = 'increased') as up, bool_or(direction = 'decreased') as down
                from sig join bsdb.signature_taxon using (bsdb_id) join counted using (tax_id) group by 1, 2, 3
            )
            select ontology_id, tax_id, count(distinct study_id) as n_studies,
                   count(*) filter (where up and not down) as increased,
                   count(*) filter (where down and not up) as decreased, count(*) filter (where up and down) as both,
                   count(*) filter (where sandbox) as n_sandbox_studies
            from reported group by grouping sets ((ontology_id, tax_id), (ontology_id), (tax_id))
            order by n_studies desc, ontology_id, tax_id""", site, cols, tax_ids, rank)
    cols = cols or [r["ontology_id"] for r in counts if r["tax_id"] is None][:n_conditions]
    ranked = [r["tax_id"] for r in counts if r["ontology_id"] is None]
    cells = {(r["tax_id"], r["ontology_id"]): dict(r) for r in counts}
    condition, taxon = {x["ontology_id"]: x for x in known}, {x["tax_id"]: x for x in known_taxa}
    return {"body_site": next((s["name"] for s in sites if s["name"].lower() == site), site), "rank": rank,
            "conditions": [condition[i] for i in cols],
            "taxa": [{k: taxon[t][k] for k in ("tax_id", "name", "rank")} |
                     {"cells": [cells.get((t, i)) for i in cols]} for t in tax_ids or ranked[:n_taxa]],
            "n_taxa": len(ranked), "chosen": chosen,
            "unclear": {"conditions": unclear_conditions, "taxa": unclear_taxa},
            "choices": {"sites": sites, "conditions": [x for x in known if x["n_studies"]],
                        "taxa": [x for x in known_taxa if x["rank"] == rank][:500]}}


async def get_matrix_cell(pool: asyncpg.Pool, site: str, ontology_id: str, tax_id: int) -> dict[str, Any] | None:
    """The studies behind one cell of `get_matrix`, each with the signatures that make it count."""
    async with snapshot(pool) as c:
        taxon = await c.fetchrow("select tax_id, name, rank from bsdb.taxon where tax_id = $1", tax_id)
        condition = await c.fetchrow(f"""
            select cn.ontology_id, cn.name, count(distinct e.study_id) as n_studies,
                   count(distinct e.study_id) filter (where e.study_id = {SANDBOX}) as n_sandbox_studies
            from bsdb.condition cn left join (bsdb.experiment_condition ec
                join bsdb.experiment e on (e.study_id, e.experiment_id) = (ec.study_id, ec.experiment_id) and {AT_SITE})
                using (ontology_id)
            where cn.ontology_id = $2 group by 1, 2""", site.strip().lower(), ontology_id)
        if not taxon or not condition:
            return None
        signatures = await c.fetch(f"""
            select s.study_id, s.experiment_id, s.signature_id, s.direction, e.group0, e.group1, e.host_species,
                   e.body_site, y.title, y.name as study, y.year, y.pmid, y.origin,
                   array_agg(t.name order by a.depth, t.name) as listed_as
            from bsdb.experiment e join bsdb.experiment_condition ec using (study_id, experiment_id)
            join bsdb.signature s using (study_id, experiment_id) join bsdb.study y using (study_id)
            join bsdb.signature_taxon st using (bsdb_id)
            join bsdb.taxon_ancestor a on a.tax_id = st.tax_id and a.ancestor_id = $3
            join bsdb.taxon t on t.tax_id = st.tax_id
            where {AT_SITE} and ec.ontology_id = $2 and s.direction is not null
            group by s.bsdb_id, e.study_id, e.experiment_id, y.study_id
            order by y.year desc nulls last, s.study_id, s.experiment_id, s.signature_id""",
                                   site.strip().lower(), ontology_id, tax_id)
    studies: dict[str, dict[str, Any]] = {}
    for s in rows(signatures):
        studies.setdefault(s["study_id"], {k: s[k] for k in ("study_id", "title", "study", "year", "pmid", "origin")}
                           | {"signatures": []})["signatures"].append(s)
    for s in studies.values():
        directions = {x["direction"] for x in s["signatures"]}
        s["reports"] = directions.pop() if len(directions) == 1 else "both"
    said = Counter(s["reports"] for s in studies.values())
    return {"taxon": dict(taxon), "condition": dict(condition), "studies": list(studies.values()),
            "n_studies": len(studies), **{k: said[k] for k in ("increased", "decreased", "both")},
            "n_sandbox_studies": sum(s["origin"] == "sandbox" for s in studies.values())}


SEARCH_KINDS = ("taxon", "condition", "study")
# what a search result says about sandbox data
SANDBOX_KEYS = {"taxon": ("n_sandbox_signatures",), "condition": ("n_sandbox_signatures", "n_sandbox_studies"),
                "study": ("origin",)}
BSDB_ID = re.compile(r"^bsdb:(?P<study>[^/]+)/(?P<experiment>\d+)(?:/(?P<signature>\d+))?$", re.IGNORECASE)


def entity_url(kind: str, key: str) -> str:
    return {"taxon": "/taxon/", "condition": "/condition/", "study": "/study/"}[kind] + quote(key, safe=":")


async def search(pool: asyncpg.Pool, q: str, per_kind: int = 5, kind: str | None = None) -> dict[str, Any]:
    """Search taxa, conditions and studies at once.

    Exact identifiers win (NCBI tax ID, PMID, DOI, EFO/MONDO ID, bsdb:study/experiment[/signature]);
    otherwise names and titles match by substring or, for typos, trigram word similarity.
    Returns {"query", "redirect" (URL when the query is an exact signature/experiment ID), "origin" (of the study
    it leads to, None if there is no such study), "groups": [{"kind", "total", "n_sandbox", "results": [{kind, key,
    label, sub, weight, url}]}]}. A study result has `origin`; a taxon or condition result has `n_sandbox_signatures`,
    how many of its `weight` are sandbox data, and a condition also `n_sandbox_studies`, since a study can have the
    condition and no signature. `n_sandbox` is how many of `total` are there because of sandbox data alone: the
    sandbox studies, or the taxa and conditions that only sandbox studies have.
    """
    q = q.strip()
    out: dict[str, Any] = {"query": q, "redirect": None, "origin": None, "groups": []}
    if not q:
        return out
    if m := BSDB_ID.match(q):
        e = f"/study/{quote(m['study'], safe='')}/experiment/{m['experiment']}"
        out["redirect"] = e + (f"/signature/{m['signature']}" if m["signature"] else "")
        for r in await _fetch(pool, """
                select origin from bsdb.study st where study_id = $1 and exists (
                    select 1 from bsdb.experiment e left join bsdb.signature s using (study_id, experiment_id)
                    where e.study_id = $1 and e.experiment_id = $2::text::numeric
                        and ($3::text is null or s.signature_id = $3::text::numeric))""",
                              m["study"], m["experiment"], m["signature"]):
            out["origin"] = r["origin"]
        return out
    # numbers and IDs match exactly; free text matches by substring or similarity
    lq = q.lower()
    is_id = bool(re.fullmatch(r"[0-9]+|[a-z]+[:_][0-9]+|10\..+", lq))
    # two indexed branches: exact identifiers (DOIs also by prefix), and free text (substring or trigram)
    rs = await _fetch(pool, f"""
        with hits as (
            select d.*, 0 as tier from bsdb.search_doc d
            where d.ids @> array[$1] or ($1 like '10.%' and d.kind = 'study' and exists (
                select 1 from unnest(d.ids) x where x like $1 || '%'))
            union all
            select d.*, case when lower(d.label) = $1 then 1
                             when lower(d.label) like $1 || '%' then 2
                             when lower(d.text) like '%' || $1 || '%' then 3
                             else 4 end
            from bsdb.search_doc d
            where not $2 and (lower(d.text) like '%' || $1 || '%'
                              or (length($1) >= 4 and $1 operator(public.<%) lower(d.text)))
        ),
        best as (  -- an entity can hit both branches; keep its best tier
            select distinct on (kind, key) kind, key, label, sub, weight, tier,
                   public.word_similarity($1, lower(text)) as wsim, public.similarity($1, lower(label)) as lsim
            from hits where $3::text is null or kind = $3
            order by kind, key, tier
        ),
        labeled as (
            select b.*, case when kind = 'study' then case when key = {SANDBOX} then 'sandbox' else 'bugsigdb' end end
                       as origin,
                   case kind when 'taxon' then coalesce(sandbox.signatures, 0)
                             when 'condition' then coalesce(cond.signatures, 0) end as n_sandbox_signatures,
                   case when kind = 'condition' then coalesce(cond.studies, 0) end as n_sandbox_studies,
                   case kind when 'taxon' then sandbox.signatures = weight
                             when 'condition' then cond.only_sandbox end as only_sandbox
            from best b left join {SANDBOX_TAXA} on kind = 'taxon' and sandbox.tax_id::text = key
            left join (
                select ec.ontology_id, count(distinct ec.study_id) as studies, count(sg.bsdb_id) as signatures,
                       count(distinct ec.study_id) = (select count(distinct study_id) from bsdb.experiment_condition a
                                                      where a.ontology_id = ec.ontology_id) as only_sandbox
                from bsdb.experiment_condition ec left join bsdb.signature sg using (study_id, experiment_id)
                where ec.study_id = {SANDBOX} group by 1
            ) as cond on kind = 'condition' and cond.ontology_id = key
        ),
        ranked as (
            select *, row_number() over (partition by kind order by tier,
                -- equally good text matches: most-studied first; fuzzy matches: closest spelling first
                case when tier < 4 then weight end desc nulls last, wsim desc, lsim desc, weight desc, label) as rn,
                   count(*) over (partition by kind) as total,
                   count(*) filter (where only_sandbox or origin = 'sandbox') over (partition by kind) as n_sandbox
            from labeled
        )
        select * from ranked where rn <= $4 order by kind, rn""", lq, is_id, kind, per_kind)
    groups: dict[str, dict] = {}
    for r in rs:
        g = groups.setdefault(r["kind"], {"kind": r["kind"], "total": r["total"], "n_sandbox": r["n_sandbox"],
                                       "results": []})
        g["results"].append({k: r[k] for k in ("kind", "key", "label", "sub", "weight", "tier")}
                            | {k: r[k] for k in SANDBOX_KEYS[r["kind"]]}
                            | {"url": entity_url(r["kind"], r["key"])})
    # best group first: the one holding the best-tier hit, then by our fixed order
    best = {k: min(x["tier"] for x in g["results"]) for k, g in groups.items()}
    out["groups"] = sorted(groups.values(), key=lambda g: (best[g["kind"]], SEARCH_KINDS.index(g["kind"])))
    return out
