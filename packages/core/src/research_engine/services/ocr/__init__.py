"""Re-reading scanned pages with several OCR readers and storing their consensus.

The design is `docs/design/kindle-verified-ocr-architecture.md` §7.2–7.4 and
§11, applied to a second source: a public-domain book scanned by the Internet
Archive, whose uncorrected OCR is already in the library.

* `normalize` — the fixed comparison form (NFC, ligatures, line-end
  hyphenation, whitespace), with a map back to raw offsets.
* `align` — every reader aligned against the base reading; the spans where
  any reader differs.
* `consensus` — confirm what every reader agrees on, settle the rest by an
  ordered tie-break that may only choose among the readers' candidates, and
  mark everything that was not confirmed.
* `pages` — which characters of a document a scanned page holds.
* `reread` — the whole operation on one document: readings in, a replacement
  payload out.

Nothing here imports an OCR engine. Readers are adapters
(`research_engine.adapters.ocr`) that hand back text.
"""
