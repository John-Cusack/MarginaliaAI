# Checking a scanned book before you put it away

`research-engine scan check` looks through a folder of page pictures and lists
the pages to scan again. Run it while the book is still on the desk: a page that
was skipped or cut off cannot be repaired later.

Made for the CZUR ET24 Pro in **Curved Books** mode, where each picture is one
page. Any folder of one-page pictures works.

## Use

1. Scan the whole book.
2. Check it. Without a folder, it takes the CZUR app's newest scan:

   ```bash
   research-engine scan check
   ```

3. Scan the listed pages again **into the same session**, so the new pictures
   land at the end of the same folder. Order does not matter.
4. Run the check again. It uses the new pictures in place of the spoilt ones, and
   reads only the new ones. Repeat until it says *Nothing to scan again*.
5. Compare *the last page found* with the book. A page missing after the last one
   cannot be noticed.

```
206 pictures, pages i–xi, xiv–xxvi, 1–179

Scan these again:
  pages xii–xiii: these pages are in no picture
  pages 66–67: text runs off the side of the picture (book tilted 16°); pictures 91–92

Look at these:
  pages 70–71: the book was tilted, but no text seems to be cut; pictures 95–96

Sorted out, nothing to do:
  pages 130–131: scanned more than once; using one copy; pictures 157–158 → 155–156
```

A book of 200 pages takes about a minute. The pictures are never changed.

## What it finds

| Heading | Means |
|---|---|
| **Scan these again** | A page is in no picture, its text runs off the side, or nothing on it can be read |
| **Look at these** | Tilted, much less sharp than the rest, a finger over the text, or no page number could be worked out. Open the picture and decide. |
| **Sorted out** | Repeated pages, rescans put in place, extra shots, pages with no text. Nothing to do, unless a page listed as having no text is not blank in the book. |

## What it cannot find

- Glare, and a fingertip over only a few words.
- Pages after the last one scanned.
- A missing page in a book without page numbers.
- Misread words. That is a later step.

## Installing

It needs Tesseract (`sudo apt install tesseract-ocr`, or `brew install
tesseract`) and the `scan` extra: `pip install "marginalia-ai[scan]"`. For a book
in another language, install its Tesseract data and pass, for example,
`--lang deu`.

## Correcting it

The page list is `book.json`, at the path printed on the last line. To overrule
it, change a picture's entry and set `"label_from": "operator"`: later runs keep
that entry as it is.

```json
{"image": "image00013.jpg", "sha256": "…", "label": "xiv", "label_from": "operator"}
{"image": "image00279.jpg", "sha256": "…", "dropped": "the table", "label_from": "operator"}
```

`--json` prints the report for a program to read.

Design: [`docs/design/scanned-book-pipeline.md`](design/scanned-book-pipeline.md).
