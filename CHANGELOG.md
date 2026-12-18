# Changelog

All notable changes to this project are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the project
adheres to [Semantic Versioning](https://semver.org/).

## [Unreleased]

## [0.12.1] - 2026-12-18

### Changed

- **Costs are printed in credits, not dollars.** The LLM gateway bills in
  credits since 2026-12-18 (615.98 per USD of provider cost), and prism relays
  that figure in `usage.estimated_cost`. The per-document line, the run
  summaries, `DatabaseExtractionReport` and the example scripts and notebooks
  now print `1,234.50 credits` where they printed `$1.235`. The fields
  (`estimated_cost`, `total_cost`) keep their names and types; only the unit of
  the number changed, on the gateway's side.

## [0.12.0] - 2026-12-17

### Changed

- **A patient is found by any identifier on its FHIR Patient resource, not
  only `urn:cavell:patient`.** Wherever the client takes a patient identifier
  (`Document.patient_identifier`, `LabResult.patient_identifier`,
  `Patient.identifier`, `client.find_patient_id()`), every entry of
  `Patient.identifier` now counts, whatever its `system` and `use`. A note or
  lab result filed under a former patient number goes to the patient that
  carries that number, instead of being rejected (CSV, labs) or creating a
  second patient (`extract_from_database()`). A value that is some patient's
  `urn:cavell:patient` identifier still means that patient, as before. A value
  several patients carry under other systems is ambiguous: its rows are
  rejected (`reference`) and the new `AmbiguousPatientError` is raised by
  `find_patient_id()`. See "Patients with Several Identifiers" in the
  ingestion guide.
- `extract()` and `extract_all()` resolve a document's patient in FHIR when it
  was not in this run's `seed()` list, so a patient seeded by an earlier run
  is no longer rejected as unknown.
- `seed()` looks each patient up before writing it (one search per patient up
  to 50 patients, one scan of all Patient resources beyond that), and
  `extract_from_database()` / `ingest_from_database()` scan every Patient
  resource rather than only those with a `urn:cavell:patient` identifier.
- `document_id` uniqueness per patient now spans all of the patient's
  identifiers: the same id under two identifiers of one patient is one
  document.

### Fixed

- **`seed()` no longer deletes identifiers another system added to a
  Patient.** Seeding an existing patient replaces the resource; the
  identifiers it carries besides the seeded one are now written back with it.
- Patient identifiers containing `|`, `,`, `$` or `\` are escaped in the
  lookup, so they can be found.

## [0.11.0] - 2026-12-14

### Security

- **Development lockfile moved off vulnerable soupsieve and tornado.**
  `uv.lock` now pins soupsieve 4.1.3 (GHSA-mmhr-3c5m-f64f,
  GHSA-6655-6qjp-jx7x, GHSA-4j63-6c4x-wfg4, GHSA-7g44-g9rc-x53w) and
  tornado 6.6.1 (GHSA-5cjw-f85j-cv6r). Both reach the project only through
  the `notebook` extra and the docs toolchain; the core client does not use
  them. The installed package is unchanged: pip resolves these at install
  time, so if you use the `notebook` extra, upgrade them in your environment
  (`pip install -U soupsieve tornado`).

### Changed

- The lockfile is resolved for Python 3.11.5 and newer, because the patched
  soupsieve releases require it. `uv sync` for development needs 3.11.5+;
  the package itself still supports Python 3.11 and later.
- The copyright holder in `LICENSE` is now Polaris Health BV, the legal
  entity behind Cavell. The license remains MIT.

### Fixed

- **Limits in `reference_low` / `reference_high`.** Both fields used to
  accept only plain numbers, so a row whose range was exported as `<5` or
  `>60` was rejected, losing a valid result. A limit on its own side is now
  read as that bound: `<5` / `<=5` in `reference_high` is an upper bound of 5,
  `>60` / `>=60` in `reference_low` a lower bound of 60. A limit in the other
  field (`<5` in `reference_low`) is rejected, rather than stored backwards.
- **Text reference ranges.** Text in a reference field (`Negatief`,
  `3.5-5.1`, `see report`) used to reject the row. Text in one of the two
  fields, with the other empty, is now stored verbatim as the Observation's
  `referenceRange.text`, for numeric and text results alike. Text next to
  anything in the other field is rejected. Requires a Prism deployment that
  supports text reference ranges; an older one stores the result without the
  text, and the SDK logs a warning for those rows.
- Reference bounds read from a database `NUMERIC` / `DECIMAL` column (a
  `Decimal`) were rejected as "not numeric"; they are now read as numbers.
- **More comparator spellings in `value`.** `≤5`, `≥60`, `=<5`, `=>60` and
  `< =5` are read as `<=` / `>=`, so they become a number with a comparator
  instead of text.

### Added

- **`decimal_separator`** on `LabResult` — usually passed once, as
  `LabResult.from_rows(..., decimal_separator=",")` or
  `ingest_from_database(..., decimal_separator=",")`. With `","` every comma
  is decimal and periods group thousands (`0,014`, `1.234,5`); with `"."` the
  reverse (`150,000`). Such values used to be rejected as ambiguous, and
  still are without it. A number that does not fit the declared format is
  rejected; numbers that arrive as numbers (dataframe floats, database
  `NUMERIC` columns) are used as they are.
- **Warnings for rows stored differently from how they were given.** A value
  that is not a plain number (`5.2 H`, `< 5.0 mmol/L`), a unit or reference
  range dropped because the value is text, and a text range the Prism
  deployment did not store are logged at WARNING on `cavell_client.labs`,
  grouped by kind with the first
  rows of each. See "Warnings: stored, but not as given" in the CSV field
  reference.

## [0.10.0] - 2026-11-13

### Added

- **Extract straight from a database.** `DatabaseSource` reads a table or a
  `SELECT` with the same columns as the CSV exports, through a SQLAlchemy URL,
  Engine or Connection (`pip install 'cavell-prism-client[database]'`) or any
  DB-API 2.0 connection. Values come back as the text a CSV export would hold,
  so every `from_rows()` mapping and rule applies unchanged.
  - `IngestionPipeline.extract_from_database()` extracts every document not
    yet in FHIR, built for large, growing tables. It scans only the key
    columns, works out what is already done from two bulk FHIR scans, fetches
    note text only for pending rows, seeds new patients as it goes, and
    processes them date-ordered in batches with the usual retries. A re-run
    with nothing new reads no note text and makes no extraction call. Returns
    a `DatabaseExtractionReport`.
  - `LabIngestionPipeline.ingest_from_database()` streams a lab table, skips
    rows whose `lab_result_id` is already stored before sending anything, and
    ingests the rest in chunks.
  - Both read the example CSVs' column names when `columns=` is left out
    (`DEFAULT_NOTE_COLUMNS`, `DEFAULT_PATIENT_COLUMNS`, `DEFAULT_LAB_COLUMNS`).
    Every default column must then exist exactly; otherwise the run stops
    before reading anything, naming the missing columns and the table's
    unmatched ones.
  - `Practitioner.from_rows()` and `Patient.from_rows()` accept a
    `DatabaseSource` in place of the rows, reading only the mapped columns,
    so the database workflow uses the same calls and mappings as the CSV
    one. `IngestionPipeline.seed()`'s `patients` argument is now optional,
    since `extract_from_database()` creates patients as it needs them.
- **Failure reports that say why.** Every document or lab row that does not
  land is logged at ERROR, once its retries are exhausted, with a category
  saying who has to act, the underlying detail, HTTP status and attempts, and
  what to do. The categories are `data`, `reference`, `prism_rejected`,
  `prism_unavailable`, `prism_partial`, `fhir_rejected`, `fhir_unavailable`,
  `run_aborted` and `client_error`; the detail is the API's message or your
  FHIR server's `OperationOutcome`. Each run ends with a summary per category.
  `failures_path=` on `extract()`, `extract_all()`, `ingest()` and the
  database entry points appends the same records to a JSON Lines file.
  `IngestionOutcome` gains `category`, `detail`, `http_status`, `attempts`,
  `date` and `rejected`; `LabRejection` gains `category`; `FailureRecord` is
  exported.
- `FHIRClient.list_patient_ids()`, `list_document_keys()` and
  `list_lab_result_keys()`: bulk, paginated identifier scans.
- `docs/notebooks/notes_lab_results.csv`: 4,989 structured lab rows for the
  unified demo dataset.

### Changed

- **Bad rows are skipped and reported instead of raising** (breaking).
  - `Document.from_rows()` skips a row with a blank `text`,
    `patient_identifier` or `document_id`, an unparseable `date`, or a
    `document_id` repeated for the same patient. It returns a `DocumentList`,
    a plain list with a `.rejected` list of `DocumentRejection`s. Duplicate
    ids are now checked per patient, matching the FHIR identity.
  - `extract()`/`extract_all()` reject a document referencing an unseeded
    patient, organization or practitioner, a document with no organization,
    or a repeated `document_id`, rather than raising `ValueError`. It comes
    back as `IngestionOutcome(rejected=True)` and is counted in
    `documents_rejected`.
  - Mapping mistakes (unknown field, unmapped required field, missing column)
    still raise `ValueError`.
- `Document.date` also accepts an ISO datetime (`2024-01-15T09:30:00`,
  `2024-01-15 09:30:00+01:00`) and keeps its date part as written.
- `seed()` writes in transactions of at most 500 resources, so large patient
  lists no longer go to the FHIR server as one oversized request.
- `docs/notebooks/notes.csv` is now a unified demo dataset: 2,452 synthetic
  documents for 281 patients (cut-off 2026-06-30). It merges the original
  outpatient notes with the curated stays of `hospitalizations.csv` and adds
  100 hospital stays, 33 day cases, 25 ED attendances and outpatient
  work-ups. Merging re-keyed the original notes to avoid id collisions (`note-NNNN` + 1000; the
  8 notes on `V-001`–`V-005` moved to their own `V-<mrn>-<seq>` encounters),
  gave each practitioner a single id, corrected 11 stated ages, made patient
  names unique and removed 165 verbatim duplicate notes. Lab-report documents
  are replaced by structured lab rows.
- `docs/notebooks/hospitalizations.csv` gains 20 stays (a paediatric stay and
  19 pain-clinic, spine and maxillofacial stays), with their labs in
  `lab_results.csv`.

## [0.9.0] - 2026-09-18

### Added

- **Deterministic lab-results ingestion** — `LabResult`, `LabResult.from_rows`,
  `LabIngestionPipeline`, `LabIngestionOutcome` and `LabRejection`. A CSV of
  structured lab results becomes FHIR Observations with no LLM involved: the
  Prism API builds them by plain code (LOINC coding when the row carries a
  code, UCUM units, reference ranges, H/L/N interpretations, comparator and
  qualitative values, timestamps kept intact), so ingestion spends no gateway
  tokens. The pipeline validates every reference **fail-closed** against the
  FHIR server first — patients, encounters and practitioners must already
  exist, and rows referencing anything unknown are skipped and reported (with
  input row number, stage and reason) rather than created for; lookup *errors*
  abort the run instead. Persistence uses conditional creates on each row's
  `urn:cavell:lab-result` identifier **scoped to the patient** (accession
  numbers recycle across patients; a reused id creates a separate resource
  instead of silently matching another patient's), so re-running a feed is
  idempotent and the outcome reports matches as `skipped_existing`. Ingestion
  only creates: re-sending an existing `lab_result_id` never updates the
  stored Observation, so a corrected (amended) result needs a new id.
  `lab_result_id` is restricted to letters, digits and `. _ : / -` (it lands
  in a FHIR conditional-create query string); ambiguous numerics — grouping
  separators like `1,000` in values or reference bounds — are rejected
  per-row rather than guessed at; numbers and NaN from dataframe-shaped rows
  are normalized instead of failing the batch. Patients with more rows than
  the API's per-request cap are sent in chunks, `accepted` counts only what
  actually persisted, and lookup/transport failures surface as
  `FHIRConnectionError`. **Requires a Prism deployment exposing
  `POST /api/ingest/lab-results`** — against an older API the pipeline raises
  `CavellAPIError` naming the missing route.
- `CavellAPI.ingest_lab_results()` — the raw endpoint call, with the same
  429-retry contract as `extract_raw`.
- `FHIRClient.find_encounter_strict()` — the raising core of `find_encounter`:
  not-found returns `None`, lookup errors raise. `find_encounter` keeps its
  fail-open behaviour, unchanged.
- `FHIRClient.find_practitioner_by_identifier()` — deterministic identifier
  lookup (smallest id wins on duplicates, warned), so re-runs never flip
  performer attribution on server ordering.
- Demo notebook `docs/notebooks/lab_results_ingestion_demo.ipynb` and dataset
  `docs/notebooks/lab_results.csv` (251 synthetic rows layered onto the
  hospitalization cohort — run the hospitalization demo first).
- Documentation: a **CSV field reference** (`docs/csv-reference.md`) covering
  every column of both file types — what each one means, what it produces in
  FHIR, and the complete rule set for when a lab row is rejected — and a
  **lab results pipeline** page (`docs/labs.md`), which the feature previously
  had none of outside the changelog and the notebook.

### Changed

- Documentation now leads with CSV ingestion. The home page and README open
  with a complete CSV-to-FHIR example for notes and for lab results, and only
  then show the single-record form; the notes pipeline page starts from a CSV
  before the hand-built walkthrough; and the site navigation is grouped into
  Guides / Reference / Demos.

### Fixed

- A negative `Retry-After` header from a clock-skewed proxy no longer crashes
  the shared 429 retry loop (`time.sleep(-1)`); the wait is floored at zero.
  Pre-existing in `extract()`/`extract_raw()`, fixed in the shared retry path.

## [0.8.0] - 2026-09-15

### Changed

- **`Document.visit_id` is now `Document.encounter_id`, and it decides whether
  an Encounter exists** (breaking). The field keeps its position, so positional
  callers are unaffected; `Document.from_rows()` now expects the mapping key
  `encounter_id` (mapping `visit_id` raises with a pointer to the new name) and
  the CSV column itself can keep whatever name it has — the demo CSVs and
  notebooks now call it `encounter_id` too. The semantics changed
  with the name. Before, the extraction API decided per document whether a note
  described a visit, created a fresh Encounter each time it did, and merely
  stamped the visit identifier on it — so one hospital stay became several
  Encounters and a note without "visit words" got none, leaving its
  DocumentReference unlinked. Now a document with an `encounter_id` always has
  exactly one Encounter: the pipeline looks it up in FHIR first
  (`FHIRClient.find_encounter`, on the new `urn:cavell:encounter` identifier
  system, scoped to the patient) and passes it to the API inside `context`, so
  the API updates it in place — status, period and class follow the stay from
  admission note to discharge letter and the `id` never changes, so nothing
  already linked to it loses its reference. With no match the API creates it;
  every resource extracted from the document, the DocumentReference included,
  references it either way. A document without an `encounter_id` produces no
  Encounter at all.

  **Requires the matching Prism-side field.** The payload key is
  `encounter_identifier`; an API that predates it ignores the field silently
  and produces no Encounter. `CavellAPI.extract(visit_identifier=...)` raises
  `TypeError` naming the rename rather than sending a field the API rejects.

  The lookup always lands in `context`, never `future_context`, even for a
  backdated document: the API's out-of-order gate drops proposed updates whose
  id appears in `future_context`, and the Encounter is meant to be updated.
  Persisted Encounters from earlier releases carry `urn:cavell:visit` and are
  not matched, so an admission still in progress across the upgrade gets a new
  Encounter from its next document.

### Added

- `FHIRClient.find_encounter(patient_id, encounter_id)` — the patient-scoped
  lookup the pipeline runs before each extraction. Fails open (a warning and
  `None`, so the API creates the Encounter) and, should two resources ever
  carry the same identifier, keeps updating the one with the smallest id.
- `cavell_client.fhir.ENCOUNTER_IDENTIFIER_SYSTEM` (`urn:cavell:encounter`).

### Fixed

- **Observation dedup no longer keys on the unit.** A discharge letter restates
  the admission bloods without units ("WBC 16.4, CRP 212"), and the
  `(date, code, value)` signature used to carry the unit inside the value, so the
  restatement never matched the lab report's `16.4 x10^9/L` already on the
  server and persisted as a second Observation. The value is now the normalized
  number alone (`130`, `130.0` and `"130"` are one value as well), matching the
  extraction API's own signature. The same LOINC code, date and number in two
  different units is not a real case, so nothing legitimate collapses.

## [0.7.0] - 2026-08-31

### Fixed

- **Observation dedup repoints referrers instead of stranding them.**
  `deduplicate_observations` drops bundle entries whose (date, code, value)
  already exists on the server, but its reference cleanup only knew
  `DocumentReference.context.related` and `Encounter.reasonReference` — it
  predates TNM staging. Dropping a stage-group *member* left the group's
  `hasMember` pointing at a placeholder nothing satisfies, and HAPI rejected
  the whole transaction (`HAPI-0541: Unable to satisfy placeholder ID ...
  found in element named 'hasMember'`), failing the document. Every reference
  to a dropped duplicate — `hasMember`, `partOf`, `context.related`,
  `reasonReference`, any depth — is now repointed to the existing server
  observation (`Observation/{id}`), which also preserves links the old
  cleanup silently removed. A match without an `id` no longer causes a drop,
  since there would be nothing to repoint to.

## [0.6.0] - 2026-08-27

### Changed

- **A document's failure no longer skips the patient's remaining documents.**
  The cascade-skip existed to preserve chronology back when a backdated
  document could never be extracted; since 0.5.0 a re-ingested document that
  is older than the patient's newest persisted one takes the split-context
  path and is reconciled against everything recorded after it. So a failed
  document now gets its failed `IngestionOutcome` and the run moves on — a
  failed document persists nothing, so the record its followers extract
  against stays consistent. Re-ingest it later (a re-run with
  `skip_processed=True` picks it up automatically). Outcomes with
  `error="Skipped due to earlier failure: ..."` are no longer produced.
- **The deferred retry pass re-runs only the transiently failed documents
  themselves.** It used to re-run every failed document of an affected
  patient, because cascade-skipped followers needed a second chance; now the
  followers already ran. Deterministic failures are still never retried. Each
  patient's advanced watermark is published after the main pass, so a deferred
  re-run that is now older than what persisted after it is routed onto the
  split-context path instead of reading its successors as plain history.

## [0.5.1] - 2026-08-18

### Fixed

- **Documentation that still described reverse-chronological documents as
  refused.** 0.5.0 changed them to be extracted against split context, but the
  `IngestionOutcome.out_of_order` reference, the `extract()`/`extract_all()`
  docstrings, the `OutOfOrderDocumentError` deprecation note, the README and
  the notebook dataset table all still said such a document was dropped before
  extraction and came back as a failed outcome with nothing persisted and no
  tokens spent. Three in-page links pointed at a heading that no longer exists.
  No code changed.

  The correction worth reading: "How Updates Work" claimed a backdated document
  "cannot overwrite (and thus cannot un-validate) anything, because it is never
  extracted in the first place". It **is** extracted, and the bundle it produces
  can update a resource that a *newer* document created — which re-adds
  `unvalidated` to that resource. The client deliberately does not veto those
  updates: it sends `future_context` and the API's reconciliation decides what to
  merge, drop or create. The client-side update guard that would have dropped
  them is retained but disabled in `_process_single_document`.
- `IngestionOutcome.document_index` was documented as the position in the
  original input list. It is the position *after* `skip_processed` filtering and
  the `limit` truncation, and is batch-relative under `extract_all()`.
  `document_id` was still marked optional, having become required in 0.5.0.
- The notebook dataset table undercounted the held-back notes in
  `hospitalizations.csv` as 5 (3 backdated); there are 8 — 6 backdated for
  `MRN-20002` and 2 forward-dated for `MRN-20017`.

## [0.5.0] - 2026-08-18

### Added

- **Three more resource types are now sent as extraction context:
  `MedicationAdministration`, `NutritionOrder` and `FamilyMemberHistory`.** The
  extraction API has read the first two for months, with prompts and
  update-builders behind them, but nothing ever filled those slots — so their
  UPDATE branches were unreachable and every note re-created the resource. Most
  visibly, a diet order could not be *discontinued*: stopping one means updating
  the order that started it, and the extractor was never shown it.
  `FamilyMemberHistory` is new on the server side too; conditions are merged
  onto the relative already on record instead of adding another entry for the
  same father at every visit. **Requires the matching Prism-side context slot
  for `FamilyMemberHistory`**; the other two work against any current server.
  `NutritionOrder` and `FamilyMemberHistory` are searched by `patient` — R4
  defines no `subject` search parameter for either.
- **`FHIRClient.fetch_split_patient_context()`** returns `(past, future)` for a
  document being processed out of chronological order — the same context
  `fetch_patient_context()` builds, sorted by which side of the document's date
  each resource's provenance falls on. The Observation query is closed at the
  document's date rather than partitioned afterwards: a single newest-first
  search spends its whole 50-result cap on the newest observations, so for a
  backdated document every one of them would postdate it and the past half
  would come back empty. Observations dated *after* the document are not sent
  at all — the API matches on an exact `(date, code, value)` and a document
  only reports results at or before its own date, so a later one could never
  match anything it proposes.
- **`CavellAPI.extract()` and `.extract_raw()` take `future_context` and
  `out_of_order`.** Both are omitted from the payload when unset, so ordinary
  forward extraction sends exactly the payload it did before.

### Changed

- **The Observation context is now a 2-year window ending at the document's own
  date, capped at the 50 most recent within it** (previously: the 50 most
  recent overall, with no window). The window is anchored on the document
  rather than on today, so backfilling an archive of older notes still sees the
  observations around each one instead of an empty window two years behind the
  present. `FHIRClient.fetch_patient_context()` takes a new optional
  `reference_date`; the ingestion pipeline passes each document's date
  automatically.
- **`ResearchStudy` context is no longer filtered to `status=active`.** Only
  `entered-in-error` and `withdrawn` are dropped now. A study the patient
  joined two years ago is still the study a new note names, but its status
  moves on to `completed` or `closed-to-accrual` — and the active-only filter
  removed it from the context exactly then, so the extractor, which matches
  studies by title and embedding similarity, re-created it under a fresh id.
  `search_research_studies()` takes `exclude_statuses` in place of `status`
  (breaking for direct callers of that method; the pipeline is unaffected).
- **`Document.document_id` is now required** (breaking). It is keyword-only, so
  the positional arguments around it are unchanged, and omitting it raises
  `TypeError` at construction. Everything that makes ingestion safe to re-run
  keys on it: the `skip_processed` resume filter, the chronology watermark
  (read off persisted document identifiers), and failure reporting. A document
  without one was silently re-extracted and re-persisted on every run,
  invisible to the chronology guard, and reported only by a batch-relative
  `doc[N]` index. `Document.from_rows()` now requires a `document_id` column,
  and a blank value in that column raises instead of becoming `None`.
- **The document date is now sent as its own `document_date` payload field**
  (breaking), as an ISO `YYYY-MM-DD` string, instead of being prepended to
  `meta` as the prose line `Document date: 2024-01-15`. `meta` now carries only
  what it is for — your supplementary context plus the injected attending
  practitioner — and is omitted from the payload entirely when both are absent.
  `CavellAPI.extract()` and `.extract_raw()` take a new optional
  `document_date` argument, keyword-compatible with existing calls.

  **Requires the matching Prism-side field.** Until the server reads
  `document_date`, the extraction model no longer receives the document date
  at all, since it is no longer in `meta`.
- **`extract()` and `extract_all()` check that they were handed `Document`
  objects.** Passing anything else — a raw CSV row dict is the usual slip —
  now raises `TypeError` naming the offending positions, instead of an
  `AttributeError` from inside a worker thread partway through a run. The
  check runs over the whole list before the API pre-flight, so a bad item
  costs not even one request. Field contents are unchanged and still validated
  in one place, by `Document` itself.

- **Reverse-chronological documents are now extracted against split context
  instead of aborting the run** (breaking). A single backdated document for one
  patient used to raise `OutOfOrderDocumentError` before anything was
  extracted, throwing away every other patient's valid work. Such a document is
  now extracted, but is shown the record **as it stood on its own date** —
  `context` holds only what was already known then, everything newer travels
  separately as `future_context`, and `out_of_order: true` tells the API which
  it is looking at. Resources are sorted between the two by **provenance**: the
  newest already-processed document that created or updated each one, read from
  that document's `DocumentReference.context.related`. What matters is when a
  fact entered the record, not when it happened — a Condition recorded last
  year with a 1998 onset is still knowledge the older note's author could not
  have had.

  **Requires the matching Prism-side fields.** A server that predates them
  ignores unknown fields silently, which would leave a backdated document
  extracting against past-only context with nothing to reconcile against.
- **`extract()` and `extract_all()` no longer raise `OutOfOrderDocumentError`**
  (breaking). Replace `except OutOfOrderDocumentError` with a filter on
  `outcome.out_of_order`, which now marks *how* a document was processed rather
  than that it was rejected — it pairs with `success=True` on a normal run. A
  repeated call is also idempotent now: previously the second run of a mixed
  batch raised once its valid documents had been processed and filtered.
- `extract_all()` no longer runs a whole-dataset chronology check before the
  first batch. It existed so a late violation could not surface after earlier
  batches had spent; nothing aborts anymore, and dropping it saves one FHIR
  watermark query per patient per run. Global date-sorting is still worth it —
  an in-order document skips the provenance and future-Observation queries the
  split needs.
- **`ResearchStudy` context is capped at 200 studies.** The registry is global,
  fetched for every patient, and grows without limit. It is deliberately *not*
  date-filtered and never split: a study carries no clinical date to filter on
  (the API writes only identifier, status, title and arms), `meta.lastUpdated`
  records when the row was written rather than when the trial became known — a
  backfill stamps every study with today — and a study the extractor cannot see
  is one it re-creates under a fresh id, which is wrong for every patient on the
  server. `search_research_studies()` takes a new `max_results`.

### Deprecated

- **`OutOfOrderDocumentError`** is no longer raised anywhere. It remains
  exported so existing `except` clauses keep importing, and will be removed in
  a future release. `OutOfOrderDocument` is unaffected.

## [0.4.0] - 2026-08-10

### Added

- **`CavellAPI.extract_raw()`** returns the extraction response body verbatim,
  with the same arguments, 429-retry behaviour and error contract as
  `extract()`, which is now a typed view over it. The tuple `extract()` returns
  could only carry `(bundle, count, usage)`, so three documented response fields
  were discarded before any caller could see them.
- **`ExtractResult.extraction_status`** and **`.failed_extractors`**, plus an
  `is_partial` property. Prism returns `extraction_status: "partial"` when an
  extractor fails after its retries; the bundle is still valid, just missing
  whatever that extractor would have found. Callers previously could not tell
  that apart from a note that genuinely had nothing to extract — which matters
  for anything measuring recall, and for deciding whether a document is worth
  re-running.
- **`UsageStats.breakdown`** carries the API's per-stage, then per-agent token
  and cost attribution (`pre_extraction`/`extraction`/`coding` → each
  extractor). Kept as a plain dict rather than nested `UsageStats` so a new
  stage or extractor reaches callers without a client release.

## [0.3.0] - 2026-07-31

### Added

- **Duplicate-content check**: `extract_all()` drops documents repeating an
  earlier one's content verbatim — same `patient_identifier`, same `date`,
  byte-identical `text`. Source exports often carry a note twice under
  different `document_id` values (multi-feed merges, amended-note
  re-exports); the resume-skip keys on `document_id`, so each copy looked
  like a new document and produced its own Encounter, DocumentReference and
  clinical resources for one real event. The first occurrence in the
  caller's order wins, dropped documents get no `IngestionOutcome`, and the
  count is logged at WARNING. The same text on two different dates is
  copy-forward documentation of two real encounters and is kept. Pass
  `dedupe_content=False` to process the list exactly as given. The check
  lives in `extract_all()` rather than `extract()` because only the pass
  that sees the whole dataset can catch a duplicate pair split across two
  batches.

## [0.2.0] - 2026-07-31

First public release, targeting the Prism API. The package is published as
**`cavell-prism-client`**; the import name stays `cavell_client`.

### Breaking

- **Bearer auth replaces HTTP Basic.** `CavellAPI(base_url, api_key)` and
  `CavellClient(api_url, api_key, fhir_base_url, ...)` take an LLM Gateway
  key sent as `Authorization: Bearer <key>` on every request. Passing the
  removed `username=`/`password=` keyword arguments raises a `TypeError`
  with migration guidance. Positional callers of the old signature fail at
  FHIR-client construction — switch to keyword arguments.
- **Base URLs moved** to `https://{qa,stg,prd}.prism.cavell.app/api`. A bare
  host without a path gets `/api` appended automatically.
- **`CavellClient(...)` now validates both endpoints at construction**, so a
  misconfiguration raises there instead of deep inside `seed()`/`extract()`,
  and the exception type says which half is wrong: `GET /key/info`
  pre-flights the LLM Gateway key without spending tokens
  (`CavellAuthError` / `CavellGatewayUnavailableError` / `CavellAPIError`),
  then `GET /metadata` checks the FHIR server (`FHIRAuthError` /
  `FHIRConnectionError`). Calling `check_connection()` afterwards is no
  longer necessary; constructing a client now requires network access to
  both. `extract()` still pre-flights the key once per run.
- **`FHIRConnectionError`** — FHIR failures surface as a library exception
  instead of a raw `httpx.HTTPStatusError`/`ConnectError` escaping from
  `check_connection()`.
- **Run-global failures raise.** A 401 (`CavellAuthError`) or a 503 that
  survives in-place retries (`CavellGatewayUnavailableError`) aborts
  `IngestionPipeline.extract()` with an exception instead of producing
  per-document failure outcomes. Re-running with `skip_processed=True`
  (the default) resumes safely.
- **`extract(batch_size=...)` is now `extract(limit=...)`.** The old name
  implied chunking it never did: it caps a single pass, and the documents
  past the cap were left unprocessed. Passing `batch_size=` to `extract()`
  raises `TypeError` with migration guidance rather than being silently
  ignored — silently ignoring it would extract every document passed.
  Use `extract_all()` to process a whole dataset in chunks. `limit` must
  be `>= 1` if set.

### Added

- `CavellAuthError` (401) and `CavellGatewayUnavailableError` (503), both
  subclassing `CavellAPIError`.
- `Retry-After` is honored in the 429 retry loop (capped at 300s).
- **Chronology check**: documents older than the patient's newest
  already-persisted document are **refused**. `extract()` and `extract_all()`
  raise `OutOfOrderDocumentError` before anything in the call is extracted,
  so no tokens are spent and nothing is persisted — including the in-order
  documents in the same call. `OutOfOrderDocumentError.violations` lists every
  offender as an `OutOfOrderDocument` (`patient_identifier`, `document_id`,
  `document_index`, `date`, `watermark`). Equal dates are not violations
  (dates are day-resolution), already-processed documents are filtered out
  before the check, and the check fails open per patient if the watermark
  query errors.

  Extraction is context-aware: each note is read against the patient's
  *current* resources with no date filtering, so an older note would be
  interpreted against a clinical picture from its own future. Refusing is the
  conservative position while that is true.

  This supersedes an earlier design in which the older document was extracted
  anyway behind an **update guard** that dropped updates to resources sourced
  from newer documents. That code is retained but disabled
  (`_apply_update_guard` and the commented-out block in
  `_process_single_document`, plus one skipped test) in case the policy is
  revisited.
- `mark_validated(resource_type, id)` removes the Prism `unvalidated` meta
  tag via FHIR `$meta-delete`; `list_unvalidated_resources(patient, type)`
  lists the clinician review queue.
- `list_processed_document_ids(patient_id=...)` for patient-scoped resume.
- **Active CarePlans are sent as extraction context**, activating the
  server's plan versioning: continuing plans are updated/ended instead of
  re-created on every note (previously ~10 duplicate plans per patient).
- Local dev tooling: `scripts/start_fhir.sh [--fresh]` and
  `scripts/fhir_summary.py`; ruff security (S) rules; hardened pre-commit
  (detect-secrets, uv-lock, lockfile-pinned ruff/ty).
- The `notebook` extra now declares version floors —
  `pip install "cavell-prism-client[notebook]"` pulls `notebook>=7.6.1`,
  `tqdm>=4.70.0`, and `ipywidgets>=8.0` (the demo notebooks need the
  ipywidgets 8 progress-bar API).
- Python 3.14 is tested in CI and declared in the classifiers.
- **`IngestionPipeline.extract_all(documents, batch_size=N)`** — processes a
  whole dataset, which `extract()` never did. Sorts every document by
  ascending date across the **entire** dataset before splitting it into
  batches, so each patient's documents are extracted oldest-first even when
  they span batches. Batching an unsorted list splits it by input order,
  which lets a later batch carry documents older than what an earlier batch
  persisted; those trip the chronology guard and lose their updates.
  Batches are cut by index, so the walk always terminates and works with
  `skip_processed=False` and with documents that have no `document_id`. All
  documents are validated before the first batch spends, which is also the
  only way `document_id` uniqueness is enforced across batch boundaries. An
  optional `on_batch` callback reports progress as each batch finishes.

### Changed

- `skip_processed` queries `DocumentReference`s per patient instead of
  scanning the whole server.
- Outbound extraction context is deflated: server bookkeeping (`meta`) and
  generated narrative (`text`) are stripped from context resources.
- Version is single-sourced from `cavell_client.__version__` (hatch dynamic
  versioning).

### Migration

```python
# before (0.1.x)
client = CavellClient(
    api_url="https://<old-deployment-url>/api",
    username="user",
    password="pass",
    fhir_base_url="http://localhost:8090",
)

# after (0.2.0)
client = CavellClient(
    api_url="https://prd.prism.cavell.app/api",
    api_key="<your LLM Gateway key>",
    fhir_base_url="http://localhost:8090",
)
```

Gateway keys are issued by the Cavell LLM Gateway, not Cavell accounts —
contact your Cavell representative if you don't have one.

Batched extraction moves to `extract_all()`:

```python
# before (0.1.x) — processed only the first 500 documents; the rest needed
# further extract() calls, and batch membership followed input order
for outcome in pipeline.extract(documents, batch_size=500):
    ...

# after (0.2.0) — processes every document, globally date-ordered
for outcome in pipeline.extract_all(documents, batch_size=500):
    ...

# to cap a single pass instead (e.g. a sanity check before a full run)
for outcome in pipeline.extract(documents, limit=10):
    ...
```

## [0.1.0]

Internal release: ingestion pipeline (seed → extract → persist), CSV
helpers, practitioner matching, observation deduplication, transient-failure
retries with a deferred pass.
