"""BugSigDB plus the studies published here, in the format of BugSigDB's full_dump.csv."""

import asyncio
import csv
import gzip
import io
import json
from datetime import UTC, datetime
from typing import Literal, NamedTuple

import asyncpg
from fastapi import APIRouter, Request
from fastapi.responses import Response

from bugsigdb_app import curation
from bugsigdb_app.load import parse_bsdb_id
from bugsigdb_app.queries import snapshot
from bugsigdb_app.records import HEADER, Row, to_rows

router = APIRouter()


class Export(NamedTuple):
    site: int  # the rebuild it was made from
    name: str
    csv: bytes
    gzipped: bytes


# By `sandbox_only`. Downloads share these bytes, and one at a time makes them, so that many or slow clients cost no more
# than one. ponytail: ~50 MB in each worker process
_exports: dict[bool, Export] = {}
_building = asyncio.Lock()


async def get_export(pool: asyncpg.Pool, sandbox_only: bool = False) -> Export:
    async with _building:
        async with snapshot(pool) as c:
            site = await c.fetchval("select to_regclass('bsdb.study')::oid")  # every rebuild makes this table anew
            if (made := _exports.get(sandbox_only)) and made.site == site:
                return made
            published = await curation.published(c)
            source = [] if sandbox_only else await c.fetch("select bsdb_id, row from bsdb.source_row order by ord")
        _exports[sandbox_only] = Export(site, *await asyncio.to_thread(build, published, source, sandbox_only))
        return _exports[sandbox_only]


def build(published: list[tuple[str, dict, dict]], source: list[asyncpg.Record],
          sandbox_only: bool) -> tuple[str, bytes, bytes]:
    """File name, CSV, and the CSV gzipped. The rows are what `load.rebuild` builds the site from: a study published
    here takes the place of BugSigDB's rows of the same ID."""
    sandbox = sorted(study_id for study_id, _, _ in published)
    rows = [json.loads(r["row"]) for r in source if parse_bsdb_id(r["bsdb_id"])[0] not in sandbox]
    rows += [row for _, record, lineage in published for row in to_rows(record, lineage)]
    content = "sandbox studies only" if sandbox_only else "BugSigDB and sandbox studies" if sandbox else "BugSigDB"
    note = f"; NOT part of BugSigDB, curated on this site: studies {', '.join(sandbox)}" if sandbox else ""
    name = "sandbox_dump.csv" if sandbox_only else "full_dump_with_sandbox.csv" if sandbox else "full_dump.csv"
    comment = (f"BugSigDB Explorer export {datetime.now(UTC):%Y-%m-%d_%H:%M}_UTC, {content}{note}, "
               "License: Creative Commons Attribution 4.0 International, URL: https://bugsigdb.org")
    text = to_csv(" ".join(comment.split()), rows).encode()
    return name, text, gzip.compress(text, 6)


def to_csv(comment: str, rows: list[Row]) -> str:
    """The dump's layout: a `#` provenance line, the header, one line per row."""
    out = io.StringIO()
    # HEADER first; then any column BugSigDB has added since, which only its own rows have
    columns = list(dict.fromkeys([*HEADER, *(k for r in rows for k in r)]))
    writer = csv.DictWriter(out, columns, restval="NA", lineterminator="\n")
    out.write(f"# {comment}\n")
    writer.writeheader()
    writer.writerows(rows)
    return out.getvalue()


@router.get("/export/full_dump.csv", tags=["export"], response_class=Response)
async def export_full_dump(request: Request, origin: Literal["sandbox"] | None = None):
    """BugSigDB plus published sandbox studies in the columns of BugSigDB's full_dump.csv; `?origin=sandbox` for
    the sandbox studies alone. The dump has no column for origin: the first line, a `#` comment, names the sandbox
    study IDs, which are not BugSigDB data."""
    export = await get_export(request.app.state.pool, sandbox_only=origin == "sandbox")
    headers = {"Content-Disposition": f'attachment; filename="{export.name}"', "Vary": "Accept-Encoding"}
    # already encoded, so that GZipMiddleware doesn't compress it for each download
    gzipped = "gzip" in request.headers.get("accept-encoding", "")
    return Response(export.gzipped if gzipped else export.csv, media_type="text/csv; charset=utf-8",
                    headers=headers | ({"Content-Encoding": "gzip"} if gzipped else {}))
