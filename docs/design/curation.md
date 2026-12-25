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
Everything that changes a study being curated takes the same lock first, because a refresh replaces the source
tables and marks overtaken studies: in different orders, the two could deadlock.
bugphyzz traits are kept whole in the source data, because a new study can bring in new taxa.
The source data lives in `bsdb.source_*`, which a rebuild moves along unchanged.

**Two schemas.** `bsdb` is disposable: every load drops and rebuilds it. `curation` is never dropped by a load.

| `curation` table | One row per | Holds |
|---|---|---|
| `study` | study being curated | study ID, state, curator, latest and published version, what it was based on, when BugSigDB overtook it |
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
responds to. A submission names both, because a save in another tab is not an event. If either is no longer the latest, nothing changes and the person is told what happened since.

**When upstream has the study too.** A correction remembers a hash of the upstream content it started from.
It replaces the upstream study only while that is unchanged; once BugSigDB changes that study, or adds one with the
same study ID, PMID or DOI as a study first curated here, BugSigDB's is shown and the sandbox one is
flagged as overtaken. BugSigDB is the source of truth, and nothing merges by itself.

Overtaken sticks. The rebuild records it on the study (`overtaken_at`), so the publication stays off the site even if
BugSigDB goes back to what it had, or drops the study, until someone starts a new correction and it is approved.
That correction starts from BugSigDB's study, or from the last publication here if BugSigDB no longer has one. A draft
that was never published is not marked for good, since fixing a mistyped PMID can be all it needs.

**What counts as a change upstream.** Any column of the study's rows, including a quality control tag (a
retraction must count) and columns added later, except provenance: who curated, edited or reviewed it and
when, its review state, and the curation method (`PROVENANCE` in `load.py`). So a new review alone is not a
change. Taxa are compared by their own ID, or by their own name if they have none, not by order or lineage text. The raw
rows won't do, because the dump changes in bulk without anyone editing a study:

| Between dumps of | Studies in both | Raw rows differ | Content differs |
|---|--:|--:|--:|
| 2026-12-22 and 2026-12-24 (curation method filled in) | 2,495 | 1,594 | 22 |
| 2026-11-10 and 2026-12-01 (domains added to lineages) | 2,390 | 2,369 | 257 |

**Who curated and reviewed it.** A published study says so in the dump's own columns and formats (`10 January 2021`,
names joined by `,`). `published()` derives this from the study's versions and events for the site and the export. It is
not written into the stored versions, and what a draft has in these fields is ignored.

| | Signature added here | BugSigDB's signature, changed | BugSigDB's signature, unchanged |
|---|---|---|---|
| Curator, Curated date | who wrote the approved version, and the day | BugSigDB's | BugSigDB's |
| State | Complete | BugSigDB's | BugSigDB's |
| Revision editor | the curator, if added by a correction | the curator joins BugSigDB's names | BugSigDB's |
| Reviewer | who approved it | who approved it | BugSigDB's |

The study's Review state becomes Reviewed. Correcting a study first curated here works the same way, with its last
publication in place of BugSigDB's. A signature has changed if its own fields or taxa have: a change to the study or
experiment alone credits nobody on the signatures. The submitter, submission date and curation method are not filled in.

**Missing values.** The dump writes NA for a missing value, so NA typed into a field counts as missing: the checks
treat it that way, and it is saved as blank.

**Modules.** `curation.py` owns states, versions and rules, with no HTTP. `checks.py` takes a record and
returns findings (error or warning, with the path of the field). `curate_forms.py` reads a posted form onto a record.
`curate_web.py` and templates are thin.
Vocabularies (`vocab` schema) come from a separate load that uses `metacurator` and
`bugsigdb-curation-tools` as pinned dependencies; the web image does not carry them.

**Forms.** The study page shows everything; each experiment, and the paper, is edited on a page of its own, so the study
with 200 experiments is as quick to edit as one with 2. A form posts all it has, and the server reads it onto the latest
version: what was not touched keeps its exact text (tested on real studies of BugSigDB). If something is unclear (a term with
several meanings, a pasted name) or refused, the answer is the same page with everything typed still in it, so the pages
work without a script. `curate.js` adds picking while typing, sends forms without leaving the page, and keeps a copy of
unsaved typing in the browser. After a save in another tab, the person sees what it changed before saving over it.

**Known limits.** Publishing rebuilds the whole `bsdb` schema, a few seconds today, and
someone who saves a draft meanwhile waits for it. Records are whole
documents, so two people cannot edit one study at the same time.
