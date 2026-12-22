# Re-reading scanned pages with several OCR readers

`research-engine documents reread` takes a document whose text is an Internet
Archive scan's OCR, re-reads chosen pages with independent readers, and writes
their consensus back through `replace_document`, so citations move with the
text. Where the readers disagree, the stored text carries a transcription mark
(`uncertain` or `tie_break`) with every reading and who gave it.

Design: `docs/design/kindle-verified-ocr-architecture.md` §7.2–7.4 and §11
(on the Kindle work-package branches, such as `John-Cusack/wp3-tables`, until
they reach main): independent readers, one comparison form, text confirmed only
where all readers agree, tie-breaks that only choose among candidates, and
marks that keep every candidate and a reason.

## Readers

| Reader | What it is | How to get it |
|---|---|---|
| `library` | The text the library already holds (the Archive's OCR) | always there |
| `ia-other:<id>` | Another Archive scan of the same edition, its own OCR | `--other-scan ID` (repeatable) |
| `tesseract-<lang>` | Tesseract 5 on the page image | `apt install tesseract-ocr`; for French, `fra.traineddata` from [tessdata_best](https://github.com/tesseract-ocr/tessdata_best) in a folder passed as `--tessdata-dir` |
| `kraken` | Kraken with a historical-print model | its own environment: `uv venv ~/.local/share/kraken && uv pip install -p ~/.local/share/kraken kraken`, then `~/.local/share/kraken/bin/kraken get 10.5281/zenodo.10592716` (CATMuS-Print); pass `--kraken`, `--kraken-model`, and `--kraken-device cuda:0` on a GPU |

None of them is a Python dependency of the engine. A reader that is missing is
named, with how to install it, and the run goes on without it. Fewer than
three readers on a page (`--min-readers`) marks the whole page `uncertain`:
agreement between two is not confirmation.

## How a page is decided

1. The page is found in the library text by aligning the Archive's page-cut
   OCR with it on five-word runs that occur once in each; running heads,
   repeated on every page, never anchor anything.
2. Every reading is put in one comparison form (NFC, ligatures expanded, one
   apostrophe, quote and dash, line-end hyphens joined, whitespace collapsed)
   and aligned word by word with the library's. Case and accents count.
3. Where all readers agree, the library's text is kept as it is.
4. Each dispute goes through the rules in order, and every rule may only
   choose among the readers' candidates:
   - **adjudications** (`--adjudications FILE`): picks made by someone who
     looked at the page; may settle any dispute, overrule a majority, or
     leave it uncertain;
   - **majority**: all readers but one agree, and at least three;
   - **vocabulary**: exactly one candidate's words occur three or more times
     in the book (never for numbers);
   - **vision model** (`--vlm gemma3:4b`, through Ollama): asked twice with
     the options reversed, counted only if it answers the same both times;
     it may break a tie or side with the reading most readers gave, never
     overrule it, and is not shown disputes about what text is there at all
     (a reader with nothing, lines read in another order);
   - **Claude** (`--claude`): page crops are sent to the Anthropic API, so use
     it for public-domain books only.
5. A dispute a rule settled is marked `tie_break`. One no rule settled stores
   the reading most readers gave (the library's on a tie) and is marked
   `uncertain`.

The assessment is written `complete=False`: only the re-read pages were
compared. A later re-read of other pages carries the earlier marks along.

A page a run has already re-read is skipped, with a note: its text is that
run's consensus, and reading it again would compare the readers with the
consensus under the library's name and drop its earlier marks. To read such
a page again (new adjudications, a new reader), put the document back to its
original text first: `documents replace` with the original that
`--update-source-file` kept, then copy that original over the source file.
The command takes any document whose passages are prose windows, which is
what such a restored document has (its parser is recorded as
`plugin_direct`).

## A run

```bash
research-engine documents reread DOC_ID \
  --offsets-file quotes.txt --download \
  --tessdata-dir ~/.local/share/tessdata \
  --kraken ~/.local/share/kraken/bin/kraken --kraken-model CATMuS.mlmodel --kraken-device cuda:0 \
  --vlm gemma3:4b --judge-only-chosen --export-disputes disputes/
```

Pages are chosen with `--page N` (the Archive's text page index), `--at
OFFSET`, `--quote TEXT` or `--offsets-file` (`start` or `start end` per line).
Without `--replace` nothing is written to the database: the payload, a
`report.json` (per-reader character error rates against the consensus, every
dispute with its box on the page) and the exported disputes go to `--out`.

To settle exported disputes by hand, look at each crop and write a JSON file
mapping the dispute id to the option letter or the chosen candidate's text
(`{"3f2a…": "B"}`, or `{"3f2a…": {"choice": "B", "by": "who"}}`). Every
decision in `report.json` carries its id, including those a rule or judge
settled, so those can be overruled the same way. When no reading is right,
write an empty choice (`{"choice": "", "note": "the page reads 1563"}`): the
dispute stays `uncertain` with that reason and no later judge is asked.
Then run again with
`--adjudications FILE`. Readings are cached by image and reader
(`--reading-cache`), so the second run reads no page again.

`--replace` then replaces the document; `--update-source-file` also rewrites
the source `.txt`, after copying the original to
`<data dir>/ocr-reread/originals/`.

Downloads happen only with `--download`, one request at a time, into
`--cache-dir`. Page images are matched to text pages by scanned leaf: the
hOCR's pages follow the images in the processed JP2 zip, named by leaf (its
listing is read, since some zips start at leaf 1 or skip one), and the images
shown (`_page_numbers.json`, else `_scandata.xml`) skip covers, colour cards
and foldouts, so text page N is often image N−1 or less. Some items' leaf data
is still a leaf out; when every image reader reads another page (sharing under
40% of the library page's words), the images up to three either side are
tried, and the report gives the shift found as `image_shift`.
