# CC OCR profiles: settings, quality and compliance

A profile is the complete recipe CC OCR applies to a scanned batch: image
clean-up, OCR languages, splitting, output and naming, and the timestamp.
Every input folder has exactly one profile. Profiles are edited and published
in the admin console (versioned, audited); YAML is the import/export format.
Any key left out takes the default below (`src/ccocr/profile.py`).

![Console → Profiles](img/console-profiles.png)

*Console → Profiles*

Screenshots come from a demo installation of CC OCR 0.2.0 with PR #5 and #6.

Settings marked **PR #5** (Latin/Cyrillic search) and **PR #6** (B&W, colour
if signed or stamped) come from pull requests that are not merged yet.

## Settings reference

### General

| Key | Default | Recommended / notes |
| --- | --- | --- |
| `profile` | `default` | Short unique name; usable in file names as `{profile}`. |
| `document_type` | `document` | Used when no separator sheet or rule gives a type. |
| `classification` | empty | Classification-plan code when a folder holds one record class. |
| `document_types` | invoice, contract, document | Separator sheets with another type are flagged. |

![Profile → General](img/console-tab-general.png)

*Profile → General*

### `optimiser` (image clean-up; changes only the image OCR reads unless `pdf_image` says otherwise)

| Key | Default | Allowed | Recommended / notes |
| --- | --- | --- | --- |
| `despeckle` | true | bool | true: 3×3 median removes dust and fax noise. |
| `contrast` | true | bool | true: auto-levels; helps faint copies and dark scans. |
| `binarise` | sauvola | sauvola, otsu, none | sauvola (adaptive: stains, shadows, coloured paper). |
| `deskew` | true | bool | true. With `pdf_image: original` the angle is reported, not applied. |
| `max_deskew_deg` | 10 | 0–45 | 10. |
| `crop` | true | bool | true: dark scanner borders painted white (text does not move). |
| `dpi` | 300 | 150–600 | 300: OCR working resolution. |
| `min_dpi` | 200 | 72–600 | 200: lower pages are flagged. |
| `blank_threshold` | 0.004 | 0–0.05 | 0.004 (0.4 % ink). Raise for recycled paper; lower if near-empty pages get dropped. |
| `pdf_image` | original | original, optimised, mixed (PR #6) | See "Image quality and file size". |
| `keep_colour_for` (PR #6) | colour-ink, handwriting | either or both | Both; only used with `mixed`. |

![Profile → Optimiser](img/console-tab-optimiser.png)

*Profile → Optimiser*

### `ocr`

| Key | Default | Recommended / notes |
| --- | --- | --- |
| `osd` | true | true: pages turned upright; script picks the language set per page. |
| `latin` | slv, hrv, srp_latn, eng | Only languages that occur, main language first (e.g. `[slv, eng]`). |
| `cyrillic` | srp, srp_latn | Keep both for Serbian. |
| `default` | slv, eng | Used when a page has too little text to detect the script. |
| `mixed_scripts` (PR #5) | true | Every set also reads the other script. false for Slovenian-only folders (faster). |
| `latin_search` (PR #5) | latin | `latin`: invisible Latin twin per Cyrillic word, so "Beograd" finds "Београд". |
| `min_confidence` | 60 | Below it the page is re-read with the other sets and flagged. 70 for high-value records. |
| `output` | auto | auto = PDF/A-3b single file, PDF/A-2b with sidecars. |

Installed Tesseract packs: slv, hrv, srp, srp_latn, bos, sqi, eng, osd.

![Profile → OCR & languages](img/console-tab-ocr.png)

*Profile → OCR & languages*

### `split`

| Key | Default | Recommended / notes |
| --- | --- | --- |
| `proposals` | qr-separator, blank-page, text-rule | QR separator sheets are the most reliable; `[]` = one file in, one PDF out. Also: fixed-count, barcode. |
| `zone` | 0.25 | Top/bottom zone for rules. |
| `fixed_count` | none | Only for uniform forms. |
| `rules` | none | See "Splitting by text rules" in the README; test with `ccocr test-rule`. |
| `auto_accept` | false | false: an operator confirms each batch. On needs a written reason (audited). |
| `drop_blank_pages` | true | false only if every physical side must be kept. |

![Profile → Split](img/console-tab-split.png)

*Profile → Split*

### `output`

| Key | Default | Recommended / notes |
| --- | --- | --- |
| `package` | single | single: one PDF/A-3, XML embedded, PAdES timestamp. |
| `metadata` | [xml] | xml (+ filename). Also sidecar-xml. |
| `naming` | `{doctype}_{batch}_{seq}` | Tokens `{doctype} {classification} {batch} {seq} {date} {profile}` + separator fields. |
| `date_format` | `%Y-%m-%d` | Sorts correctly. |
| `max_length` | 120 | 20–240 characters. |
| `on_collision` | suffix | Files are never overwritten. |
| `size` | original | original or compact. |
| `jpeg_quality` | 50 | 30–95, compact only. 50 measured as the balance. |
| `compact_dpi` | 0 | 0 = keep, or 100–600; 200 roughly halves colour pages again. |

![Profile → Output & naming](img/console-tab-output.png)

*Profile → Output & naming*

### `qc` (quality control, optional)

A second person checks the documents against the paper originals before they
are timestamped. Off by default. The whole process is described in
[quality-control.md](quality-control.md).

| Key | Default | Recommended / notes |
| --- | --- | --- |
| `mode` | off | `full` for records of legal significance and before originals are destroyed; `sample` for routine records. Turning it off or down needs a reason (audited). Quote it in YAML (`"off"`). |
| `sample_percent` | 10 | Sample mode: share of each batch's documents checked (at least one). Flagged documents are always checked; one failure sends the batch to full review. |
| `max_skew_deg` | 2.0 | Pages skewed more than this are flagged for the reviewer. |
| `require_colour` | false | true: flag pages scanned in black and white or grey (signature and stamp colours lost). |

Only a user with the **QC reviewer** role checks, and never the operator who
separated the same batch.

### `timestamp`

| Key | Default | Recommended / notes |
| --- | --- | --- |
| `mode` | openssl-local | `http` with the cc-ca TimeStamp service. `openssl-local` is a test TSA only. |
| `url` | empty | cc-ca OCR TSU. Credentials only via `CCOCR_TSA_USER` / `CCOCR_TSA_PASSWORD`. |
| `ca_file`, `chain_file` | empty | From `ccocr fetch-trust` into `/data/.ccocr/trust`, never into the image. |
| `embed_validation` | false | true: TSA chain OCSP/CRL stored in the PDF (long-term validation). |
| `required` | true | true: no output without a verified timestamp. |
| `qualified` | false | true only for a TSA on an EU trusted list. |

![Trust services (demo with the built-in test TSA; production uses the cc-ca TimeStamp service)](img/console-trust.png)

*Trust services (demo with the built-in test TSA; production uses the cc-ca TimeStamp service)*

## Getting the best OCR

Scanner: 300 dpi, colour or grey for mixed mail (black and white only for
plain text), scanner JPEG quality 80+ or lossless, duplex with
`drop_blank_pages: true`, scanner "auto-enhance" off. Size is reduced later
by `output.size: compact`, not at the scanner.

Profile: short language sets with the main language first; `osd: true`;
`mixed_scripts: true` for Serbian/Bosnian mail; `min_confidence: 60`; all
clean-up switches on; `dpi: 300`.

| Symptom | Change |
| --- | --- |
| Low confidence on faint copies | Keep `contrast`; rescan at 300 dpi grey. |
| Junk characters along edges | `crop: true`; clean the scanner glass. |
| č→c, š→s | Main language first; remove unused languages. |
| Cyrillic page unreadable | `osd: true`; check `cyrillic`; `mixed_scripts: true`. |
| Near-empty page dropped | Lower `blank_threshold` or `drop_blank_pages: false`. |

## Image quality and file size

`optimiser.pdf_image` chooses the stored image; `output.size` chooses how
colour/grey images are compressed. The text layer and black-and-white images
are always lossless; the original scan always goes unchanged to `archive/`.

| `pdf_image` | PDF shows | Use for |
| --- | --- | --- |
| `original` | The scan as delivered | Evidential records, stamps, signatures, photos. |
| `mixed` (PR #6) | Signed/stamped pages: original scan; others: cleaned B&W (G4) | Letters and contracts with one signature page. |
| `optimised` | Cleaned, straightened B&W (typically 5–10× smaller) | Plain text where colour has no meaning. |

`output.size: compact` stores pages without real colour as grey and pages
with colour (≥ 2 mm²: stamp, blue signature, logo) as colour, both JPEG at
`jpeg_quality`, optionally at `compact_dpi`. Measured on 3 synthetic colour A4
pages at 300 dpi (PR #3):

| Input | q50 | q50, 200 dpi | q75 |
| --- | --- | --- | --- |
| Scanner JPEG, 4.3 MB | 0.95 MB | 0.55 MB | 1.59 MB |
| Lossless PNG, 43.1 MB | 0.96 MB | 0.55 MB | 1.72 MB |

No lossy JBIG2 and no layered (MRC) compression are used.

## Recommended presets

| Preset | `pdf_image` | `size` | quality / dpi | Split |
| --- | --- | --- | --- | --- |
| Archive, evidential | original | original | – | qr-separator, `auto_accept: false` |
| Signed correspondence | mixed | compact | 50 / 0 | qr-separator, text-rule |
| Invoices, high volume | original or mixed | compact | 50 / 200 | text-rule, qr-separator |
| Plain text | optimised | original | – | blank-page or fixed-count |
| One file in, one PDF out | original | compact | 50 / 0 | `proposals: []` |

For records always: `timestamp.mode: http`, `required: true`,
`embed_validation: true`, `package: single`, `metadata: [xml]`.

## eIDAS 2.0 and Slovenian rules

Each output PDF/A-3 carries its conversion documentation and is sealed:

- **Metadata XML** (`urn:cc:ocr:metadata:1`, schema 1.1), embedded as an
  associated file (`/AFRelationship /Data`): source SHA-256, profile and
  version, document type, classification, engines and versions.
- **Revision log** inside it: every step with time and actor (signed-in
  operator, or `cc-ocr-watcher` with the profile version and its publisher),
  and with quality control on, the QC reviewer and result.
- **PAdES document timestamp** (RFC 3161, `ETSI.RFC3161`) from the cc-ca
  TimeStamp service over the whole file, including XML and log.
- **e-seal "cc-ocr"** from cc-ca: Phase 2.

| Requirement | Source (verify article numbers) | Met by |
| --- | --- | --- |
| Integrity and time | eIDAS Art. 41–42 | PAdES timestamp; qualified only with an EU-listed TSA |
| Origin | eIDAS Art. 35 | cc-ca e-seal (Phase 2) |
| Long-term verifiability | eIDAS Art. 3(48), 45j | `embed_validation`, PDF/A, re-timestamping in the eArchive |
| Reliable conversion, conversion documentation | ZVDAGA Art. 9–10 | Image decisions per page, confidence flags, revision log, job report |
| Register of converted units, documented method | UVDAG Art. 14 | Job ID, source hash, versioned published profiles |
| Accountable person | ZVDAGA Art. 31 with confirmed internal rules | Named operator (`auto_accept: false`) |
| Check of the conversion by a second person | ZVDAGA Art. 9–10, internal rules | `qc.mode: sample` or `full`: named QC reviewer in the revision log, before the timestamp |
| Reconversion traceable to the earlier one | ZVDAGA Art. 9–10 | **Process again** (Jobs & logs → Errors): reason required; `reprocessed` step in the revision log with who, when, why and `previous_job`; earlier output kept |

A file processed once is refused as a duplicate (same SHA-256). To convert
it again, for example with new profile settings, an Administrator or Operator
uses **Process again** in Jobs & logs → Errors; it runs with the folder's
current profile, and the new documents name the earlier job. The folder
setting "Same file again → Process again" does the same automatically, with
the CC OCR service as the actor.

eIDAS does not regulate scanning itself; the workflow, QC and originals come
from ZVDAGA, UVDAG, P-ETZ and the internal rules, which should name one
published profile per record class. Open gaps: retention and case number,
eArchive receipt, originals log.
