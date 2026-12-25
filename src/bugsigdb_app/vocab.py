"""Queries on the `vocab` schema (built by vocab_load): terms and taxa to pick in forms. asyncpg only.

Every function takes an asyncpg pool or connection first. n_used counts the BugSigDB experiments that
listed the term or taxon itself (not its descendants) when `just vocab` last ran.
"""

import re
from typing import Any

# Strain and specimen codes are most of NCBI's names: the typo scan skips them unless the query has a digit too
TAXON_TYPOS = "norm !~ '[0-9]'"  # vocab_load builds a partial index on exactly this
# rank -> MetaPhlAn prefix, as the dump writes it: it labels subfamily and subspecies s__ (BugSigDB#375)
PREFIX = {"domain": "d", "kingdom": "k", "phylum": "p", "class": "c", "order": "o", "family": "f",
          "genus": "g", "species": "s", "strain": "t", "subfamily": "s", "subspecies": "s"}
# prefix of a pasted name -> ranks it may mean (older lists write k__Bacteria, now a domain)
HINTS = {"d": {"domain"}, "k": {"kingdom", "domain"}, "p": {"phylum"}, "c": {"class"}, "o": {"order"},
         "f": {"family"}, "g": {"genus"}, "s": {"species", "subspecies"}, "t": {"strain"}}

_RANK_PREFIX = re.compile(r"^\s*([dkpcofgst])__?", re.IGNORECASE)


def norm(name: str) -> str:
    """The form names are compared in, both when loaded and when searched."""
    n = _RANK_PREFIX.sub("", name)
    n = re.sub(r"""[\[\]'"%\\]""", "", n)
    return " ".join(n.replace("_", " ").lower().split())


def _search_sql(names: str, key: str, entity: str, where: str, id_match: str, columns: str, used: str,
                fuzzy: str | None = None) -> str:
    """Best entities for the normalized query $1: $2 = limit, $3 = $1 + the last code point, $4 = an exact ID.

    Tiers: 0 ID, 1 whole name, 2 prefix, 3 substring, 4 typo. The fast pass looks for typos only among
    names BugSigDB uses (a few thousand); `fuzzy` (a filter on the names) looks through all of them.
    """
    if fuzzy:
        branches = f"""(select {key} as key, name, norm, 4 as tier from {names}
            where norm operator(public.%) $1 and {where} and {fuzzy}
            order by public.similarity(norm, $1) desc limit 200)"""
    else:
        branches = f"""
            (select {key} as key, name, norm, 0 as tier from {names} where {id_match} and {where} and is_label)
            union all (select {key}, name, norm, 1 from {names} where norm = $1 and {where} limit 200)
            union all (select {key}, name, norm, 2 from {names}
                       where norm > $1 and norm < $3 and {where} limit 200)
            union all (select {key}, name, norm, case when strpos(norm, $1) > 0 then 3 else 4 end from {names}
                       where {used} > 0 and {where}
                             and (norm like '%' || $1 || '%' or (length($1) >= 4 and $1 operator(public.<%) norm)))
            union all (select {key}, name, norm, 3 from {names}
                       where length($1) >= 3 and norm like '%' || $1 || '%' and {where} limit 200)"""
    return f"""
        with hits as ({branches}),
        best as (
            select distinct on (key) key, name, tier, public.similarity(norm, $1) as sim
            from hits order by key, tier, public.similarity(norm, $1) desc
        )
        select {columns}, b.name as hit, b.tier, b.sim, e.{used} as used, bool_or(b.tier <= 2) over () as near
        from best b join {entity} e on e.{key} = b.key
        order by (b.tier <= 1) desc, (b.tier = 4), case when b.tier = 4 then b.sim end desc,
                 e.{used} desc, b.tier, length(b.name), b.name
        limit $2"""


def _rank(hit: dict[str, Any]) -> tuple:
    """The ORDER BY of _search_sql, to merge its two passes."""
    typo = hit["tier"] == 4
    return (hit["tier"] > 1, typo, -hit["sim"] if typo else 0, -hit["used"], hit["tier"], len(hit["hit"]), hit["hit"])


async def _typo_search(db, sql: str, q: str, limit: int) -> list:
    if hasattr(db, "acquire"):
        async with db.acquire() as connection:
            return await _typo_search(connection, sql, q, limit)
    async with db.transaction():
        # the looser the threshold, the more names to check: a long query, or one with a code, can be stricter
        threshold = 0.65 if re.search("[0-9]", q) else 0.3 if len(q) < 9 else 0.45
        await db.execute(f"set local pg_trgm.similarity_threshold = {threshold}")
        return await db.fetch(sql, q, limit)


async def _search(db, q: str, ident: Any, limit: int, typos: str = "true", **parts: str) -> list[dict[str, Any]]:
    q = norm(q)
    if not q:
        return []
    hits = [dict(r) for r in await db.fetch(_search_sql(**parts), q, limit, q + "\U0010ffff", ident)]
    # ponytail: skip the slower all-names typo scan when something starts with what was typed
    if len(q) >= 4 and not q.isdecimal() and not any(h["near"] for h in hits):
        seen = {h["id"] for h in hits}
        more = await _typo_search(db, _search_sql(**parts, fuzzy=typos), q, limit)
        hits = sorted(hits + [dict(r) for r in more if r["id"] not in seen], key=_rank)
    return hits[:limit]


def _matched(hit: str, label: str) -> str | None:
    """The synonym that matched, None if the label did."""
    return hit if norm(hit) != norm(label) else None


async def _search_taxa(db, q: str, limit: int, where: str, used: str) -> list[dict[str, Any]]:
    number = q.strip().upper().removeprefix("NCBITAXON:")
    tax_id, old = None, None
    if number.isdecimal() and int(number) < 2**31:
        current = await db.fetchval("select tax_id from vocab.merged where old_tax_id = $1", int(number))
        tax_id, old, q = current or int(number), number if current else None, number
    hits = await _search(db, q, tax_id, limit, names="vocab.taxon_name", key="tax_id", entity="vocab.taxon",
                         where=where, id_match="tax_id = $4::int", used=used,
                         typos="true" if re.search("[0-9]", norm(q)) else TAXON_TYPOS,
                         columns=f"e.tax_id as id, e.name, e.rank, e.{used} as n_used")
    out = []
    for h in hits:
        matched = None if h["tier"] == 0 else _matched(h["hit"], h["name"])
        if old and h["id"] == tax_id:
            matched = old
        out.append({"tax_id": h["id"], "name": h["name"], "rank": h["rank"], "matched": matched,
                    "n_used": h["n_used"]})
    return out


async def search_taxa(db, q: str, limit: int = 20) -> list[dict[str, Any]]:
    """NCBI taxa by scientific name, synonym or tax ID (also a merged one): tax_id, name, rank, matched, n_used."""
    return await _search_taxa(db, q, limit, "true", "n_used")


async def search_terms(db, kind: str, q: str, limit: int = 20) -> list[dict[str, Any]]:
    """Terms of `kind` (condition, body_site, host_species) by label, synonym or ID:
    id, label, matched, n_used, obsolete, replaced_by. Host species are NCBI eukaryotes."""
    if kind not in ("condition", "body_site", "host_species"):
        raise ValueError(f"unknown kind: {kind}")
    ident = q.strip().upper().replace("_", ":").replace("ORDO:", "ORPHANET:")
    hits = [{"id": h["id"], "label": h["label"], "matched": None if h["tier"] == 0 else _matched(h["hit"], h["label"]),
             "n_used": h["n_used"], "obsolete": h["obsolete"], "replaced_by": h["replaced_by"]}
            for h in await _search(db, q, ident, limit, names="vocab.term_name", key="id",
                                   entity=f"(select * from vocab.term where kind = '{kind}')",
                                   where=f"kind = '{kind}'", id_match="upper(id) = $4", used="n_used",
                                   columns="e.id, e.label, e.n_used, e.obsolete, e.replaced_by")]
    if kind == "host_species":
        hits += [{"id": f"NCBITAXON:{t['tax_id']}", "label": t["name"], "matched": t["matched"],
                  "n_used": t["n_used"], "obsolete": False, "replaced_by": None}
                 for t in await _search_taxa(db, q, limit, "host", "n_host")]
    return hits[:limit]


def _parse(line: str) -> tuple[str | None, list[str], list[str]]:
    """A pasted line -> (rank prefix of its last level, names to try for it, names of the levels above).

    Takes a name or ID, or a lineage joined by '|', ';' or '.' (before a prefix). Empty levels ('s__') are dropped.
    """
    levels = [p.strip() for p in re.split(r"[|;]|\.(?=[dkpcofgst]__)", line)]
    levels = [p for p in levels if norm(p)]
    if not levels:
        return None, [], []
    m = _RANK_PREFIX.match(levels[-1])
    hint = m[1].lower() if m else None
    above = [norm(p) for p in levels[:-1]]
    tries = [norm(levels[-1])]
    if hint == "s" and above and " " not in tries[0]:  # QIIME writes g__Bacteroides;s__fragilis
        tries.insert(0, f"{above[-1]} {tries[0]}")
    return hint, tries, above


async def match_taxa(db, names: list[str]) -> list[dict[str, Any]]:
    """One {input, status, candidates} per line of a pasted list, in order.

    status: exact (scientific name or current ID), synonym (other name or merged ID), ambiguous (several
    taxa), none. Candidates of `none` are suggestions for a person to choose from, never a match.
    """
    parsed = [_parse(line) for line in names]
    numbers = {int(t[0]) for _, t, _ in parsed if t and t[0].isdecimal() and int(t[0]) < 2**31}
    merged = dict(await db.fetch("select old_tax_id, tax_id from vocab.merged where old_tax_id = any($1::int[])",
                                 list(numbers)))
    by_id = {r["tax_id"]: r for r in await db.fetch(
        "select tax_id, name, rank, n_used from vocab.taxon where tax_id = any($1::int[])",
        list(numbers | set(merged.values())))}
    by_name: dict[str, list] = {}
    for r in await db.fetch("""
            select n.norm, n.name as hit, n.is_label, n.loose, t.tax_id, t.name, t.rank, t.n_used
            from vocab.taxon_name n join vocab.taxon t using (tax_id) where n.norm = any($1::text[])""",
                            list({n for _, t, _ in parsed for n in t})):
        by_name.setdefault(r["norm"], []).append(r)

    def candidate(r, matched: str | None) -> dict[str, Any]:
        return {k: r[k] for k in ("tax_id", "name", "rank", "n_used")} | {"matched": matched}

    out = []
    for line, (hint, tries, above) in zip(names, parsed, strict=True):
        status, found = "none", []
        if tries and tries[0].isdecimal():
            old = int(tries[0])
            if (r := by_id.get(merged.get(old, old))) is not None:
                status = "synonym" if old in merged else "exact"
                found = [candidate(r, str(old) if old in merged else None)]
        elif tries:
            hits = next((by_name[n] for n in tries if n in by_name), [])
            strong = [h for h in hits if not h["loose"]]  # "includes" and "in-part" names only suggest
            if hint:
                strong = [h for h in strong if h["rank"] in HINTS[hint]] or strong
            if above and len({h["tax_id"] for h in strong}) > 1:
                strong = await _in_lineage(db, strong, above)
            strong = [h for h in strong if h["is_label"]] or strong  # a scientific name beats another's synonym
            unique = {h["tax_id"]: h for h in strong}
            if unique:
                best = sorted(unique.values(), key=lambda h: (-h["n_used"], h["tax_id"]))
                status = "ambiguous" if len(best) > 1 else "exact" if best[0]["is_label"] else "synonym"
                found = [candidate(h, None if h["is_label"] else h["hit"]) for h in best]
            else:
                found = [candidate(h, h["hit"]) for h in {h["tax_id"]: h for h in hits}.values()]
                seen = {c["tax_id"] for c in found}
                found += [c for c in await search_taxa(db, tries[-1], 5) if c["tax_id"] not in seen]
        out.append({"input": line, "status": status, "candidates": found})
    return out


_ANCESTORS = """
    with recursive up(start, tax_id, parent_id, depth) as (
        select r.id, t.tax_id, t.parent_id, 0 from unnest($1::int[]) r(id)
        left join vocab.merged m on m.old_tax_id = r.id
        join vocab.taxon t on t.tax_id = coalesce(m.tax_id, r.id)
        union all
        select up.start, t.tax_id, t.parent_id, up.depth + 1 from up
        join vocab.taxon t on t.tax_id = up.parent_id where up.tax_id <> up.parent_id
    )
"""


async def _in_lineage(db, hits: list, above: list[str]) -> list:
    """The hits whose ancestors carry the most of the pasted lineage's names (all of them if none do)."""
    scores = dict(await db.fetch(_ANCESTORS + """
        select up.start, count(distinct n.norm) from up join vocab.taxon_name n using (tax_id)
        where up.depth > 0 and n.norm = any($2::text[]) group by up.start""",
                                 [h["tax_id"] for h in hits], above))
    top = max(scores.values(), default=0)
    return [h for h in hits if scores.get(h["tax_id"], 0) == top]


async def lineage(db, tax_ids) -> dict[int, tuple[str, str]]:
    """{tax_id: (id_path, name_path)} as full_dump writes them. A merged ID gets its successor's path;
    an ID NCBI doesn't have is left out."""
    paths: dict[int, list[tuple[str, str]]] = {}
    for r in await db.fetch(_ANCESTORS + """
            select up.start, up.depth, t.tax_id, t.name, t.rank from up join vocab.taxon t using (tax_id)
            order by up.start, up.depth desc""", list(tax_ids)):
        if r["depth"] == 0 or r["rank"] in PREFIX:
            paths.setdefault(r["start"], []).append((str(r["tax_id"]), f"{PREFIX.get(r['rank'], 's')}__{r['name']}"))
    return {start: ("|".join(i for i, _ in p), "|".join(n for _, n in p)) for start, p in paths.items()}


async def allowed(db, field: str) -> list[str]:
    """Allowed values of a form field, most used first."""
    values = [r["value"] for r in await db.fetch(
        "select value from vocab.allowed where field = $1 order by n desc, value", field)]
    if not values:
        raise ValueError(f"no allowed values for field: {field}")
    return values
