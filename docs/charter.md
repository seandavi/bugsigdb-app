# Curation milestone: charter

**Question.** Could BugSigDB's curation run without the wiki? We answer it by building a working
sandbox, not by arguing. Nothing here writes to bugsigdb.org, which stays the source of truth.

**Milestone 1.** One paper goes from PMID to draft, checks, review by a second person, and
publication; it then shows on its taxon, condition and study pages, in search, the API and MCP
(labeled as sandbox data), and exports in the format of `full_dump.csv`. Correcting an existing study
takes the same path, and is the first thing cut if the budget runs out.

**Not in it.** AI drafting, new visualizations, the paper beside the form, real sign-in.

## Done when

1. That path passes as an automated browser test.
2. All of BugSigDB survives record → export unchanged (`tests/test_records.py`).
3. Five already-reviewed studies, re-entered through the forms, match the originals; every
   difference is listed and explained.
4. A reviewer who sees only the browser completes the tasks below, or the failures are reported.
5. A one-page report covers cost, bugs found after merge, and what to do next.

## Tasks for the browser-only reviewer

Written before the forms. The reviewer gets the task and a paper, not instructions for the app.

1. Curate this paper from its PMID: one comparison, taxa increased and decreased.
2. Paste a list of 30 taxa from a table, including two misspelled and one outdated name. Get them all right.
3. Add a second experiment that differs from the first only in body site.
4. Leave, come back, and finish the draft.
5. As a reviewer: find what needs review, spot the wrong direction in one signature, send it back saying why.
6. As the curator: find out what was wrong, fix it, resubmit.
7. As the reviewer: see only what changed, and approve.
8. As a reader: find the new study from one of its taxa, and tell that it is sandbox data.

## Rules

- Never invent facts about a paper, a curator or a data value. Show evidence from real data, or open
  an issue labeled `needs-sean`.
- Agents never post outside this repository, and never quote private repositories here.
- Every experiment writes down what would kill it before it starts. Failures get a short write-up; their code is not merged.
- Decisions that outlive a PR are recorded in `docs/design/`.
- Code review comes from a different model than the author.
