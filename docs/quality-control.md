# Quality control (QC)

Quality control is an optional step in which a **second person** checks the
documents against the paper originals **before** they are timestamped and
written to the output folder (and from there to the eArchive). The eIDAS 2.0 /
ZVDAGA scanning process expects this check ("four eyes"). It is **off by
default** and is switched on per profile.

## How the process runs

```
scan ─► analysis + automatic checks ─► separation (operator)* ─► QC queue (QC reviewer)
                                                                  │
                     ┌────────────────────────────────────────────┼─────────────────────────────┐
                     ▼                                            ▼                             ▼
          pass: revision log + timestamp            fail: back to separation         fail: rescan
          + output folder (eArchive)                (wrong split, order, type)      (batch to the error
                                                                                     folder, "Process again")
```

\* Skipped when the profile accepts splits automatically or does not split.
With QC on, those batches still wait in the QC queue.

1. **Scan.** Unchanged.
2. **Automatic checks.** These run during the analysis and flag pages for the
   reviewer. They never pass or fail a document on their own:
   - blank page inside a document
   - skewed page (more than `qc.max_skew_deg`)
   - low resolution (below `optimiser.min_dpi`)
   - low OCR confidence (below `ocr.min_confidence`), or no text found
   - page scanned without colour, when `qc.require_colour` is on (signature
     and stamp colours are lost)
3. **Separation.** The operator works as before. When the batch is confirmed,
   it goes to the QC queue instead of being written.
4. **QC.** In the console, under **Quality control**, a user with the
   **QC reviewer** role opens the batch, compares each document with the paper
   original and marks it **Pass** or **Fail with a reason**. Things to check:
   every page is there and in order, the pages are legible, nothing is cut off,
   signatures and stamps are visible, and the document type is right. Pages
   flagged by the automatic checks are outlined in red.
5. **Result.**
   - **Every checked document passes.** The documents are written and
     timestamped. Each PDF's revision log has a `qc-passed` entry naming the
     reviewer, written before the timestamp so the timestamp covers it.
   - **Back to separation.** The batch returns to the separation screen with
     the QC reasons shown at the top. Once the operator confirms it again, it
     comes back to QC.
   - **Rescan.** The batch moves to the error folder with the reasons, and the
     error list offers **Process again** for it. The QC record is kept in
     `out/_reports/<batch>.<job>.qc-rejected.json`, because no document was
     produced.

## Settings (profile → Quality control)

| Key | Default | Meaning |
| --- | --- | --- |
| `qc.mode` | `off` | `off`, `sample` or `full`. Turning QC off, or from full down to sample, needs a written reason, which goes into the audit log. |
| `qc.sample_percent` | 10 | Sample mode only: the share of each batch's documents that is checked, at least one. Documents with flagged pages are always checked. |
| `qc.max_skew_deg` | 2.0 | Automatic check: pages skewed more than this are flagged. |
| `qc.require_colour` | false | Automatic check: flag pages scanned in black and white or grey. |

```yaml
qc:
  mode: sample
  sample_percent: 10
```

### Sample or full

- **Full.** Every document is checked. Use it for records of legal
  significance (contracts, decisions, documents whose originals will be
  destroyed).
- **Sample.** Use it for routine records. The sample is reproducible: the same
  batch always gives the same sample, so an auditor can repeat it. **If one
  sampled document fails, the whole batch goes to full review.** The reviewer
  then checks every document, and the results already given are kept. The
  reviewer can also send a batch straight back to separation or to rescan.

## Who may do QC

- Only a user with the **QC reviewer** role (*Users & roles*). An administrator
  without that role cannot, and with separation of duties on, an administrator
  cannot be given it.
- **Never the operator who separated the same batch.** This rule always
  applies, whether separation of duties is on or off. Give the reviewer role to
  a different person than the operators.

## What is recorded

| Where | What |
| --- | --- |
| Revision log in each PDF (metadata XML, covered by the timestamp) | `qc-checks` (automatic checks and flagged pages), `held-for-qc` (mode and sample), `qc-escalated` (failed sample), `qc-passed` per document: reviewer (login, name, role, sign-in), time, whether the document was checked or was covered by the sample, flagged pages, and who did the separation |
| Job report (`out/_reports/*.job-report.json`) | `qc`: mode, sample %, escalation, reviewer, time, how many checked; per document `qc` |
| QC rejection report (`*.qc-rejected.json`) | The full log of a batch rejected for rescan, with the reasons |
| Console audit log | Pass quality control / Fail QC sample / QC: back to separation / QC: reject for rescan, with the reasons |
