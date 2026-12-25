# Milestone 1: curation without the wiki, end to end

25 December 2026. Question and finish line: [charter](../charter.md). How it works: [design](../design/curation.md).

**Answer so far.** The mechanics work: a paper goes from PMID to draft, review, publication, taxon pages, API and a
`full_dump.csv`-format export, without the wiki. Whether curators would want it is untested; no person has used it yet.

## Against the finish line

| Finish line | Result |
|---|---|
| The path passes as a browser test | Yes, in CI: charter tasks 1 and 3 to 7. Task 2 (30 pasted taxa) was run by hand, task 8 has page tests |
| BugSigDB survives import and export | Yes: all 17,835 rows identical, checked by a script that shares no code with the app. Four near-blank rows that repeat an ID are dropped on purpose |
| Five reviewed studies re-entered match | Yes: 22 experiments, 37 signatures; 1,221 of 1,221 method and result values and 141 of 141 taxa. Picked at random. Six signature numbers differed (fixed since); citations come from Europe PMC and differ in form |
| A browser-only reviewer does the tasks | Seven of eight, six of them with trouble. Not done: finding the export, which nothing linked to. What it and the re-entry found is in #23: 13 of 14 items fixed, the last one is Europe PMC's. The reviewer has not repeated the tasks, and its phone check did not work |
| One-page report | This page |

The re-entry was typed from the correct values, so it shows that the forms lose nothing, not that a person would read
a paper correctly.

## What it cost

About 1.06 million output tokens of the 1.5 million set aside (Claude 0.97, GPT 0.09), in about four and a half hours, over 10 pull requests.

## Where the errors were caught

- **Review by a second model** blocked every substantial change at least once. Worst finds: a data refresh could undo a
  publication; a pasted name could silently become the wrong organism; an open review page could approve as someone else.
- **Trying it on real data** overturned two of the lead's designs: what counts as BugSigDB changing a study (1,594 studies
  "changed" in two days by the first definition, 22 by the second), and how strictly pasted lineages must match.
- **The browser-only reviewer** found what no code review did: public study pages described the direction of every
  result backwards, since November.

## What went wrong

- `main` was broken for a few minutes: two changes that each passed were never tested together (#17).
- One pull request (#20) was merged with a failed check. The cause was a dropped download, but nobody had looked.
- The claim that all rows survive was wrong for two rows, because the test read its data through the same faulty loader.
- A browser test asserted a bug (typing *Nitrospira* picked another taxon) until the last review.

## Known limits

- No sign-in. Curation is off unless `CURATION=1`, and must stay off in public.
- Publishing rebuilds everything, about 5 seconds; saving waits meanwhile.
- Six of 8,748 taxon names in BugSigDB now belong to a different organism in NCBI, and match that one.
- Names in the style of the SILVA database (`Prevotella_9`, `Escherichia.Shigella`) do not match: 16 of 29 in one paper.
- 69% of BugSigDB's studies get at least one warning from the checks. That may be too many to be useful.
- Open: #22 (rare races between tabs) and the suggestion list hidden by the save bar.

## Proposed next

1. **One or two real curators**, half an hour each, on the charter's tasks. It is the cheapest way to be proven wrong.
2. **Experiments**, each with its kill criterion first: matching SILVA-style names; drafting from a paper with a model,
   judged against this manual path; a taxon-by-condition view that counts studies, not signatures.
3. Not worth doing: finding a paper's sequencing deposit automatically. An earlier test got no clean match in 93 studies.
