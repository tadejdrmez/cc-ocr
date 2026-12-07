# CC OCR

On-premises importer for scanned documents. Drop a scanned batch (PDF or
multi-page TIFF) into a folder; CC OCR splits it into documents, makes them
searchable and writes timestamped PDF/A files with metadata.

This started as **increment 0**, the pipeline proof of concept from the
specification (CC_OCR_Specification v0.4, chapter 10.3), and now includes the
admin console and the operator separation screen. Profiles with automatic
acceptance on run unattended and every output says "auto-accepted"; profiles
with it off wait for an operator to confirm the split.

## What it does

| Step | What happens |
| --- | --- |
| Import | Polls `in/`; takes a file only when its size is stable for N polls and it can be opened, or when `<file>.done` exists. Duplicates (same SHA-256) are refused by default; they can be processed again from the console (see [Processing a file again](#processing-a-file-again)). Originals go unchanged to `archive/`. |
| Optimise | Auto-levels, despeckle, Sauvola binarisation, border removal, DPI normalisation, skew detection, blank-page detection. The original scan stays the image in the PDF (default). |
| Split proposals | QR separator sheets, blank pages, **text rules** (logical expressions on the page's OCR text), other barcodes, fixed page count. |
| OCR | Per-page orientation and script detection; Latin pages read with `slv+hrv+srp_latn+eng`, Cyrillic with `srp+srp_latn` (configurable); low-confidence pages retried with the other set. Pages may mix both scripts: every set also reads the other one (`ocr.mixed_scripts`, adds `srp` to Latin sets). |
| Search | A search typed in Latin finds Latin and Cyrillic text: each Cyrillic word gets an invisible Serbian Latin twin in the text layer (`ocr.latin_search: latin`, default), so `Beograd` finds `Београд` and `Čačak` finds `Чачак`. The recognised text and the metadata stay as read. |
| Output | **One file per document** by default: PDF/A-3 with the metadata XML embedded (`urn:cc:ocr:metadata:1`, XSD in `src/ccocr/schemas`) and a PAdES document timestamp (RFC 3161, `ETSI.RFC3161`) that Adobe Reader shows and verifies. Optional `package: sidecars` writes PDF/A-2 + `.xml` + `.manifest.xml` + `.tsr` instead. A JSON job report per batch goes to `out/_reports/`. |

```
in/  ->  processing/  ->  out/invoice_batch_001.pdf       searchable PDF/A-3, metadata XML inside, timestamped
                          out/invoice_batch_002.pdf
                          out/_reports/batch.<job>.job-report.json
          archive/<date>/batch.pdf   (original, unchanged)
          error/                     (failed or duplicate batches + .error.txt and .error.json)
```

With `output.package: sidecars` each document is instead four files:
`.pdf` (PDF/A-2), `.xml`, `.manifest.xml` (SHA-256 of PDF + XML) and `.tsr`
(RFC 3161 token over the manifest).

Downstream systems can read the embedded XML with any PDF library, or with
`ccocr extract-xml file.pdf`.

### Output file names

- **Scan not split** (exactly one document, no separator sheet): the PDF keeps
  the scanned file's name, spaces and diacritics included.
  `in/SPISAK STAVKI BOLOVANJA ZA ISPLATU OSIGURANIKA.tif` becomes
  `out/SPISAK STAVKI BOLOVANJA ZA ISPLATU OSIGURANIKA.pdf`. On by default;
  `output.keep_input_name: false` (console: *Output & naming → Keep the scanned
  file's name when it is not split*) uses the pattern for these too.
- **Scan split** into several documents, or with a separator sheet: the
  pattern `output.naming` (default `{doctype}_{batch}_{seq}`).
- Characters unsafe on Windows (`\ / : * ? " < > |`) become `-`; names longer
  than `output.max_length` are shortened.
- Existing files are never overwritten. With `on_collision: suffix` (default)
  the next free name gets `_2`, `_3` … (for example when the same scan is
  processed again); `error` stops the batch instead. The job report says per
  document where its name came from (`name_from`: `input file` or `pattern`).

### Revision log (who and what produced the document)

Each document's metadata XML (schema 1.1, 1.2 when people are named, see
below) ends with a `<revisionLog>`: every
processing step in order, with its time and who did it. It is written before
the timestamp, so the PAdES document timestamp (or, in sidecar mode, the
manifest timestamp) covers it; changing one character of the log breaks the
timestamp. Steps: `scanned`, `reprocessed` (only when a batch is processed again, see
below), `received`, `analysed` (optimise, codes, OCR, with engine
versions), `split-proposed`, `held-for-separation`, `separation-confirmed`
or `split-auto-accepted`, `pages-reread`, `ocr-performed`, `document-assembled`,
`metadata-embedded`, `timestamp-requested`; with quality control on also
`qc-checks`, `held-for-qc`, `qc-escalated` and `qc-passed` (before
`document-assembled`).

- **Signed-in user.** When an operator confirms the separation in the console,
  the log names the person: login, display name, role, sign-in method
  (`local`; `ldap` in version 2), sign-in time and a session reference. The
  same session reference is in the console audit log entry "Sign in".
- **Who scanned and who did the OCR.** On the separation screen the operator
  enters, next to the release button, who scanned the batch, the scan date
  and the scanner (make and model), and who did the OCR and when ("OCR by" is
  filled in with the operator's name and today's date). They go into the log as
  `scanned` (first entry, at the scan date, with `scanner` and `scanDate`) and
  `ocr-performed` (at the OCR date), each with actor type `person` and
  `declaredBy` = the signed-in login that entered the name, so the log shows a
  declaration rather than a sign-in (schema 1.2). The job report keeps them
  under `batch.capture`, the console audit entry "Confirm separation" records
  them, and names and scanners already entered are offered as suggestions.
  Every field is optional; a scan date or scanner needs the person who
  scanned. For the command line: `ccocr process --scanned-by "Maja Kos"
  --scan-date "2026-12-07 09:30" --scanner "Fujitsu fi-7160" --ocr-by "Ana
  Novak" --ocr-date 2026-12-07 ...`. Batches accepted automatically from a
  watched folder have no screen to enter them on.
- **No operator.** Batches from a watched folder whose profile accepts splits
  automatically have no signed-in user. The log then names the CC OCR service
  (`cc-ocr-watcher`, or `cc-ocr-cli` with the OS account) and says that no
  operator confirmed the batch, together with the profile version and who
  published it, since that person authorised unattended processing.
- **Server-side copy.** The job report (`out/_reports/`) keeps each document's
  log plus `timestamp-applied` (genTime, serial, TSA, verified), which cannot
  be inside the data it timestamps. The console shows it on the job report page.

## Profiles

Every setting, its default and recommended value, how to get the best OCR and
the best image quality for the file size, recommended presets, and how the
timestamp, embedded metadata and revision log support eIDAS 2.0, ZVDAGA and
UVDAG: see [docs/profiles.md](docs/profiles.md).

## Run with Docker

### Windows PC (Docker Desktop with WSL2)

```powershell
docker load -i cc-ocr-0.2.0.tar          # or: docker compose build
$env:CCOCR_DATA="C:\Scan"; docker compose up -d
```

Scanners save into `C:\Scan\in`; results appear in `C:\Scan\out`. The admin
console runs on http://localhost:8080 (see below).

### Linux server (e.g. next to CC_archive)

```bash
docker load -i cc-ocr-0.2.0.tar
CCOCR_DATA=/srv/scan docker compose up -d
```

### Offline transfer

```bash
docker build -t cc-ocr:0.2.0 .
docker save cc-ocr:0.2.0 | gzip > cc-ocr-0.2.0.tar.gz   # copy this file to the target machine
```

### One-off commands

```bash
docker run --rm -v C:\Scan:/data cc-ocr:0.2.0 process /data/batch.pdf --out /data/out
docker run --rm -v C:\Scan:/data cc-ocr:0.2.0 separator-sheet --doctype invoice --doctype contract --out /data/separators.pdf
docker run --rm -v C:\Scan:/data cc-ocr:0.2.0 test-rule /data/batch.pdf --expr 'top contains "račun"'
docker run --rm -v C:\Scan:/data cc-ocr:0.2.0 verify /data/out --tsa-dir /data/.ccocr/test-tsa
```

## Admin console

`docker compose up -d` starts two containers from the same image: `ccocr`
(the folder watcher) and `ccocr-admin` (the web console on port 8080, change
it with `CCOCR_ADMIN_PORT`).

1. On first start the console prints a setup code:
   `docker compose logs ccocr-admin`. Open `http://<host>:8080/setup`, enter
   the code and create the first administrator.
2. The console imports `/app/config/watch.yaml` and its profiles once (mount
   your own config there to import it). After that the database
   (`/data/.ccocr/admin.sqlite`) is the source of the configuration.
3. Every publish or folder change writes `/data/.ccocr/config/watch.yaml` and
   one YAML per published profile. The watcher reloads it within one poll
   interval; no restart is needed. Do not edit those files by hand.

Folders can be entered in the console as they are named on the host
(`C:\OCR_Work_SDS\in`) when the deployment declares its bind mounts in
`CCOCR_HOST_MOUNTS` (host=container pairs separated by `;`, e.g. in `.env`:
`CCOCR_HOST_MOUNTS=C:\cc-ocr\data=/data;C:\OCR_Work_SDS=/mnt/sds`). A folder
outside the shared ones is rejected with a hint; to add one, add it to the
`volumes` of both services and to `CCOCR_HOST_MOUNTS`, then `docker compose up -d`.

What the console covers: profiles (draft, publish, history with compare and
restore, YAML import/export), split rules with a live tester, folders (input
and output settings per folder), separator sheets, document types, trust
services (TimeStamp URL, trust anchors, credentials, connection test; e-seal
settings are stored but sealing is not active yet), local users with the roles
Administrator, Operator and Reviewer, system settings and the append-only audit
log with CSV export. LDAP / Active Directory follows in version 2.

Automatic acceptance of split proposals is **off by default** for new
profiles. Switching it on needs a written reason and is audited. The shipped
example profiles have it on.

### Operator separation screen

A batch from a profile with auto-accept off is analysed once (optimise, codes,
OCR) and parked in `/data/review/<job>/` with page images and the proposed
documents. Nothing reaches the output folder yet. Under **Separation** an
Operator (or an Administrator when separation of duties is off):

- sees every page with its proposed document boundaries, separator sheets,
  blank pages and low-confidence flags, and the OCR text of each page;
- splits or joins documents by clicking between two pages, leaves pages out,
  turns pages that are upside down or sideways (those pages are read again);
- sets the document type and classification per document;
- confirms and releases the batch, or rejects it with a reason.

The console writes `decision.json` into the job folder; the watcher applies
it on its next poll, reusing the OCR it already did, and the job report and
metadata say "confirmed by <login>". A rejected batch moves to `error/` with
the reason. Both are in the audit log. Reordering pages and correcting OCR
text are not part of this version.

### Processing a file again

Every file in `error/` (a duplicate, a failed job, a rejected batch) is listed
under **Jobs & logs → Errors**. An Administrator or Operator can tick files, or
use **Process all duplicates again**, give a reason (required, e.g. "new
profile settings") and send them back. Reviewers can only look.

- The console writes `<file>.reprocess.json` next to the file; on its next
  poll the watcher processes it in the watched folder it came from (recorded
  in `<file>.error.json`; for older error notes without it, choose the
  folder in the form), with that folder's **current** profile, even when the
  same file was processed before. Operator separation applies as usual.
- The new job's documents start their revision log with a `reprocessed` step:
  who asked (signed-in user, as for separation), when, the reason and the
  earlier job id (`previous_job`). The job report has the same under
  `reprocess_of`, and the console shows it on the job report page. The
  console audit log has an entry "Process again" per file.
- Earlier output is not changed or deleted: both versions exist, each with its
  own timestamp, and the duplicate record points to the newest job.
- The `.error.txt`, `.error.json` and request are kept in
  `error/_reprocessed/<date>/`.

A watched folder can also be set to process repeated files again
automatically (**Watched folders → Same file again → Process again**). Those
jobs also get the `reprocessed` step, with `trigger=folder-setting` and the
CC OCR service as the actor.

### Quality control (optional)

A profile can require a second person to check the documents against the
paper originals before they are timestamped (`qc.mode: sample | full`, off by
default). Batches then wait under **Quality control** for a user with the
**QC reviewer** role, who can never be the operator who separated the same
batch. The reviewer passes each document, or fails it with a reason and sends
the batch back to separation or to rescan (error folder, *Process again*).
Automatic checks flag blank, skewed, low-resolution, low-confidence and
colourless pages first. In sample mode, one failed document sends the whole
batch to full review. The result goes into each PDF's revision log before the
timestamp. See [docs/quality-control.md](docs/quality-control.md).

Passwords for the TimeStamp service entered in the console are stored in
`/data/.ccocr/secrets.json` (mode 0600); `CCOCR_TSA_USER` / `CCOCR_TSA_PASSWORD`
in the environment take precedence. Put the console behind HTTPS (reverse
proxy) when it is reachable from other machines, and set `CCOCR_HTTPS_ONLY=1`.

## Splitting by text rules

A rule proposes a new document on every page where it is true:

```yaml
split:
  proposals: [qr-separator, blank-page, text-rule]
  rules:
    - name: invoice-header
      expr: 'top matches /(RAČUN|INVOICE)\s+(št|no)\.?/i AND NOT top contains "nadaljevanje"'
      doctype: invoice
    - name: contract
      expr: 'top contains "pogodba" OR top contains "уговор"'
      doctype: contract
```

| Term | Meaning |
| --- | --- |
| `text`, `top`, `bottom` | whole page, top zone, bottom zone (`split.zone`, default 25 %) |
| `contains "x"`, `startswith "x"` | case-insensitive; diacritics count (`č` is not `c`) |
| `matches /regex/i` | Python regular expression, flags `i m s` |
| `page`, `words`, `confidence` | numbers, compared with `== != < <= > >=` |
| `prev_blank`, `first_page` | true/false |
| `AND`, `OR`, `NOT`, `( )` | combine |

Use `ccocr test-rule <batch> --expr '…'` to see which pages a rule hits.

## Separator sheets

`ccocr separator-sheet --doctype invoice --classification 4.2.1` prints an A4
page with a QR code `CCOCR:1;SEP;DT=INVOICE;CLS=4.2.1`. Put one in front of each
document; the sheet is removed and its values become the document's metadata.

## Timestamps

In single-file mode the timestamp is a PAdES document timestamp inside the
PDF; it covers the whole file including the embedded XML. In sidecar mode it
is a `.tsr` token over the hash manifest.

| Mode | Use |
| --- | --- |
| `openssl-local` | Built-in **test** TSA (created on first start in `/data/.ccocr/test-tsa`). Non-qualified. |
| `http` | Any RFC 3161 TSA, e.g. the cc-ca TimeStamp service. Set `timestamp.url`; credentials via `CCOCR_TSA_USER` / `CCOCR_TSA_PASSWORD`. |
| `none` | No timestamp. |

Every report marks non-qualified timestamps as such. With `required: true`
(default) a document is never delivered without a verified timestamp: if the
TSA is down, the batch fails, is retried, and finally lands in `error/`.

### CC Test CA (cc-ca TimeStamp service)

Use `profiles/cc-test-ca.yaml`. Once per installation, download the test root
(checked against its pinned SHA-256) and the issuing CA into the data volume,
never into the image:

```bash
docker compose run --rm ccocr fetch-trust --dir /data/.ccocr/trust \
  --root-url http://pki-test.comp-consulting.eu/certs/root-2026.pem \
  --root-sha256 DD:79:4F:F8:E2:FE:E2:A8:16:CB:5B:26:DB:50:0F:47:B2:D7:C6:E6:D3:6C:5D:FB:2F:F8:96:53:FA:DE:9E:39 \
  --chain-url http://pki-test.comp-consulting.eu/certs/issuing-2026.crt
```

The profile uses the OCR unit `/tsa/ocr` (CC TEST OCR TSU 01), which needs basic auth
(`CCOCR_TSA_USER` / `CCOCR_TSA_PASSWORD` as environment secrets). The TSA is
firewalled to known servers. With `embed_validation: true` the TSA chain's OCSP/CRL
answers are stored in the PDF, so it still validates when the CA is offline.

## Develop

```bash
pip install -e '.[test]'      # needs tesseract (+ slv hrv srp srp-latn bos sqi osd), ghostscript
pytest
python tests/synth.py demo.tif   # synthetic 7-page batch (no customer data)
ccocr init-test-tsa ./tsa
ccocr process demo.tif --profile profiles/example.yaml --out out --tsa-dir ./tsa
```

## Known limits of this increment

- The separation screen keeps the batch's page order (no reordering) and
  does not edit OCR text. Field-level validation (spec step 7) beyond document
  type and classification comes later.
- The console UI is English; the Slovenian and Serbian catalogues are prepared
  but not translated yet.
- With `pdf_image: original`, skew is detected and reported but not corrected,
  so the text layer stays aligned with the unchanged scan.
- Page image `pdf_image: mixed` ("Black and white, signed or stamped pages in
  colour"): each page is checked for a handwritten signature or a stamp/seal
  (`ccocr/marks.py`). Those pages keep the original scan (colour, not
  straightened); all other pages get the cleaned black-and-white image.
  `optimiser.keep_colour_for` picks the checks: `colour-ink` (stamps and
  signatures in blue/red/other coloured ink) and `handwriting` (signatures and
  stamps in black ink: large, thin-stroked ink shapes after table lines are
  removed). Both are heuristics that lean towards keeping colour; a drawing or
  line chart can count as handwriting. The job report gives, per page, the
  image used and the marks found, and the revision log lists the pages that
  kept the scan. Combine with `output.size: compact` to shrink the kept pages too.
- File size: `output.size: original` (default) keeps the scan's own images
  (JPEG, CCITT G4, ...) as they are. `output.size: compact` decides per page:
  pages without real colour (paper tint, scanner noise and colour fringes do not
  count) are stored grey, pages with a stamp, signature or logo stay colour; both
  are stored as JPEG (`output.jpeg_quality`, default 50), optionally at a lower
  resolution (`output.compact_dpi`, e.g. 200; 0 keeps it). Black-and-white pages
  and the text layer stay lossless. The job report lists what was done per page.
- PDF/A is produced by OCRmyPDF/Ghostscript; an independent veraPDF check is planned.
