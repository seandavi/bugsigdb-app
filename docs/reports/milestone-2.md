# Milestone 2: three experiments, one page kept

25 December 2026. Each experiment had its rule for keeping or killing written on its issue before any result.

| Experiment | Decision | Why |
|---|---|---|
| [Match SILVA-style names](https://github.com/seandavi/bugsigdb-app/issues/27) | **Killed** | The curators' taxon came first for 53% of held-out names; the line was 60% |
| [Taxa by conditions, counting studies](https://github.com/seandavi/bugsigdb-app/issues/29) | **Kept**, on `main` ([#30](https://github.com/seandavi/bugsigdb-app/pull/30)) | 11 of 12 answers right, against 8 of 12 with the old pages, in fewer steps |
| [A model drafts, a person corrects](https://github.com/seandavi/bugsigdb-app/issues/28) | **Neither: Sean decides** | Direction was right, but precision against BugSigDB's records missed the line |

Nothing was deployed to the public site.

## SILVA names: there is no single right answer

Rules that got 86% on the names they were built with got 53% on the others. Curators record these names in at least six ways:
`Lachnospiraceae NK4A136 group` became a coded species in four papers, a catch-all species in one and the family in one.
SILVA's own mapping did worse (5%). A convention would help; code would not.

## Compare conditions

One page of taxa by conditions at a body site. Each cell counts the studies that report a taxon only up, only down or both,
says "too few to say" for one or two, and opens its studies. With three other conditions the result repeated: 12 of 12 right,
against 4 of 12. The testers were a model, not people, six at a time. All 127,350 cells of three body sites match a separate count.

## Drafting: accurate about the paper, not equal to the record

The drafter saw only the paper, had no tools, and ran once on each of 35 papers whose results are in main-text tables.

| | Needed | First 10 papers (the test) | 25 more |
|---|--:|--:|--:|
| Right direction, of taxa in both draft and record | 95% | 39 of 39 | 385 of 385, after settling 5 |
| Precision against the record | 0.90 | **0.67** | 0.75 |
| Recall against the record | 0.60 | 0.67 | 0.61 |
| Taxa only in the draft that the paper supports | – | 18 of 19 | 125 of 129 |

- The rule measured agreement with records that often leave out significant rows of the same table. Judged by the paper, about 99% of
  drafted taxa hold, taking those that draft and record agree on as right.
- That judge was a second model reading the same text. It rejected 47 of 47 statements with the direction flipped, but no person has checked.
- Three of the 25 got no draft: a review article, a table without two-group tests, and a paper on which the model's safety filter stopped it.
- It covers only papers with readable tables: 98 of the 156 reviewed studies that cite only tables have open full text. Figures, the most common source, were not tried.
- The forms do not take drafts yet.

## Also found

- **55 papers in BugSigDB record *Rothia* as a plant** (NCBI 508215, a legume) and not the bacterium (32207). Worth telling the curators; agents here don't post elsewhere.
- Some bacteria have two NCBI IDs in use, which splits their counts: *Dialister* (362 and 22 papers), *Megasphaera* (295 and 24).

Fixed besides: #22 (three races between tabs) and #25 (suggestions hidden by the save bar), in [#31](https://github.com/seandavi/bugsigdb-app/pull/31).

## Cost

About 0.5 million output tokens of the 1.5 million set aside, not counting GPT's share (reviews and settling), which was
not metered. A draft took about 4,500 tokens and half a minute.

## For Sean

1. **Drafting:** should the measure be "the paper supports it", checked by a person? If yes, the next step is to put drafts in the forms, marked, with
   the table row beside each taxon, and have a curator check five. If no, it ends here.
2. **Curators:** one or two for half an hour is still the most useful thing, now also for question 1.
3. **Public site:** deploy Compare conditions? It needs no curation pages.
