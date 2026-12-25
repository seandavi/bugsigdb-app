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
between records and rows of the dump. CI proves on all of BugSigDB that rows come back unchanged, and
rows that could not are refused. One lossy step comes before: when the dump repeats an ID, the loader
keeps the fuller row and reports how many it dropped (4 of 17,839 in the pinned snapshot).

**Publishing is loading.** A published record is turned into dump rows, joins the upstream rows, and
goes through the same `build_bsdb` as the public dump. No page needs to know that curation exists,
apart from the sandbox label (`study.origin`).

**One rebuild path, one lock.** Fetching stores source data; `rebuild()` then takes a Postgres advisory
lock, reads the source rows and the published versions, builds, and swaps, in one transaction. Approval
runs in that same transaction, so a refresh can't undo a publication and a failed build publishes nothing.
bugphyzz traits are kept whole in the source data, because a new study can bring in new taxa.
The source data lives in `bsdb.source_*`, which a rebuild moves along unchanged.

**Two schemas.** `bsdb` is disposable: every load drops and rebuilds it. `curation` is never dropped by a load.

| `curation` table | One row per | Holds |
|---|---|---|
| `study` | study being curated | study ID, state, curator, latest and published version, what it was based on |
| `version` | save | the whole record and the lineage of each of its taxa, author, time |
| `event` | submission, return, approval, comment | who, when, from and to state, comment, version |

A version carries its taxa's lineages, resolved when they were picked, so an approved version always
exports the same way whatever happens to the taxonomy.

**States.** draft → submitted → published, or submitted → returned → submitted. Only a draft or returned
study can be saved; a submitted one is frozen. Editing a published study starts a new draft, and the
published version stays visible until the next approval.

**Who.** Any curator can edit a draft they started. Approving or returning takes the reviewer role, and
nobody approves a study they wrote any version of since its last publication. In development the actor is
one of a few fixed people, chosen in the app but held by the server in a signed cookie.

**Stale actions fail.** A save names the version it started from, and a transition names the event it
responds to. If either is no longer the latest, nothing changes and the person is told what happened since.

**When upstream has the study too.** A correction remembers a hash of the upstream content it started from.
It replaces the upstream study only while that is unchanged; once BugSigDB changes that study, or adds one with the
same study ID, PMID or DOI as a study first curated here, BugSigDB's is shown and the sandbox one is
flagged as overtaken. BugSigDB is the source of truth, and nothing merges by itself.

**What counts as a change upstream.** Any column of the study's rows, including a quality control tag (a
retraction must count) and columns added later, except provenance: who curated, edited or reviewed it and
when, its review state, and the curation method (`PROVENANCE` in `load.py`). So a new review alone is not a
change. Taxa are compared by their own ID, or by name if they have none, not by order or lineage text. The raw
rows won't do, because the dump changes in bulk without anyone editing a study:

| Between dumps of | Studies in both | Raw rows differ | Content differs |
|---|--:|--:|--:|
| 2026-12-22 and 2026-12-24 (curation method filled in) | 2,495 | 1,594 | 22 |
| 2026-11-10 and 2026-12-01 (domains added to lineages) | 2,390 | 2,369 | 257 |

**Modules.** `curation.py` owns states, versions and rules, with no HTTP. `checks.py` takes a record and
returns findings (error or warning, with the path of the field). `curate_web.py` and templates are thin.
Vocabularies (`vocab` schema) come from a separate load that uses `metacurator` and
`bugsigdb-curation-tools` as pinned dependencies; the web image does not carry them.

**Known limits.** Publishing rebuilds the whole `bsdb` schema, a few seconds today. Records are whole
documents, so two people cannot edit one study at the same time.
