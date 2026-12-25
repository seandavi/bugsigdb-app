"""BugSigDB plus the studies published here, in the format of BugSigDB's full_dump.csv."""

import csv
import io
import json
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Literal

import asyncpg
from fastapi import APIRouter, Request
from fastapi.responses import StreamingResponse

from bugsigdb_app import curation
from bugsigdb_app.load import parse_bsdb_id
from bugsigdb_app.records import HEADER, Row, to_rows

router = APIRouter()


async def export_rows(pool: asyncpg.Pool, sandbox_only: bool = False) -> tuple[list[str], list[Row]]:
    """The IDs of the sandbox studies, and the rows, both from one snapshot. The rows are what `load.rebuild`
    builds the site from: a study published here takes the place of BugSigDB's rows of the same ID."""
    async with pool.acquire() as c, c.transaction(isolation="repeatable_read"):
        # Before the snapshot: a refresh makes these tables anew, and an older snapshot would see them empty
        await c.execute("lock table bsdb.source_row, bsdb.source_study in access share mode")
        published = await curation.published(c)
        source = [] if sandbox_only else await c.fetch("select bsdb_id, row from bsdb.source_row order by ord")
    sandbox = {study_id for study_id, _, _ in published}
    rows = [json.loads(r["row"]) for r in source if parse_bsdb_id(r["bsdb_id"])[0] not in sandbox]
    rows += [row for _, record, lineage in published for row in to_rows(record, lineage)]
    return sorted(sandbox), rows


def to_csv(comment: str, rows: list[Row]) -> Iterator[str]:
    """The dump's layout: a `#` provenance line, the header, one line per row."""
    out = io.StringIO()
    # HEADER first; then any column BugSigDB has added since, which only its own rows have
    columns = list(dict.fromkeys([*HEADER, *(k for r in rows for k in r)]))
    writer = csv.DictWriter(out, columns, restval="NA", lineterminator="\n")
    out.write(f"# {comment}\n")
    writer.writeheader()
    for i in range(0, len(rows), 500):
        writer.writerows(rows[i:i + 500])
        yield out.getvalue()
        out.seek(0)
        out.truncate()
    yield out.getvalue()  # the header, if there are no rows


@router.get("/export/full_dump.csv", tags=["export"], response_class=StreamingResponse)
async def export_full_dump(request: Request, origin: Literal["sandbox"] | None = None):
    """BugSigDB plus published sandbox studies in the columns of BugSigDB's full_dump.csv; `?origin=sandbox` for
    the sandbox studies alone. The dump has no column for origin: the first line, a `#` comment, names the sandbox
    study IDs, which are not BugSigDB data."""
    # ponytail: holds every row in memory (~18,000). A cursor would keep the snapshot's locks while a slow client
    # downloads, and a refresh or approval would wait for it, with every reader queued behind.
    sandbox, rows = await export_rows(request.app.state.pool, sandbox_only=origin == "sandbox")
    content = "sandbox studies only" if origin else "BugSigDB and sandbox studies" if sandbox else "BugSigDB"
    note = f"; NOT part of BugSigDB, curated on this site: studies {', '.join(sandbox)}" if sandbox else ""
    name = "sandbox_dump.csv" if origin else "full_dump_with_sandbox.csv" if sandbox else "full_dump.csv"
    comment = (f"BugSigDB Explorer export {datetime.now(UTC):%Y-%m-%d_%H:%M}_UTC, {content}{note}, "
               "License: Creative Commons Attribution 4.0 International, URL: https://bugsigdb.org")
    return StreamingResponse(to_csv(" ".join(comment.split()), rows), media_type="text/csv; charset=utf-8",
                             headers={"Content-Disposition": f'attachment; filename="{name}"'})
