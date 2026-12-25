"""Queries on the `vocab` schema (built by vocab_load): terms and taxa to pick in forms. asyncpg only.

Every function takes an asyncpg pool or connection first. n_used counts the BugSigDB experiments that
listed the term or taxon itself (not its descendants) when `just vocab` last ran.
"""

import asyncio
import re
from collections import defaultdict
from difflib import SequenceMatcher
from typing import Any

# How long `match_taxa` may look for names like the ones nobody knows. In memory each takes about 0.05 s; from a busy
# disk it can be 10 s, and a pasted list has dozens.
NEAR_SECONDS = 4

# Strain and specimen codes are most of NCBI's names: the typo scan skips them unless the query has a digit too
TAXON_TYPOS = "norm !~ '[0-9]'"  # vocab_load builds a partial index on exactly this
# rank -> MetaPhlAn prefix, as the dump writes it: it labels subfamily and subspecies s__ (BugSigDB#375)
PREFIX = {"domain": "d", "kingdom": "k", "phylum": "p", "class": "c", "order": "o", "family": "f",
          "genus": "g", "species": "s", "strain": "t", "subfamily": "s", "subspecies": "s"}
ANIMALS_AND_PLANTS = {33208, 33090}
PLAIN_GROUPS = {2: "bacteria", 2157: "archaea", 10239: "viruses", 33208: "animals", 33090: "plants", 4751: "fungi"}

_RANK_PREFIX = re.compile(r"^\s*([dkpcofgst])__?", re.IGNORECASE)


def norm(name: str) -> str:
    """The form names are compared in, both when loaded and when searched."""
    n = _RANK_PREFIX.sub("", name)
    n = re.sub(r"""[\[\]'"%\\]""", "", n)
    return " ".join(n.replace("_", " ").lower().split())


def parse_tax_id(text: str) -> int | None:
    """The ID in '853', 'NCBITaxon:853' or 'NCBITaxon_853'; None for any other text."""
    m = re.fullmatch(r"\s*(?:NCBITaxon[:_])?([0-9]{1,10})\s*", text, re.IGNORECASE)
    return int(m[1]) if m and int(m[1]) < 2**31 else None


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
    tax_id, old = parse_tax_id(q), None
    if tax_id is not None:
        q = str(tax_id)
        if current := await db.fetchval("select tax_id from vocab.merged where old_tax_id = $1", tax_id):
            tax_id, old = current, q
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
    """NCBI taxa by scientific name, synonym or tax ID (also a merged one): tax_id, name, rank, matched, n_used, group."""
    return await _with_groups(db, await _search_taxa(db, q, limit, "true", "n_used"))


async def _with_groups(db, taxa: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Adds `group`, to tell namesakes apart: "Arthropoda, animals" (the phylum and a plain word), or None."""
    phyla, plain = {}, {}
    for r in await db.fetch(_ANCESTORS + """
            select up.start, t.tax_id, t.name, t.rank = 'phylum' as phylum from up join vocab.taxon t using (tax_id)
            where t.rank = 'phylum' or t.tax_id = any($2::int[])""", list({t["tax_id"] for t in taxa}), list(PLAIN_GROUPS)):
        if r["phylum"]:
            phyla[r["start"]] = r["name"]
        else:
            plain[r["start"]] = PLAIN_GROUPS[r["tax_id"]]
    return [t | {"group": ", ".join(g[t["tax_id"]] for g in (phyla, plain) if t["tax_id"] in g) or None} for t in taxa]


async def search_terms(db, kind: str, q: str, limit: int = 20) -> list[dict[str, Any]]:
    """Terms of `kind` (condition, body_site, host_species) by label, synonym or ID:
    id, label, matched, n_used, obsolete, replaced_by, definition. Host species are NCBI eukaryotes."""
    if kind not in ("condition", "body_site", "host_species"):
        raise ValueError(f"unknown kind: {kind}")
    ident = q.strip().upper().replace("_", ":").replace("ORDO:", "ORPHANET:")
    hits = [{"id": h["id"], "label": h["label"], "matched": None if h["tier"] == 0 else _matched(h["hit"], h["label"]),
             "n_used": h["n_used"], "obsolete": h["obsolete"], "replaced_by": h["replaced_by"],
             "definition": h["definition"]}
            for h in await _search(db, q, ident, limit, names="vocab.term_name", key="id",
                                   entity=f"(select * from vocab.term where kind = '{kind}')",
                                   where=f"kind = '{kind}'", id_match="upper(id) = $4", used="n_used",
                                   columns="e.id, e.label, e.n_used, e.obsolete, e.replaced_by, e.definition")]
    if kind == "host_species":
        hits += [{"id": f"NCBITAXON:{t['tax_id']}", "label": t["name"], "matched": t["matched"],
                  "n_used": t["n_used"], "obsolete": False, "replaced_by": None, "definition": None}
                 for t in await _search_taxa(db, q, limit, "host", "n_host")]
    return hits[:limit]


def _parse(line: str) -> tuple[str | None, list[int | str], list[tuple[str | None, int | str]]]:
    """A pasted line -> (rank prefix of its last level, what to look up for it, (prefix, what to look up) of the levels
    above). What to look up is an ID or a normalized name.

    Takes a name or ID, or a lineage joined by '|', ';' or '.' (before a prefix). Empty levels ('s__') are dropped.
    """
    parts = [p for p in re.split(r"[|;]|\.(?=[dkpcofgst]__)", line) if norm(p)]
    if not parts:
        return None, [], []
    *above, (hint, last) = [(m[1].lower() if (m := _RANK_PREFIX.match(p)) else None,
                             norm(p) if (tax_id := parse_tax_id(p)) is None else tax_id) for p in parts]
    if hint == "s" and above and " " not in last:  # QIIME writes g__Bacteroides;s__fragilis
        return hint, [f"{above[-1][1]} {last}", last], above
    return hint, [last], above


def _rank_fits(hint: str | None, rank: str) -> bool:
    """Whether the dump writes this rank with this prefix. Older lists also write k__Bacteria, now a domain."""
    return hint in (None, PREFIX.get(rank)) or (hint, rank) == ("k", "domain")


async def match_taxa(db, names: list[str]) -> list[dict[str, Any]]:
    """One {input, status, candidates, cut} per line of a pasted list, in order. Candidates are as in `search_taxa`.

    status: exact (scientific name or current ID), synonym (other name or merged ID), ambiguous (several
    taxa), none. For exact and synonym, candidates[0] is the match; any others are alternatives the form must
    show: other taxa known by the same name (`matched`), except animals and plants. For ambiguous and none,
    a person has to choose. `cut`: there was no time left to look for similar names (NEAR_SECONDS for the whole list).

    A name of another rank than its prefix says, or whose nearest pasted ancestor that NCBI knows is not above
    it, is never a match, only a suggestion. Ancestors further up are not held against it: papers carry old
    taxonomies, and requiring all of them lost 1 in 5 right matches on NCBI's 2023 lineages.
    """
    parsed = [_parse(line) for line in names]
    levels = {level for _, tries, above in parsed for level in tries + [name for _, name in above]}
    known: dict[int | str, dict[int, Any]] = defaultdict(dict)  # level -> tax_id -> its best name for that level
    for r in await db.fetch("""
            select n.norm as level, n.name as hit, n.is_label, n.loose, t.tax_id, t.name, t.rank, t.n_used
            from vocab.taxon_name n join vocab.taxon t using (tax_id) where n.norm = any($1::text[])
            order by n.is_label, not n.loose""", [x for x in levels if isinstance(x, str)]) + await db.fetch("""
            select r.id as level, r.id::text as hit, m.tax_id is null as is_label, false as loose,
                   t.tax_id, t.name, t.rank, t.n_used
            from unnest($1::int[]) r(id) left join vocab.merged m on m.old_tax_id = r.id
            join vocab.taxon t on t.tax_id = coalesce(m.tax_id, r.id)""", [x for x in levels if isinstance(x, int)]):
        known[r["level"]][r["tax_id"]] = r
    ancestors = {r["start"]: set(r["ids"]) for r in await db.fetch(
        _ANCESTORS + "select start, array_agg(tax_id) as ids from up group by start",
        list({tax_id for _, tries, _ in parsed for t in tries for tax_id in known.get(t, ())}))}

    def agrees(tax_id: int, above: list[tuple[str | None, int | str]]) -> bool:
        for hint, name in reversed(above):
            if named := {t for t, r in known.get(name, {}).items() if _rank_fits(hint, r["rank"])} - {tax_id}:
                return bool(named & ancestors[tax_id])
        return True  # nothing above it that NCBI knows

    out = []
    deadline = asyncio.get_running_loop().time() + NEAR_SECONDS
    for line, (hint, tries, above) in zip(names, parsed, strict=True):
        hits = sorted(next((known[t].values() for t in tries if t in known), ()),
                      key=lambda h: (h["loose"], not _rank_fits(hint, h["rank"]), not h["is_label"],
                                     -h["n_used"], h["tax_id"]))
        # "includes" and "in-part" names only suggest
        fit = [h for h in hits if not h["loose"] and _rank_fits(hint, h["rank"]) and agrees(h["tax_id"], above)]
        best = [h for h in fit if h["is_label"]] or fit  # a scientific name beats another taxon's synonym
        others = [h for h in fit if h not in best and not ancestors[h["tax_id"]] & ANIMALS_AND_PLANTS]
        status = "none" if not best else "ambiguous" if len(best) > 1 else "exact" if best[0]["is_label"] else "synonym"
        found = [{k: h[k] for k in ("tax_id", "name", "rank", "n_used")}
                 | {"matched": None if h["is_label"] else h["hit"]} for h in (best + others or hits)]
        near, cut = [], False
        if not best and tries and isinstance(tries[-1], str):
            try:
                async with asyncio.timeout_at(deadline):
                    near = await _search_taxa(db, tries[-1], 60, "true", "n_used")
            except TimeoutError:
                cut = True
            seen = {c["tax_id"] for c in found}
            # a pasted name is whole, so the closest one comes first, not the ones that start with it as in a search:
            # for "Bacilus" that is Bacillus, not the phages NCBI files under "Bacilus phage ..."
            near = [c for c in near if c["tax_id"] not in seen]
            found += sorted(near, reverse=True, key=lambda c: SequenceMatcher(
                None, tries[-1], norm(c["matched"] or c["name"])).ratio())[:5]
        out.append({"input": line, "status": status, "candidates": found, "cut": cut})
    groups = iter(await _with_groups(db, [c for m in out for c in m["candidates"]]))
    return [m | {"candidates": [next(groups) for _ in m["candidates"]]} for m in out]


_ANCESTORS = """
    with recursive up(start, tax_id, parent_id, depth) as (
        select r.id, t.tax_id, t.parent_id, 0 from unnest($1::int[]) r(id)
        left join vocab.merged m on m.old_tax_id = r.id
        join vocab.taxon t on t.tax_id = coalesce(m.tax_id, r.id)
        union all
        select up.start, t.tax_id, t.parent_id, up.depth + 1 from up
        -- "offset 0" keeps the planner on the index: for thousands of taxa it would hash all of NCBI at every level
        cross join lateral (select * from vocab.taxon where tax_id = up.parent_id offset 0) t
        where up.tax_id <> up.parent_id
    )
"""


async def lineage(db, tax_ids) -> dict[int, tuple[str, str]]:
    """{tax_id: (id_path, name_path)} as full_dump writes them. A merged ID gets its successor's path;
    an ID NCBI doesn't have is left out."""
    paths: dict[int, list[tuple[str, str]]] = {}
    for r in await db.fetch(_ANCESTORS + """
            select up.start, up.depth, t.tax_id, t.name, t.rank from up join vocab.taxon t using (tax_id)
            order by up.start, up.depth desc""", list(set(tax_ids))):
        if r["depth"] == 0 or r["rank"] in PREFIX:
            paths.setdefault(r["start"], []).append((str(r["tax_id"]), f"{PREFIX.get(r['rank'], 's')}__{r['name']}"))
    return {start: ("|".join(i for i, _ in p), "|".join(n for _, n in p)) for start, p in paths.items()}


async def allowed(db, field: str) -> dict[str, int]:
    """Allowed values of a record field (its name in `records`), most used first, and how often BugSigDB uses each."""
    values = {r["value"]: r["n"] for r in await db.fetch(
        "select value, n from vocab.allowed where field = $1 order by n desc, value", field)}
    if not values:
        raise ValueError(f"no allowed values for field: {field}")
    return values
