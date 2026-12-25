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

**Labeling.** A query that shows or counts studies also says which are sandbox ones (`queries.SANDBOX`). The export
(`export.py`) follows `rebuild`: a published study's rows replace BugSigDB's rows of the same ID.
It is made once per rebuild, on the first request, and downloads share the bytes; the ID (OID) of `bsdb.study`, which
every rebuild creates anew, says whether they are still current.

**One rebuild path, one lock.** Fetching stores source data; `rebuild()` then takes a Postgres advisory
lock, reads the source rows and the published versions, builds, and swaps, in one transaction. Approval
runs in that same transaction, so a refresh can't undo a publication and a failed build publishes nothing.
Everything that changes a study being curated takes the same lock first, because a refresh replaces the source
tables and marks overtaken studies: in different orders, the two could deadlock.
bugphyzz traits are kept whole in the source data, because a new study can bring in new taxa.
The source data lives in `bsdb.source_*`, which a rebuild moves along unchanged.

**Readers see one rebuild, and can't deadlock with it.** Every page, API answer and export reads in one
repeatable-read transaction (`queries.snapshot`) that first locks `bsdb.study` (`access share`). The swap starts by
locking that same table exclusively. The lock comes before the snapshot, because an older snapshot would find the new
tables empty. A deadlock needs a reader and a swap that each hold what the other wants, and that can't happen:

- A reader waiting for that lock holds no other. A reader that has it keeps the swap waiting at its first step.
- That includes readers with a single statement: a search locks several tables, one after the other.
- Before the swap, a rebuild takes no lock that a reader waits for. This is why a refresh doesn't drop the old source
  tables when it stores new ones: it renames the schema they are in to `retired`, which locks no table, and the swap
  drops it. Dropping them first, a refresh would hold `source_study` for seconds and then want `study`, while the page
  of a corrected study holds `study` and wants `source_study`.
- Swaps take turns with each other, with `curation.py` and with the vocabulary load, by the advisory lock.
  `curation.get` and `queue` read without either lock, but only one table of `bsdb`, so they can wait for a swap or keep
  it waiting, not both.

New code that reads `bsdb` has to go through `snapshot`, or hold the advisory lock, but not take the second inside the
first. Readers wait for the swap alone, not for the build, and for any reader the swap itself has to wait for.

**Two schemas.** `bsdb` is disposable: every load drops and rebuilds it. `curation` is never dropped by a load.

| `curation` table | One row per | Holds |
|---|---|---|
| `study` | study being curated | study ID, state, curator, latest and published version, what it was based on (and the overtaken publication it is to replace), when BugSigDB overtook it |
| `version` | save | the whole record and the lineage of each of its taxa, author, time |
| `event` | submission, return, approval, comment, discarded correction | who, when, from and to state, comment, version |

A version carries its taxa's lineages, resolved when they were picked, so an approved version always
exports the same way whatever happens to the taxonomy.

**States.** draft → submitted → published, or submitted → returned → submitted. Only a draft or returned
study can be saved; a submitted one is frozen. Editing a published study starts a new draft, and the
published version stays visible until the next approval.

**Discarding a draft.** Its curator can give up a draft or returned study (`discard`), after a page that says what is lost.
It is also the way out when BugSigDB overtook the draft: a new correction then starts from what BugSigDB has.

| The study was | After discarding |
|---|---|
| never published here | deleted, with its versions and events; it is no longer in the list, and anyone can start it again |
| published here | published again: its last publication is copied to a new version, and an event says who discarded the draft. The draft's versions stay in the history |
| published here, then overtaken by BugSigDB | the same, and still overtaken: readers keep seeing BugSigDB's. What the publication was based on is restored too, so a later correction credits the right people |

The copy keeps the rule that a study in state published has its published version last. Nobody gets credit for it, and
whoever wrote only the discarded draft can approve the next one. The site is not rebuilt, since nothing on it changes.

**Who.** Any curator can edit a draft they started. Approving or returning takes the reviewer role, and
nobody approves a study they wrote any version of since its last publication. In development the actor is
one of a few fixed people, chosen in the app but held by the server in a signed cookie. Each form also says who it was
opened as. If that is not who the cookie names, because someone else was chosen in another tab, nothing is done: the
answer is a page with everything that was sent, which offers to be the first person again and go on.

**Stale actions fail.** A save names the version it started from, and a transition names the event it
responds to. A submission names both, because a save in another tab is not an event. If either is no longer the latest, nothing changes and the person is told what happened since.
The forms name a version by its number and time, because after a discard the same number can be another draft's, and
both are compared once the lock is held.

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

**Taxa without an NCBI ID.** A pasted name that matches nothing is undecided: it can be saved in a draft, but is an error
at submission. The curator chooses the taxon, leaves the name out, or keeps it as written, without an ID, which is only
a warning. Names without an ID that BugSigDB already has count as kept, with their exact text. The dump has no column for
this and needs none: no undecided name can be published. Where two taxa have the same name and rank (*Bacillus* is also a
genus of stick insects), the choices show their phylum, a plain word such as "animals", and the NCBI ID.
Published names without an ID are in `bsdb.signature_name`, apart from the taxa: the pages, API and MCP show and count them
with their signature, and taxon pages and roll-ups never see them.

**Signature numbers** are part of the ID. A new experiment's form has a block for each direction, and the first save numbers
the ones that were used from 1. After that a number is never changed, and never used again for another signature.

**Suggestions are not answers.** A picker marks an entry from the start only if what was typed is its ID, or its whole label
or synonym. Terms with the same label show a short definition from their ontology.

**Modules.** `curation.py` owns states, versions and rules, with no HTTP. `checks.py` takes a record and
returns findings (error or warning, with the path of the field). `curate_forms.py` reads a posted form onto a record.
`curate_web.py` and templates are thin.
Vocabularies (`vocab` schema) come from a separate load that uses `metacurator` and
`bugsigdb-curation-tools` as pinned dependencies; the web image does not carry them.

**Forms.** The study page shows everything; each experiment, and the paper, is edited on a page of its own, so the study
with 200 experiments is as quick to edit as one with 2. A form posts all it has, and the server reads it onto the version
it was opened from: what was not touched keeps its exact text (tested on real studies of BugSigDB). If something is unclear (a term with
several meanings, a pasted name) or refused, the answer is the same page with everything typed still in it, so the pages
work without a script. `curate.js` adds picking while typing, sends forms without leaving the page, and keeps a copy of
unsaved typing in the browser. It locks a form while it is being sent, because the answer replaces it; if there is no
answer within a minute, the form is unlocked as it was.

**Two tabs.** When another tab saved since the form was opened, `curate_forms.merge` compares both with the version the
form came from, field by field and signature by signature. What only one of them changed is kept. Where both changed the
same thing in different ways, the person chooses, and nothing is saved until they have. If the other tab's value is not the
one they were shown any more, they are asked again. A term and its ID are one thing,
and so is the list of taxa of a signature. If each tab added a signature, both stay. If one removed what the other
changed, the person is asked.

**Known limits.** Publishing rebuilds the whole `bsdb` schema, a few seconds today, and
someone who saves a draft meanwhile waits for it. Records are whole
documents, so two people cannot edit one study at the same time.
