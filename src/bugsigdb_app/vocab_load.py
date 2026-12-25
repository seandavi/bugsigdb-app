"""Build the `vocab` schema that forms pick from: ontology terms, NCBI taxa and allowed values.

A separate load from `load`, run after it (it counts what BugSigDB uses and names the IDs no ontology has):
EFO, MONDO and UBERON through metacurator, the NCBI taxdump and the value enums through
bugsigdb-curation-tools. Downloads and builds are cached under $BUGSIGDB_CACHE_DIR (~/.cache/bugsigdb),
about 4 GB; delete the cache to refresh the ontologies (table `ontology` says which were loaded). Built in
staging and swapped in, like `bsdb`.

    just vocab
"""

import asyncio
import datetime
import gzip
import hashlib
import os
import re
import shutil
import sqlite3
import tempfile
from collections import Counter, defaultdict
from contextlib import closing
from pathlib import Path

import asyncpg
import duckdb
import httpx
import yaml
from bugsigdb_curation.taxonomy.build import NCBI_TAXDUMP_ARCHIVE_URL_TEMPLATE, build_taxonomy_db
from bugsigdb_curation.taxonomy.paths import default_cache_root, resolve_db_path
from bugsigdb_curation.validate import default_schema_path
from metacurator.grounding import LocalDuckDBBackend

from bugsigdb_app.load import LOCK, parse_conditions
from bugsigdb_app.vocab import PREFIX, TAXON_TYPOS, norm

# metacurator's own default (the bbop-sqlite bucket) now answers 403
SEMSQL_URL = "https://semanticsql.berkeleybop.io"
ONTOLOGIES = ["efo", "mondo", "uberon"]
NCBI_RELEASE = "2026-10-01"
NCBI_SHA256 = "d744af371c0b9fc7269d80b49546b6ac4c9ddc52a2fd97bcbfd02783edb5c9eb"  # of its taxdmp zip
# the kinds of ID BugSigDB uses for conditions; the rest of what EFO imports (genes, proteins, ...) is left out
# (an ID of another kind that BugSigDB does use is kept too)
CONDITION_PREFIXES = {"EFO", "MONDO", "HP", "OBA", "CHEBI", "GO", "NCBITAXON", "CL", "ORPHANET", "OBI", "PATO",
                      "XCO", "PO", "GSSO", "BTO", "ENVO", "IDOMAL", "MP", "NCIT", "EXO"}
# field -> enum in the curation schema; location, matched_on and confounders have none
ENUMS = {"design": "StudyDesignEnum", "sequencing_type": "SequencingTypeEnum",
         "platform": "SequencingPlatformEnum", "transformation": "DataTransformationEnum",
         "test": "StatisticalTestEnum", "quality_control": "QualityControlTagEnum",
         **dict.fromkeys(("pielou", "shannon", "chao1", "simpson", "inverse_simpson", "richness"),
                         "AlphaDiversityChangeEnum")}
EXPERIMENT_VALUES = ["sequencing_type", "platform", "transformation", "test", "matched_on", "confounders",
                     "location", "pielou", "shannon", "chao1", "simpson", "inverse_simpson", "richness"]
# NCBI files many outdated names only with who named them: "Clostridium difficile (Hall and O'Toole 1935) ..."
CITED = re.compile(r"""^((?:Candidatus )?\[?[A-Z][a-z]+\]?(?: [a-z][a-z-]+)*(?: subsp\. [a-z-]+)?)"""
                   r"""\s+(?:corrig\. )?\(?["']?[A-Z][a-z'].*\b(?:1[789]|20)\d\d\)?$""")

SCHEMA = """
create table term (
    kind text not null, id text not null, label text not null, obsolete boolean not null, replaced_by text,
    definition text, n_used integer not null, primary key (kind, id)
);
create table term_name (
    kind text not null, id text not null, name text not null, norm text collate "C" not null,
    is_label boolean not null, n_used integer not null
);
create table taxon (
    tax_id integer primary key, parent_id integer not null, name text not null, rank text not null,
    host boolean not null, n_used integer not null, n_host integer not null
);
create table taxon_name (
    tax_id integer not null, name text not null, norm text collate "C" not null,
    is_label boolean not null,  -- the scientific name
    loose boolean not null,     -- NCBI's "includes" and "in-part": searchable, never accepted as a match
    host boolean not null, n_used integer not null, n_host integer not null
);
create table merged (old_tax_id integer primary key, tax_id integer not null);
create table ontology (  -- their URLs carry no version: what this load read
    name text primary key, version text, sha256 text not null  -- of the unpacked .db file
);
create table allowed (field text not null, value text not null, n integer not null, primary key (field, value));
"""

POST = f"""
create extension if not exists pg_trgm with schema public;
create index on term (upper(id));
create index on term_name (kind, norm);
create index on term_name (upper(id));
create index on term_name using gin (norm public.gin_trgm_ops) where kind = 'condition';
create index on term_name using gin (norm public.gin_trgm_ops) where kind = 'body_site';
create index on taxon_name (tax_id);
create index on taxon_name (norm);
create index on taxon_name (norm) where n_used > 0;
create index on taxon_name (norm) where n_host > 0;
create index on taxon_name using gin (norm public.gin_trgm_ops);
create index on taxon_name using gin (norm public.gin_trgm_ops) where {TAXON_TYPOS};
create index on taxon_name using gin (norm public.gin_trgm_ops) where n_used > 0;
create index on taxon_name using gin (norm public.gin_trgm_ops) where n_host > 0;
analyze term; analyze term_name; analyze taxon; analyze taxon_name; analyze merged;
"""


def split_values(value: str | None) -> list[str]:
    """A multivalued dump cell: joined by ',' with no space; ', ' is part of a value."""
    return [v.strip() for v in re.split(r",(?!\s)", value or "") if v.strip()]


def curie(raw: str) -> str:
    """An ontology ID or IRI as BugSigDB writes IDs."""
    if raw.startswith(("http", "<")):
        raw = re.split(r"[/#]", raw.strip("<>"))[-1].replace("_", ":", 1)
    prefix, sep, local = raw.partition(":")
    prefix = {"ORDO": "ORPHANET", "Orphanet": "ORPHANET", "NCBITaxon": "NCBITAXON"}.get(prefix, prefix)
    return prefix + sep + local


def download(url: str, path: Path) -> None:
    with httpx.stream("GET", url, follow_redirects=True, timeout=300) as response, path.open("wb") as f:
        response.raise_for_status()
        for chunk in response.iter_bytes():
            f.write(chunk)


def sha256(path: Path) -> str:
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def query_sqlite(path: Path, sql: str) -> list[tuple]:
    with closing(sqlite3.connect(f"file:{path}?mode=ro", uri=True)) as db:
        return db.execute(sql).fetchall()


def ontology_version(path: Path) -> str | None:
    found = query_sqlite(path, "select object from statements where predicate = 'owl:versionIRI'")
    return found[0][0] if found else None


def ontology_file(cache: Path, name: str) -> Path:
    """The ontology's semantic-sql file in the cache, downloaded if missing. It gets there only once whole
    (gzip checks that) and readable."""
    path = cache / f"{name}.db"
    if not path.exists():
        cache.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=cache) as tmp:
            packed, unpacked = Path(tmp, "packed"), Path(tmp, "unpacked")
            download(f"{SEMSQL_URL}/{name}.db.gz", packed)
            with gzip.open(packed) as source, unpacked.open("wb") as target:
                shutil.copyfileobj(source, target)
            ontology_version(unpacked)
            unpacked.replace(path)
    return path


def ontology_terms(files: dict[str, Path]) -> tuple[dict[str, tuple], dict[str, set[str]]]:
    """{id: (label, obsolete, replaced_by, definition)} and {id: synonyms} from the ontologies' files."""
    with tempfile.TemporaryDirectory(dir=next(iter(files.values())).parent) as tmp:  # metacurator would take a half-built store for a whole one
        for path in files.values():
            Path(tmp, path.name).symlink_to(path.resolve())
        backend = LocalDuckDBBackend(tmp)
        backend.ensure(list(files))
        rows = backend.con.execute("select ontology, curie, label, obsolete, replaced_by, definition from terms").fetchall()
        synonym_rows = backend.con.execute("select curie, synonym from synonyms").fetchall()
        backend.con.close()
    # metacurator keeps replacements that are IRIs or CURIEs as objects; EFO also writes them as literals
    literal = {curie(s): curie(v) for path in files.values() for s, v in query_sqlite(
        path, "select subject, value from statements where predicate = 'IAO:0100001' and value is not null")}
    terms, synonyms = {}, defaultdict(set)
    # an ID's own ontology speaks for it over another's copy
    for _, raw, label, obsolete, replaced, definition in sorted(
            rows, key=lambda r: (r[0] != r[1].split(":")[0].lower(), r[0])):
        term_id = curie(raw)
        replaced = (curie(replaced) if replaced else literal.get(term_id)) if obsolete else None
        # some end with who wrote them: "... through the anus[MW,modified]."
        definition = re.sub(r"\s*\[[^\[\]]*\]\.?$", "", " ".join((definition or "").split())) or None
        terms.setdefault(term_id, (label, obsolete, replaced, definition))
    for raw, synonym in synonym_rows:
        synonyms[curie(raw)].add(synonym)
    return terms, synonyms


def taxonomy_path() -> Path:
    """The built taxonomy DuckDB ($BUGSIGDB_TAXONOMY_DB or the cached release), built first if missing."""
    path = resolve_db_path(None, NCBI_RELEASE)
    if not path.exists():
        url = NCBI_TAXDUMP_ARCHIVE_URL_TEMPLATE.format(release=NCBI_RELEASE)
        with tempfile.TemporaryDirectory() as tmp:
            archive = Path(tmp, "taxdmp.zip")
            download(url, archive)
            if (found := sha256(archive)) != NCBI_SHA256:
                raise ValueError(f"{url}: expected SHA-256 {NCBI_SHA256}, got {found}")
            build_taxonomy_db(archive, path, release=NCBI_RELEASE, source=url,  # appears at `path` only once built
                              build_timestamp=datetime.datetime.now(datetime.UTC).isoformat())
    return path


async def usage(conn: asyncpg.Connection) -> dict:
    """What BugSigDB uses, from the loaded `bsdb` schema: names and experiment counts."""
    conditions = await conn.fetch("""
        select cn.ontology_id as id, cn.name, count(ec.experiment_id) as n
        from bsdb.condition cn left join bsdb.experiment_condition ec using (ontology_id) group by 1, 2""")
    sites, site_names = Counter(), defaultdict(Counter)
    for r in await conn.fetch("select body_site, uberon_id from bsdb.experiment"):
        for term_id, name in set(parse_conditions(r["body_site"], r["uberon_id"])):
            sites[term_id] += 1
            site_names[term_id][name] += 1
    taxa = await conn.fetch("""
        select st.tax_id, array_agg(distinct s.study_id || '/' || s.experiment_id) as experiments
        from bsdb.signature_taxon st join bsdb.signature s using (bsdb_id) group by 1""")
    values = defaultdict(Counter)
    for field, sql in [("design", "select design from bsdb.study"),
                       ("quality_control", """select max(row->>'Quality control tag') from bsdb.source_row
                                              group by split_part(bsdb_id, '/', 1)"""),
                       *((f, f"select {f} from bsdb.experiment") for f in EXPERIMENT_VALUES)]:
        for (cell,) in await conn.fetch(sql):
            values[field].update(split_values(None if cell == "NA" else cell))
    hosts = await conn.fetch(
        "select host_species as name, count(*) as n from bsdb.experiment where host_species is not null group by 1")
    return {
        "condition": {r["id"]: (r["name"], r["n"]) for r in conditions},
        # "" when names and IDs don't line up
        "body_site": {i: (max(names, key=lambda x: (x != "", names[x])), sites[i]) for i, names in site_names.items()},
        "taxa": {r["tax_id"]: set(r["experiments"]) for r in taxa},
        "values": values,
        "hosts": {r["name"]: r["n"] for r in hosts},
    }


def term_rows(used: dict, terms: dict, synonyms: dict) -> tuple[list, list]:
    """Rows of `term` and `term_name`. A term BugSigDB uses is labeled as BugSigDB labels it."""
    wanted = {
        "condition": {i for i in terms if i.split(":")[0] in CONDITION_PREFIXES},
        "body_site": {i for i in terms if i.startswith("UBERON:")},
    }
    out, names = [], []
    for kind, ids in wanted.items():
        missing = sorted(set(used[kind]) - set(terms))
        if missing:
            print(f"{len(missing)} {kind} IDs used in BugSigDB are in none of {', '.join(ONTOLOGIES)}: "
                  + ", ".join(f"{i} ({used[kind][i][0]})" for i in missing))
        for term_id in ids | set(used[kind]):
            ontology_label, obsolete, replaced, definition = terms.get(term_id, (None, False, None, None))
            name, n = used[kind].get(term_id, (None, 0))
            label = name or ontology_label or term_id
            out.append((kind, term_id, label, obsolete, replaced, definition, n))
            others = synonyms.get(term_id, set()) | ({ontology_label} if ontology_label else set())
            names += [(kind, term_id, label, norm(label), True, n)]
            names += [(kind, term_id, s, norm(s), False, n) for s in others if norm(s) not in ("", norm(label))]
    return out, names


def with_bare_names(names: list[tuple]):
    """(tax_id, name, class) rows, each cited synonym followed by the name without its citation."""
    for tax_id, name, name_class in names:
        yield tax_id, name, name_class
        if name_class != "scientific name" and (cited := CITED.match(name)):
            yield tax_id, cited[1], name_class


def taxon_rows(path, used: dict) -> dict:
    """Rows of `taxon`, `merged` and a generator of `taxon_name` rows, plus host species that aren't NCBI names."""
    db = duckdb.connect(str(path), read_only=True)
    nodes = db.execute("select tax_id, parent_tax_id, rank from nodes").fetchall()
    merged = dict(db.execute("select old_tax_id, new_tax_id from merged").fetchall())
    # authority and type-material names are citations and strain codes, not names people paste
    names = db.execute("""select tax_id, name_txt, name_class from names
                          where name_class not in ('authority', 'type material')""").fetchall()
    db.close()

    scientific = {t: n for t, n, c in names if c == "scientific name"}

    # The dump joins names with '|' and lists with ',' and ';', so a taxon whose path has one in a name can't be
    # written there: it is left out, and what is below it (if that can be) hangs from the nearest taxon kept.
    children = defaultdict(list)
    for tax_id, parent, rank in nodes:
        if tax_id != parent:
            children[parent].append((tax_id, rank))
    kept, hosts, todo = {}, set(), [(1, "no rank", 1, False, True)]
    while todo:
        tax_id, rank, parent, host, writable = todo.pop()
        clean = not re.search("[,;|]", scientific[tax_id])
        host = host or tax_id == 2759  # Eukaryota
        if writable and clean:
            kept[tax_id] = (parent, rank)
            if host:
                hosts.add(tax_id)
        below = tax_id if tax_id in kept else parent
        # only ranked ancestors are written
        todo += [(t, r, below, host, writable and (clean or rank not in PREFIX)) for t, r in children[tax_id]]
    print(f"{len(nodes) - len(kept)} NCBI taxa left out: a comma, semicolon or bar in their lineage")

    experiments = defaultdict(set)
    for tax_id, ids in used["taxa"].items():
        experiments[merged.get(tax_id, tax_id)] |= ids
    gone = sorted(set(experiments) - set(kept))
    if gone:
        print(f"{len(gone)} taxa used in BugSigDB are not in this NCBI taxdump, or left out: {gone}")

    by_norm = defaultdict(list)
    wanted = {norm(h) for h in used["hosts"]}
    for tax_id, name, name_class in names:
        if (key := norm(name)) in wanted and tax_id in hosts:
            by_norm[key].append((name_class != "scientific name", tax_id))
    n_host, unnamed = Counter(), {}
    for host, n in used["hosts"].items():
        if found := by_norm.get(norm(host)):
            n_host[min(found)[1]] += n
        else:
            unnamed[host] = n  # "Not specified"

    n_used = {t: len(ids) for t, ids in experiments.items()}
    return {
        "taxon": [(t, p, scientific[t], rank, t in hosts, n_used.get(t, 0), n_host.get(t, 0))
                  for t, (p, rank) in kept.items()],
        "taxon_name": ((t, name, norm(name), c == "scientific name", c in ("includes", "in-part"), t in hosts,
                        n_used.get(t, 0), n_host.get(t, 0)) for t, name, c in with_bare_names(names) if t in kept),
        "merged": list(merged.items()),
        "unnamed_hosts": unnamed,
    }


def allowed_rows(used: dict) -> list[tuple[str, str, int]]:
    enums = yaml.safe_load(default_schema_path().read_text())["enums"]
    counts = used["values"]
    out = []
    for field in {*ENUMS, *counts}:
        values = set(counts[field]) | set(enums[ENUMS[field]]["permissible_values"] if field in ENUMS else ())
        if field in ("matched_on", "confounders"):  # the wiki offers one list for both
            values = set(counts["matched_on"]) | set(counts["confounders"])
        out += [(field, value, counts[field][value]) for value in values]
    return out


async def main() -> None:
    conn = await asyncpg.connect(os.environ["DATABASE_URL"])
    try:
        async with conn.transaction():
            await conn.execute(LOCK)  # so that no rebuild replaces the tables halfway
            used = await usage(conn)
        files = {name: ontology_file(default_cache_root() / "ontology", name) for name in ONTOLOGIES}
        terms, term_names = term_rows(used, *ontology_terms(files))
        taxa = taxon_rows(taxonomy_path(), used)
        for host, n in taxa.pop("unnamed_hosts").items():
            terms.append(("host_species", host, host, False, None, None, n))
            term_names.append(("host_species", host, host, norm(host), True, n))
        tables = {"term": terms, "term_name": term_names, "allowed": allowed_rows(used), **taxa,
                  "ontology": [(name, ontology_version(path), sha256(path)) for name, path in files.items()]}
        async with conn.transaction():
            await conn.execute("drop schema if exists vocab_staging cascade; create schema vocab_staging; "
                               "set local search_path = vocab_staging")
            await conn.execute(SCHEMA)
            counts = {}
            for table, records in tables.items():
                status = await conn.copy_records_to_table(table, records=records, schema_name="vocab_staging")
                counts[table] = int(status.split()[-1])
            await conn.execute(POST)
            await conn.execute("drop schema if exists vocab cascade; alter schema vocab_staging rename to vocab")
    finally:
        await conn.close()
    print(", ".join(f"{n} {table}" for table, n in counts.items()))


if __name__ == "__main__":
    asyncio.run(main())
