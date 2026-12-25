import json
import os

import asyncpg
import pytest

from bugsigdb_app.records import HEADER, from_rows, lineages, to_rows


def row(**kw):
    return dict.fromkeys(HEADER, "NA") | {"Study": "1", "Experiment": "Experiment 1"} | {
        k.replace("_", " "): v for k, v in kw.items()}


ROWS = [
    row(**{"BSDB ID": "bsdb:1/1/1", "Signature page name": "Signature 1", "Condition": "IBD",
           "NCBI Taxonomy IDs": "2|1239;;2|1239", "MetaPhlAn taxon names": "d__Bacteria|p__Bacillota,odd,d__Bacteria|p__Bacillota"}),
    row(**{"BSDB ID": "bsdb:1/1/2", "Signature page name": "Signature 2", "Condition": "IBD"}),
    row(**{"BSDB ID": "bsdb:1/3/NA", "Experiment": "Experiment 3"}),
]


def test_nested_shape():
    record = from_rows(ROWS)["1"]
    first, third = record["experiments"]
    assert (first["n"], first["fields"]["condition"], third["n"], third["signatures"]) == (1, "IBD", 3, [])
    assert first["signatures"][0]["taxa"] == [{"tax_id": 1239}, {"tax_id": None, "name": "odd"}, {"tax_id": 1239}]
    assert first["signatures"][1]["taxa"] == []


def test_round_trip_small():
    assert to_rows(from_rows(ROWS)["1"], lineages(ROWS)) == ROWS


@pytest.mark.skipif("DATABASE_URL" not in os.environ, reason="needs a loaded database: run `just test`")
async def test_all_of_bugsigdb_round_trips():
    conn = await asyncpg.connect(os.environ["DATABASE_URL"])
    try:
        rows = [json.loads(r["row"]) for r in await conn.fetch("select row from bsdb.source_row")]
    finally:
        await conn.close()
    assert len(rows) > 17000
    lineage = lineages(rows)
    # through JSON, as a stored version would go
    records = json.loads(json.dumps(from_rows(rows)))
    back = {r["BSDB ID"]: r for record in records.values() for r in to_rows(record, lineage)}
    different = [r["BSDB ID"] for r in rows if back.pop(r["BSDB ID"], None) != r]
    assert different == [] and back == {}
