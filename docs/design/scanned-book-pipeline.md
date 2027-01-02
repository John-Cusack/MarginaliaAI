# Scanned books: from a book on the desk to a quote you can cite

**Status:** plan, 2027-01-01. Phase A, the scan check, is built
([`docs/scan-check.md`](../scan-check.md)); the rest is not.
**Question:** how should MarginaliaAI take in a book scanned at home (first
scanner: a CZUR ET24 Pro) so that every quotation has the right words and the
right printed page number, without hand-made scripts for each book?

## Summary

Five pieces, each useful without the ones after it:

| # | Piece | What the operator gets |
|---|---|---|
| 1 | **Scan check** | Minutes after scanning: "rescan pages 66–67 (tilted); xii–xiii are missing" |
| 2 | **Printed page numbers** | Citations say p. 66 or p. xii, as the book does, for every PDF that needs it |
| 3 | **Book builder** | A folder of scans becomes one clean, searchable PDF |
| 4 | **Second reading** | Words two OCR readers disagree on are marked, and a quotation containing one says so |
| 5 | **One command** | `scan add` runs 1, 3, ingest and 4, and resumes where it stopped |

Pieces 1, 3 and 5 are new. Piece 2 extends the page table. Piece 4 extends
`documents reread`, which already compares readers and stores doubtful-word
marks but only accepts Internet Archive scans.

## 1. Goal and what counts as done

A quotation copied from the library matches the printed page and carries the
page number printed on it. In measurable terms, for each scanned book:

1. **No page is silently missing.** Every printed number from first to last is
   present, or named in the report as absent.
2. **Every page has its printed label**, read from the page or inferred from its
   neighbours, and the report says which were inferred.
3. **Every word two readers dispute is marked or settled**, never silently
   changed.
4. **The true error rate is known** for the two test books, from about ten pages
   compared with the picture by hand. Agreement between two readers is not
   accuracy: both can be wrong the same way.

Accuracy target: set after the first hand-checked measurement, not before it.

## 2. What we know (two books, December 2026 and January 2027)

Measured on *The Early Church on Killing* and *The Peaceable Kingdom*, using
one-off scripts.

| Finding | Evidence | Consequence |
|---|---|---|
| Capture faults cost the most | *Peaceable Kingdom*: 1 spread skipped, 4 cut at the seam, 1 scanned twice, in 206 pictures | Check scans before the book is put away |
| Tilt predicts cut-off text | A crude tilt estimate of 4° or more caught all 8 cut pages and flagged 9 others | Good enough to start; the 9 need a second test before the operator is asked to rescan |
| Looking for ink at the picture's edge does not work alone | It flagged 53 of 206 pages and missed 2 of the 8 cut ones (pp. 72, 157) | Supporting evidence only |
| CZUR's own PDF export replaces the page with its reading of it | Gibberish where the page curved | Never ingest the export; always start from the pictures |
| Cleaning the picture first improves the reading | Median share of non-dictionary words per page fell from 3.3% to 0.7% | Keep the cleanup step |
| Cleanup can remove real words | 3 words shaved on p. xii beside a finger cot | Compare ink before and after; report loss |
| Two readers mostly agree | CZUR's reader and Tesseract agree on 98.9% of 78,515 words, with 636 disputes | Disputes are few enough to mark every one |
| A dictionary cannot settle them all | 272 of the 636 are two real words ("modem"/"modern") | Leave these marked; do not guess |
| Library page numbers are PDF positions | 75 of 273 sampled PDFs differ from the printed number | Fix in core, not in the scan code |
| Few PDFs carry usable labels | Of 455 PDFs with page tables and a file on disk, 38 have labels that differ from 1, 2, 3…; 406 have none | Reading the file's labels is easy but covers little; labels must also be read from the page |

*The Peaceable Kingdom* was ingested as two PDFs, front matter and body, purely
to get the page numbers right. Piece 2 removes the need for that.

## 3. Fixed decisions

| Concern | Decision |
|---|---|
| Source of truth | The original scan folder. Never modified, renamed or deleted. Everything else can be rebuilt from it. |
| Where the code lives | Core, as a `scan` command group, with services that know nothing about CZUR. Only one adapter knows CZUR. |
| Heavy dependencies | An optional `scan` extra. A plain install does not get OpenCV. |
| OCR engines | External programs, found at run time and reported by name when missing, as `adapters/ocr` already does. |
| CZUR's reader | Supported when installed, never required. It is run directly in a way CZUR does not document, so an app update may break it. Tesseract is the fallback. |
| Corrections | No silent changes. Original reading, chosen reading and reason are kept. |
| AI rewriting of text | Not used. A model may choose between readings, as `reread` allows; it may not write new ones. |
| Book images | Stay on this computer. Nothing is uploaded; `reread --claude` is refused for local scans. |
| Writing to the library | Only on an explicit flag. The default is a report. |

**Why core and not a plugin.** Printed pages and doubtful-word marks are core
concerns already. The scan steps need `documents reread` and `replace_document`
internals that plugins cannot import. If a second scanner brand arrives with
real code of its own, its adapter can move out.

**Relation to the other OCR work.** The verified-OCR design that
[`docs/ocr-reread.md`](../ocr-reread.md) refers to specifies a GPU service with
three readers and a release gate per book. It is not on main. This plan does not
depend on it or duplicate it: CZUR's reader gets through a 200-page book in under
a minute on the laptop. Both store doubt the same way, as a core transcription
assessment. If that work lands, its readers can be added behind the same
`PageReader` protocol.

## 4. How it fits together

```
scan folder (read-only)
   │
   ▼
[1] scan check ──► rescan list ──► operator rescans into the same folder ─┐
   │  ok                                                                  │
   │◄─────────────────────────────────────────────────────────────────────┘
   ▼
book manifest (page order, printed labels, replaced and dropped pictures)
   │
   ▼
[3] clean pictures ─► read ─► one PDF: page picture + hidden text + page labels
   │
   ▼
ingest (existing) ──► [2] page table now carries printed labels
   │
   ▼
[4] second reading ──► marks on doubtful words ──► verify-quote reports them
```

### The book manifest

One JSON file per book, in `<data dir>/scans/<book id>/book.json`. It is the
only state shared between steps, and the operator can edit it:

```json
{
  "version": 1,
  "title": "The Peaceable Kingdom",
  "author": "Stanley Hauerwas",
  "source_dir": "/home/…/CZURScannerDoc/2027_01_01_09_40_38",
  "pages": [
    {"image": "image00207.jpg", "sha256": "…", "label": "xii", "label_from": "read"},
    {"image": "image00091.jpg", "sha256": "…", "label": "66", "replaced_by": "image00209.jpg"},
    {"image": "image00155.jpg", "sha256": "…", "dropped": "duplicate of image00157.jpg"}
  ]
}
```

`label_from` is `read`, `inferred` or `operator`. An operator's entry is never
overwritten by a later run. Derived files sit beside the manifest, keyed by the
picture's hash, so replacing one page redoes one page.

## 5. Piece 1: scan check

```bash
research-engine scan check ~/CZURScannerDoc/2027_01_01_09_40_38
```

Reads the folder, writes nothing but its own manifest, and prints a list:

```
206 pictures, printed pages i–xxvi and 1–179

Rescan these:
  xii–xiii   missing: xi is followed by xiv
  66–67      text runs off the edge at the seam (book tilted 16°)

Look at these:
  62         tilted 5°, but no text appears to be cut

Ignored:
  pictures 155–156 repeat pages 130–131
```

| Check | Method |
|---|---|
| Missing or repeated pages | Read the printed numbers, fit the sequence, report jumps. Roman and arabic runs are separate. Blank and unnumbered pages are inferred from their neighbours. |
| Cut-off text | Tilt, plus ink at the edge, plus lines that start or end mid-word. Two signals are needed for "Rescan"; one gives "Look at". |
| Duplicates | Near-identical pictures, confirmed by matching printed numbers |
| Blur and glare | Sharpness and blown-out area, compared with the same book's median |
| Fingers over text | Skin or cot area overlapping the text block |
| Nothing there | Pictures with no page in them |

Rescans are added at the end of the same folder. On the next run, a later
picture with the same printed number replaces the earlier one **only if** the
earlier one was flagged; otherwise both are shown and the operator chooses.

**Done when:** on *The Peaceable Kingdom*'s first 206 pictures it reports
xii–xiii and the four cut spreads under "Rescan", with no more than five false
"Rescan" entries, in under two minutes. On *The Early Church on Killing* it
gives no false missing page. Then it is used live on a third book.

**Built 2027-01-01.** Both conditions hold, with no false "Rescan" entry on
either book. What came out differently from the plan above:

- Counting the *lines* of text that run off one side settles cut pages almost by
  itself: three or more on one page of every cut spread, and on no good page.
  Letters at the edge count only together with a tilt.
- Glare is not checked. Neither book has an example, so a limit could not be
  tested.
- A finger is reported only when it covers a good part of the text. A fingertip
  on a few words is missed: real thumbs resting at the margin look much the same.
- A page on which nothing could be read is listed as "fine if blank", because a
  badly blurred page looks empty.
- The first book's skipped spreads, added at the end of its folder, turned out to
  be a second answer key: without them the check names all four.
- It needs Tesseract. CZUR's own reader is not used for this step.

Still to do: use it live on a third book.

## 6. Piece 2: printed page numbers

The page table is `metadata["pages"]`, `[{"char_start", "page"}]`, where `page`
is the position in the PDF. Each entry gains an optional `label`:

```json
{"char_start": 18422, "page": 92, "label": "66"}
```

`page` keeps its meaning, because `reindex` page repair compares it with the
PDF. `label` is what the book prints. Entries without one behave as they do now.
No migration is needed: the table is JSON.

**Where labels come from**, best first:

1. An operator's correction.
2. The manifest, for books built by piece 3 (written into the PDF as standard
   page labels, so other PDF readers show them too).
3. Labels already in the PDF file. Several are wrong or meaningless, so they are
   used only if they agree with the numbers on the pages.
4. Numbers read from the top and bottom lines of the PDF's own text, accepted
   only when a long run of pages agrees on the same offset.

Where the evidence is weak the label stays empty. A missing label is better than
a wrong one.

**What changes:**

| Place | Change |
|---|---|
| `services/text/pages.py` | `PageTable` reads `label`; adds label lookup for a span |
| `modules/docling_converter.py` | Records labels at ingest |
| Passage locators | Gain `page_label`, which `services/ingestion/replace.py` already compares |
| `services/verification/quote.py`, `mcp/tools/verify_quote.py`, `cli` verify | Return `page_label` and `page_label_end` beside `page` |
| `services/works/render.py` | Footnotes print the label: "p. xii", not "p. 12" |
| MCP tool descriptions | Say that `page_label` is the one to cite when present |
| `reindex` page repair | New option to add labels to documents already stored, dry run first |

The existing `PageLabelService` repairs PDF page positions on passages. The code
that reads printed numbers is named `printed_pages` to keep the two apart.

**Built 2027-01-02.** Source 4 is in use. Sources 1 to 3 are not: in the library
the labels inside PDF files added nothing that the pages themselves did not show.
`reindex pages --from-source` adds the numbers to documents already stored; it
has not been run on the library (phase C).

**Existing citations.** Some saved works hold `{page: N}` with the PDF position.
They are not rewritten. The dry run lists the ones a label would change, and the
operator decides.

**Moving citations between copies.** `replace_document` will not move a citation
to a place whose page number differs, and it compares PDF positions (the page
table, then `page` before `page_label` on passages). When a split book becomes
one PDF, printed p. 75 moves from position 75 to 101, so a correct move would be
refused. The comparison must use `page_label` when both sides have it. It must
also treat an old split file's `page` as its label when the operator says the
file was split that way.

**Done when:** a single PDF of *The Peaceable Kingdom*, front matter included,
cites p. xv and p. 75 correctly; on a hand-checked sample of 30 library PDFs no
label is wrong (missing is allowed and counted); every existing page test passes.

## 7. Piece 3: book builder

```bash
research-engine scan build <book>
```

1. **Clean**: trim hands and mat, even the light, straighten curved lines. Ported
   from the scripts used on both books.
2. **Loss check**: compare ink before and after. Any page that lost word-sized
   ink inside the text block is listed, and its uncleaned picture is used.
3. **Read**: a `PageReader` per engine: `czur` when installed, otherwise
   `tesseract`. Batches run in parallel with a cap on workers.
4. **Assemble**: one PDF with the page picture, invisible text behind it, and
   page labels from the manifest.
5. **Report**: pages with unusually many non-dictionary words.

Separating run-together words ("ofJesus") changed 387 places in one book. It
stays, but each change is recorded in the report, and it never applies to a word
the dictionary or the rest of the book knows.

**Done when:** both test books rebuild from their original folders with no
manual step, each as one PDF; printed numbers are found on at least as many
pages as in the hand-built *Peaceable Kingdom* files (174 of 179 and 18 of 26);
the three words on p. xii are either kept or reported.

## 8. Piece 4: second reading

`documents reread` already aligns readers, settles or marks disputes, and writes
back through `replace_document` so citations move with the text. Two things tie
it to the Internet Archive:

- it fetches page texts, page images and labels from an `InternetArchive` object;
- it accepts only documents whose passages are plain prose windows, which a PDF
  ingested through Docling does not have.

**Changes:**

1. Put a small `PageSource` protocol (page texts, labels, image for a page) in
   front of `InternetArchive`, and add a local one that reads the manifest.
2. For scanned books, **store marks without changing the text** by default.
   `TranscriptionService.update` already does this. It needs no re-chunking and
   no new embeddings, and it avoids the prose-window limit.
3. Applying corrections is a later, separate step for choices the operator has
   made. Until the prose-window limit is lifted, that means correcting the
   reading in the manifest, rebuilding, and replacing the document.

With two readers nothing is "confirmed": `reread` requires three
(`--min-readers`), and by its present rule would mark every page uncertain. For
two readers this plan marks only the disputed words and records the assessment
as incomplete, so the library never claims more certainty than it has.

**Hand-checked measurement.** About five pages from each book, chosen at random,
are typed or corrected against the picture and kept as test data outside the
repository, because both books are in copyright. They give the real error rate
of each reader, and the share of errors that no mark catches.

**Done when:** `verify-quote` on a sentence containing a disputed word returns
the mark with both readings; a sentence without one returns none; the true
error rate of both books is written into this document.

## 9. Piece 5: one command

```bash
research-engine scan add ~/CZURScannerDoc/<folder> --title "…" --author "…"
```

Runs check, build, ingest and second reading, and stops at the first thing that
needs a person (a page to rescan, two copies to choose between). Running it
again continues from there.

If the book is already in the library, the new copy should replace the old one
with its citations. `documents replace` takes a prepared payload today, not a
PDF, so this needs a small step that converts the PDF and hands the result to
`replace_document`.

It is built last because it only joins pieces that already work.

**Done when:** a fourth book goes from folder to library with this command and
no script written for it.

## 10. Code layout

```
packages/core/src/research_engine/
  cli/scan.py                      check · build · add
  domain/scans.py                  manifest and report models
  services/scans/
    check.py                       faults, sequence, rescan list
    sequence.py                    printed-number fitting (roman and arabic)
    clean.py                       trim, light, straighten, loss check
    build.py                       read, assemble, report
  services/text/printed_pages.py   labels from a PDF (piece 2, not scan-only)
  adapters/scans/czur.py           folder layout and the iris_unit reader
  adapters/ocr/page_source.py      PageSource protocol + local implementation
```

`sequence.py` is shared by pieces 1 and 2: both have to decide which printed
numbers to believe.

## 11. Testing

- **Made-up pages in CI.** Short generated pages with known text, tilt, missing
  numbers, duplicates and roman numerals. No copyrighted page enters the repo.
- **The two real books, locally.** Opt-in tests that run when the folders are
  present and skip otherwise. The faults found by hand are the answer key.
- **Engines absent.** With neither CZUR nor Tesseract installed, each command
  names what is missing and how to get it.
- **The originals.** A test hashes the scan folder before and after every command.

## 12. Order, and when to stop

| Phase | Contents | Stop and reconsider if |
|---|---|---|
| A | Scan check; manifest | It misses a cut spread, or warns so often it gets ignored |
| B | Printed page numbers, new documents **(built)** | More than a handful of labels are wrong in the 30-PDF sample |
| C | Labels for documents already stored | The dry run would change citations in finished works |
| D | Book builder | Results are worse than the hand-built PDFs |
| E | Hand-checked pages; second reading and marks | The true error rate is already low enough that marks add noise |
| F | `scan add` | – |

Each phase is its own pull request with its own tests and docs. A and B do not
depend on each other, apart from `sequence.py`.

## 13. Risks

| Risk | Response |
|---|---|
| A CZUR update changes or removes `iris_unit` | Checked at start; falls back to Tesseract and says so |
| Running `iris_unit` outside the app may not be something CZUR's licence allows | Read the licence before this ships to anyone else; local use only until then |
| Cleanup tuned to one book, hand and lamp | Loss check; original picture used when in doubt; third book as an unseen test |
| A wrong printed label is worse than none | Agreement across a run of pages required; otherwise left empty |
| Both readers make the same mistake | Only the hand-checked sample can show it; never described as "verified" |
| Large PDFs (174 MB for 179 pages) | Measure smaller pictures against reading quality in phase D |

## 14. Not included

- A graphical app. CZUR's app already does the scanning.
- More OCR engines, unless the hand-checked pages show two are not enough.
- Rewriting text with a language model.
- Driving the scanner from Marginalia.
- Tables, figures and multi-column pages beyond what Docling does today. Neither
  test book needs them.
- Handwriting.

## 15. Open decisions

1. **Citing unnumbered pages.** Proposed: infer the number and say so in the
   report ("[iv]" in a footnote, as style guides do).
2. **The two existing books.** Proposed: rebuild both after phase D, with
   *The Peaceable Kingdom* as one PDF. `replace_document` swaps one document for
   one, so the body file is replaced with its citations, and the front-matter
   file is then marked as superseded (it has no citations today).
3. **How much doubt to show.** Proposed: mark every disputed word at first, and
   reduce it only if the hand-checked pages show a whole class is harmless.
