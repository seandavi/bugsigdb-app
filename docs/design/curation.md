# Curation: how it fits together

```
full_dump.csv ─▶ source rows ─┐
                              ├─▶ build ─▶ bsdb schema ─▶ pages, search, API, MCP
curation.version (published) ─┘ to_rows          (rebuilt whole, swapped in)
        ▲                     └─▶ full_dump.csv-format export
        │ save / submit / return / approve
     forms ◀─ checks, vocabularies
```

**A record is one study as a nested document** (`records.py`): study → experiments → signatures → taxa.
It is what people edit, what is versioned, and what is reviewed. `from_rows` and `to_rows` convert
between records and rows of the dump, losslessly, and CI proves it on all of BugSigDB.

**Publishing is loading.** A published record is turned into dump rows, replaces the upstream rows of
that study if there are any, and goes through the same `build_bsdb` as the public dump. No page needs
to know that curation exists, apart from the sandbox label (`study.origin`).

**Two schemas.** `bsdb` is disposable: every load drops and rebuilds it. `curation` is never dropped by a load.

| `curation` table | One row per | Holds |
|---|---|---|
| `study` | study being curated | study ID, state, curator, reviewer, latest and published version numbers |
| `version` | save | the whole record as JSON, author, time |
| `event` | submission, return, approval, comment | who, when, from and to state, comment, version |

**States.** draft → submitted → published, or submitted → returned → submitted. Editing a published
study starts a new draft; the published version stays visible until the next approval. The person who
wrote any version since the last publication cannot approve it. The database enforces version order:
saving against an older version than the latest fails and says who saved, rather than overwriting.

**Modules.** `curation.py` owns states, versions and rules, with no HTTP. `checks.py` takes a record and
returns findings (error or warning, with the path of the field). `curate_web.py` and templates are thin.
Vocabularies (`vocab` schema) come from a separate load that uses `metacurator` and
`bugsigdb-curation-tools` as pinned dependencies; the web image does not carry them.

**Known limits.** Publishing rebuilds the whole `bsdb` schema, a few seconds today. Records are whole
documents, so two people cannot edit one study at the same time.
