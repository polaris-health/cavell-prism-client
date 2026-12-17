# CSV Field Reference

Both pipelines start from a table: a CSV of clinical notes, or a CSV of lab
results. This page is the reference for what each column means, what it
produces in FHIR, and which rules decide whether a row is accepted.

You do not have to rename anything in your export. You map your column headers
to SDK field names once, and the mapping is validated before a single object is
built.

## How a CSV becomes objects

`Patient`, `Practitioner`, `Document` and `LabResult` each have a
`from_rows()` classmethod with the same shape (an `Organization` is a two-field
literal you pass directly):

```python
Document.from_rows(rows, columns={...}, **defaults)
```

| Argument | What it is |
|----------|------------|
| `rows` | A list of dicts — `csv.DictReader`, `df.to_dict("records")`, [`DatabaseSource.rows()`](database.md), or parsed JSON |
| `columns` | Maps **SDK field name → your column header**. The left side is fixed by the SDK; the right side is whatever your export calls it |
| `**defaults` | Literal values applied to every row — for constants your file does not carry (`organization_identifier="CGH-001"`, `status="preliminary"`) |

```python
documents = Document.from_rows(
    rows,
    columns={
        "text": "note_text",  # SDK field  ←  your header
        "patient_identifier": "mrn",
        "date": "service_date",
        "document_id": "note_id",
    },
    organization_identifier="CGH-001",  # same value on every document
)
```

Set a column to `None` to disable an optional field your export does not have:
`columns={..., "encounter_id": None}`. `Document` and `LabResult` raise rather than let you disable a
required field that way.

The *mapping* is validated upfront — unknown SDK field names, headers that are
not in the data, and missing required keys all raise `ValueError` before any
object is built, so a typo costs you nothing but the error message. Problems
with individual *rows* never raise: the row is skipped and reported, and every
other row goes ahead (see below).

!!! tip "The same columns work straight from a database"
    A database table or query with these columns can be extracted without
    exporting it first — see [Extracting from a database](database.md).

---

## Clinical notes CSV

One row per note. The same file usually feeds three object types: patients and
practitioners are deduplicated by identifier (first occurrence wins), documents
are one per row.

### The smallest file that works

```csv
note_id,patient_id,note_date,note_text
note-0001,MRN-12345,2024-01-15,"Patient presents with a persistent cough..."
note-0002,MRN-12345,2024-04-15,"Follow-up: symptoms resolved on amoxicillin..."
```

```python
patients = Patient.from_rows(
    rows, columns={"identifier": "patient_id"}, managing_organization="CGH-001"
)
documents = Document.from_rows(
    rows,
    columns={
        "text": "note_text",
        "patient_identifier": "patient_id",
        "date": "note_date",
        "document_id": "note_id",
    },
)
```

Everything else is optional and makes the extraction better.

### Document columns

The `Document` is the unit of extraction — one note in, FHIR resources out.

| SDK field | Required | Format | What it does |
|-----------|----------|--------|--------------|
| `text` | Yes | Free text | The clinical narrative the model reads. Warns below 20 characters |
| `patient_identifier` | Yes | Your MRN | Matched against every identifier of the patients in FHIR, whatever the system ([details](ingestion.md#patients-with-several-identifiers)); the patient must already exist — seeded in this run or an earlier one |
| `date` | Yes | `YYYY-MM-DD`, an ISO datetime (`2024-01-15T09:30:00`, `2024-01-15 09:30:00+01:00` — the date part is kept as written), or `datetime.date` | **The document's own date.** Drives chronological ordering, is sent to the API as `document_date`, and is what every relative expression in the text ("two days ago", "since last winter") is resolved against |
| `document_id` | Yes | Your note id, unique across the feed | The idempotency key. The resume filter (`skip_processed`), the chronology watermark, and failure reporting all key on it. Stamped onto the DocumentReference |
| `encounter_id` | No | Your visit id | Ties the note to a hospital stay. The SDK looks the Encounter up (`urn:cavell:encounter`); the API creates it on the first note and **updates it in place** on later ones, and links every resource extracted from the note to it. Omit for standalone notes — then no Encounter is created |
| `practitioner_identifier` | No | Your staff id | Resolved to a FHIR id and the practitioner's name is injected into the model's context, which sharply improves author matching |
| `organization_identifier` | No | Your facility code | Falls back to the pipeline's `default_organization` |
| `meta` | No | Short free text | Extra context for the model — department, ward, note type. **Do not put the date or the author here**; both have their own fields |

`meta` can also be mapped as a dict of label → column, which is usually what you
want from a CSV: `columns={..., "meta": {"Department": "department", "Ward":
"ward"}}` renders `"Department: Cardiology\nWard: 4B"` for each row, skipping
labels whose cell is empty.

!!! warning "Bad rows are skipped and reported, not raised"
    `Document.from_rows()` skips a row whose `text`, `patient_identifier` or
    `document_id` is blank or whose `date` is not an ISO date/datetime, and a
    row that repeats an earlier row's `document_id` **for the same patient**
    (the first one is kept). Each skipped row is logged at WARNING and listed,
    with its 0-based position and the reason, in the returned list's
    `.rejected` attribute; `extract_all()` reports them again in its
    end-of-run summary. One bad row never stops the others — the lab pipeline
    follows the same rule (see [rejection rules](#when-a-lab-row-is-rejected)).

    ```python
    documents = Document.from_rows(rows, columns={...})
    for r in documents.rejected:
        print(f"row {r.index}: {r.document_id} — {r.reason}")
    # row 17: note-0018 — Document.text must not be empty
    ```

    At extraction time, a document whose patient, organization or practitioner
    was never seeded is likewise rejected (`category="reference"`), not raised.

### Patient, Practitioner and Organization columns

These come from the same CSV, deduplicated by identifier. Rows with a blank
identifier are skipped.

| Object | SDK field | Required | What it does |
|--------|-----------|----------|--------------|
| `Patient` | `identifier` | Yes | Your MRN — the key every document and lab row references |
| | `name` | No | Patient name |
| | `birth_date` | No | ISO date |
| | `gender` | No | FHIR gender code |
| | `managing_organization` | No | Must match a seeded organization |
| | `general_practitioners` | No | Practitioner identifier(s); a single string is normalized to a list |
| `Practitioner` | `identifier` | Yes | Your staff id |
| | `name` | Yes* | Virtual column: splits `"Jane Smith"` into given + family |
| | `given_name` / `family_name` | Yes* | Use these *or* `name`, never both |
| | `organization_identifier` | Yes | Must match a seeded organization |
| | `specialty` | No | Written to `PractitionerRole.specialty` |
| `Organization` | `identifier` | Yes | Your facility code |
| | `name` | Yes | Display name |

Organizations are usually a short literal list rather than a CSV column.

### Order matters, and the SDK handles it

Notes are extracted per patient in date order, because each extraction is shown
what is already in the record. Hand the whole file to
[`extract_all()`](ingestion.md#extract_all-the-whole-dataset) and it sorts
globally by `date` before batching. A note that predates one already extracted
is not rejected — it is extracted against
[split context](ingestion.md#out-of-order-documents-get-split-context) instead.

---

## Lab results CSV

One row per result. No LLM is involved: the row is mapped to a FHIR Observation
deterministically, so there is no token cost and the same file always produces
the same resources.

### The smallest file that works

```csv
lab_result_id,patient_id,test_name,value,collected_datetime
LAB-0001,MRN-20001,C-reactive protein,212,2024-03-14
LAB-0002,MRN-20001,Haemoglobin,11.2,2024-03-14
```

```python
results = LabResult.from_rows(
    rows,
    columns={
        "lab_result_id": "lab_result_id",
        "patient_identifier": "patient_id",
        "test_name": "test_name",
        "value": "value",
        "collected_datetime": "collected_datetime",
    },
)
```

Add `loinc_code`, `unit` and reference bounds and the same row becomes a coded,
quantified, interpreted Observation.

### Lab columns

| SDK field | Required | Format | What it does |
|-----------|----------|--------|--------------|
| `lab_result_id` | Yes | Starts with a letter or digit, then letters, digits and `. _ : / -`, max 200 chars | **The idempotency key** — typically your LIS accession number. Becomes the Observation's `urn:cavell:lab-result` identifier and drives the conditional create, so re-running a feed matches instead of duplicating. See [Identity and re-runs](#identity-and-re-runs) |
| `patient_identifier` | Yes | Your MRN | Must already exist in FHIR, under any identifier system ([details](ingestion.md#patients-with-several-identifiers)). The pipeline never creates patients |
| `test_name` | Yes | Free text | The analyte name. Always becomes `code.text`; with a `loinc_code` it is also the coding's display when the code is not in the local LOINC terminology |
| `value` | Yes | Number, comparator, or text | See [Values](#values-numeric-comparator-qualitative) |
| `collected_datetime` | Yes | `YYYY-MM-DD` or ISO datetime **with an offset** | When the specimen was drawn → `effectiveDateTime`. See [Datetimes](#datetimes-and-timezones) |
| `loinc_code` | No | LOINC code | Adds a real LOINC coding with the official display. Omit and the code is text-only |
| `unit` | No | UCUM-style unit | `mmol/L`, `10*9/L`, `g/dL`. Recognized units get a UCUM code; unrecognized ones keep the text you gave without claiming a coding system |
| `reference_low` | No | Number, a lower limit such as `>60`, or text | Lower bound of the normal range. See [Reference ranges](#reference-ranges-and-interpretation) |
| `reference_high` | No | Number, an upper limit such as `<5`, or text | Upper bound |
| `encounter_id` | No | Your visit id | Links the result to a stay. **If given it must resolve for that patient or the row is rejected**; if blank the Observation simply has no encounter — which is exactly right for an outpatient or GP draw |
| `practitioner_id` | No | Your staff id | The performer. Same rule: given means it must resolve |
| `status` | No | `preliminary`, `final`, `amended`, `cancelled` | Defaults to `final` |

How numbers are written is set once for the whole feed, not per row: pass
`decimal_separator=","` (or `"."`) to `LabResult.from_rows` or
`ingest_from_database`. See [Decimal separators](#decimal-separators).

### What the row becomes

| CSV | FHIR element |
|-----|--------------|
| `lab_result_id` | `identifier[0]` — system `urn:cavell:lab-result` |
| `test_name` + `loinc_code` | `code` — LOINC coding plus `text`, or text-only |
| `value` + `unit` | `valueQuantity` (numeric), or `valueString` for a qualitative value — where the unit is dropped |
| `reference_low` / `reference_high` | `referenceRange[0]` — `low` / `high` for numbers; `text` for a text range such as `Negatief` |
| derived | `interpretation` — `H`, `L` or `N`; omitted with no bound, a comparator, or a qualitative value |
| `collected_datetime` | `effectiveDateTime` |
| `patient_identifier` | `subject` |
| `encounter_id` | `encounter` (omitted when blank) |
| `practitioner_id` | `performer[0]` (omitted when blank) |
| always | `category` = `laboratory`, `status`, and a `meta` tag naming the Prism version |

Lab Observations carry **no `unvalidated` tag**. A structured feed is already a
source of truth — there is nothing for a clinician to review, unlike an
LLM-extracted resource.

### Values: numeric, comparator, qualitative

A lab feed is not all numbers, and the SDK does not pretend otherwise.

| Value | Result |
|-------|--------|
| `212`, `11.2`, `-0.3` | `valueQuantity` with the unit |
| `<5`, `>=60`, `<= 0.01` | `valueQuantity` with a `comparator` — and **no interpretation**, since "below the assay floor" cannot be scored against a range |
| `≤5`, `≥60`, `=<5`, `=>60`, `< =5` | The same: these spellings are read as `<=` and `>=` |
| `6,4` | Read as `6.4`. Without a [`decimal_separator`](#decimal-separators), a comma is a decimal separator only when it cannot be a grouping one |
| `No growth after 5 days`, `++`, `E. coli >10^5 CFU/mL` | `valueString`, verbatim. A qualitative result is a legitimate result, not a parse failure — unit, reference range and interpretation are skipped |
| `5.2 H`, `< 5.0 mmol/L` | `valueString`, verbatim, with a [warning](#warnings-stored-but-not-as-given): a number followed by a flag or unit is not a plain number. Put the unit and flag in their own columns |
| `150,000`, `0,014` | **Rejected as ambiguous** unless you declare a [`decimal_separator`](#decimal-separators). Digit grouping is never guessed at: `150,000` could be 150.0 or 150000, and reading it wrong is worse than refusing it |
| `1 500` | **Rejected**: a space is never read as digit grouping, with or without a `decimal_separator` |
| blank, or a `NaN` from a dataframe | **Rejected** — a row with no value has nothing to record |

### Units and UCUM

Common spellings are recognized case-insensitively and mapped to a UCUM code:
`mmol/L`, `umol/L`, `ng/L`, `kPa`, `U/L`, `mm/h` and `10*9/L` all resolve, and so
does `x10^9/L` — it lands on the same `10*9/L` code. An unrecognized unit is not
an error: your text is kept as the display (normalized only for superscripts and
stray digit commas) and no UCUM coding is claimed for it, so no downstream
consumer is misled into converting a unit the server never actually identified.

### Reference ranges and interpretation

Supply either bound, both, or neither. When the value is numeric and at least
one bound is present, `interpretation` is derived: `H` above the high bound,
`L` below the low bound, `N` otherwise. Numeric bounds on a text value are
not stored (there is nothing to compare them with), with a
[warning](#warnings-stored-but-not-as-given); a text range is stored for text
and numeric values alike. The rules below apply whatever the value: a bound
that breaks them rejects the row.

Each field holds one bound: a number, a limit on its own side, or text.

| `reference_low` | `reference_high` | Result |
|-----------------|------------------|--------|
| `3.5` | `5.1` | Range 3.5–5.1 |
| `>60`, `>=60`, `≥60` | | Lower bound 60: the symbol is dropped, the number kept |
| | `<5`, `<=5`, `≤5` | Upper bound 5 |
| `<5` | | **Rejected**: an upper limit belongs in `reference_high` |
| | `>60` | **Rejected**: a lower limit belongs in `reference_low` |
| `Negatief`, `3.5-5.1`, `see report` | | Text range: stored verbatim as `referenceRange.text`, for numeric and text results alike. No interpretation |
| `Negatief` | `neg` (or any number) | **Rejected**: text is accepted in only one of the two fields, with the other left empty |
| `1,000`, `1.234,5` | | **Rejected as ambiguous**, like a value — unless you declare a [`decimal_separator`](#decimal-separators) |

A range in one field (`3.5-5.1`) is text, not split: give the low and high in
their own fields to get a numeric range and an interpretation. A limit is
stored as an inclusive bound, because that is what FHIR's `referenceRange`
holds: with `<5`, a result of exactly 5 is interpreted `N`.

Text ranges require a Prism deployment that supports them. An older one
stores the result without the text range and the SDK logs a
[warning](#warnings-stored-but-not-as-given) for each such row; nothing is
rejected.

### Decimal separators

By default the SDK reads a period as the decimal separator and refuses to
guess at anything ambiguous: `6,4` is clearly 6.4, but `0,014` could be 0.014
or 14, and `1,000` 1.0 or 1000. If your export writes numbers one fixed way,
say so once and those values are read instead of rejected:

```python
results = LabResult.from_rows(rows, columns, decimal_separator=",")
# or, for a table: pipeline.ingest_from_database(source, decimal_separator=",")
```

| `decimal_separator` | Decimal | Thousands | Read as |
|---------------------|---------|-----------|---------|
| not given | `.` (and `,` with 1–2 decimals) | none | `6,4` → 6.4; `0,014` and `1,000` rejected |
| `","` | `,` | `.` | `0,014` → 0.014, `1.234,5` → 1234.5, `1,000` → 1.0 |
| `"."` | `.` | `,` | `150,000` → 150000, `1,234.5` → 1234.5 |

It applies to `value`, `reference_low` and `reference_high`, comparators
included (`<0,5` → `<0.5`). A number that does not fit the declared format —
`3.5` or `0.014` with `","` — rejects the row rather than being read the
other way (`0.014` is never fourteen).
Numbers your rows already carry as numbers (a float from a dataframe, a
database `NUMERIC` column) are not text and are used as they are.

### Datetimes and timezones

`collected_datetime` accepts exactly two shapes:

- `2024-03-14` — a date, when the time is not meaningful or not exported
- `2024-03-14T21:40:00+01:00` — a full ISO datetime **with a timezone offset**
  (`Z` is fine too). Seconds are required and fractional seconds are allowed, so
  `2024-03-14T21:40+01:00` is rejected but `...T21:40:00.123+01:00` is not

A time without an offset is rejected. This is FHIR's rule, not ours: a
`dateTime` carrying a time must carry a zone, and there is no safe default to
invent. It also matters clinically — a serial troponin drawn at 08:00, 09:00
and 11:00 is three distinct results, and the offset is what keeps them ordered
across a daylight-saving boundary.

### Identity and re-runs

`lab_result_id` must be unique across the rows of a single `ingest()` call — a
repeat is rejected rather than sent, whichever patients the two rows belong to.
On the server it identifies the Observation scoped to its patient, which is what
makes ingestion idempotent: every bundle entry is a conditional create matched on
that identifier, so re-sending a file after a partial run creates nothing new and
reports the rest as `skipped_existing`.

!!! note "Ingestion only creates — it never updates"
    Re-sending an existing `lab_result_id` with a different value leaves the
    stored Observation untouched. An amended result therefore needs a **new
    id** (`LAB-0001.A`, or your LIS's amendment accession) so it lands as its
    own Observation with `status="amended"`.

---

## When a lab row is rejected

One bad row never sinks the batch. Bad rows are skipped, everything else is
ingested, and each skipped row is reported with its **0-based position in the
list you passed**, its id, and a reason. Rejections do not make a run
unsuccessful — they are the designed outcome.

Rows are checked in three stages, and a row is reported against the first one
that catches it.

### Stage `validation` — content checks, before any network

| Rejected when | Example |
|---------------|---------|
| A required field is blank after normalization | Empty `value`; a pandas `NaN`; a missing MRN |
| `lab_result_id` does not start with a letter or digit, uses characters outside letters, digits and `. _ : / -`, or exceeds 200 characters | `LAB 1&2` — the id lands in a FHIR query string, where `&` and <code>&#124;</code> would change the query's meaning |
| `reference_low` / `reference_high` holds an ambiguous number (no `decimal_separator`) | `1,000`, `<1,000`, `1.234,5` |
| A limit is in the wrong field | `<5` in `reference_low`, `>60` in `reference_high` |
| Text in one reference field and anything in the other | `Negatief` and `neg`; `see report` and `5.1` |
| A number does not fit the declared `decimal_separator` | `3.5` with `","`; `6,4` with `"."` |
| `status` is not one of `preliminary`, `final`, `amended`, `cancelled` | `final ` is fine (trimmed); `Final` and `verified` are not |
| Two rows in the same call share a `lab_result_id` | First occurrence is kept, the rest are rejected |

### Stage `reference` — fail-closed lookups against your FHIR server

Nothing is created for a reference that does not resolve.

| Rejected when | Scope |
|---------------|-------|
| The patient is not in FHIR | **All** of that patient's rows |
| `encounter_id` is given but does not resolve for that patient | Only the rows carrying it |
| `practitioner_id` is given but does not resolve | Only the rows carrying it |

A blank `encounter_id` or `practitioner_id` is not a rejection — the Observation
is simply written without that reference.

!!! danger "Not found rejects a row; a lookup *failure* aborts the run"
    If the FHIR server returns a 500 or the connection drops, that is
    infrastructure trouble rather than bad data, and guessing would be wrong.
    The run raises `FHIRConnectionError` and stops. Because persistence is
    idempotent, fix the infrastructure and re-ingest the same file — what
    already landed comes back as `skipped_existing`.

### Stage `server` — the API's own row checks

| Rejected when | Example |
|---------------|---------|
| `collected_datetime` is malformed, offset-less, or an impossible date | `2024-03-14 21:40`, `2024-02-30` |
| `value` is numerically ambiguous | `150,000` |
| A reference id is not a well-formed FHIR id | Only reachable when calling the API directly |

### Never rejected

- A missing `loinc_code` → text-only code
- An unrecognized `unit` → the text is kept, no UCUM coding claimed
- A missing reference range → no interpretation
- A text reference bound (`Negatief`) in one field, the other empty → `referenceRange.text`
- A qualitative `value` → `valueString`, unless it is only digits and
  separators (see [Values](#values-numeric-comparator-qualitative))
- A re-submitted `lab_result_id` → counted as `skipped_existing`

### Reading the report

```python
outcome = LabIngestionPipeline(client).ingest(results)

print(outcome)
# 244/251 rows accepted (244 created, 0 already present), 7 rejected

for r in outcome.rejected:
    rid = r.lab_result_id or "(no id)"
    print(f"row {r.index:>4}  {rid:<12} [{r.stage}] {r.reason}")
# row  244  LAB-0245     [reference] unknown patient 'MRN-99999'
# row  246  LAB-0247     [reference] unknown encounter 'V-999' for patient 'MRN-20001'
# row  249  LAB-0250     [validation] value must be non-empty
# row  250  LAB-0251     [server] collected_datetime must be YYYY-MM-DD or a full
#                        ISO datetime with a timezone offset: '2024-12-03T08:00:00'
```

Rejections from all three stages arrive in one list, sorted by input position,
so a report can be written straight back against the source file — the `index`
is the row you gave, never an internal one.

One failure mode is neither accepted nor rejected: if a FHIR transaction itself
fails, its rows appear in that bundle's `PersistResult.errors` and
`outcome.success` is `False`. `accepted` only ever counts rows that actually
landed.

### Warnings: stored, but not as given

Some rows are accepted but lose part of what they carried. These are logged at
WARNING on the `cavell_client.labs` logger, grouped by kind: one line saying
what happened and what to do, then the first five rows (id, patient, row
number and the values in question), then a count of the rest.

| Warning | Example row | What is stored |
|---------|-------------|----------------|
| The value is not a plain number | `5.2 H`, `< 5.0 mmol/L` | The value as text, without unit, range or interpretation |
| The value is text, so its unit is not stored | `Negative` with unit `IU/mL` | The value as text |
| The value is text, so its reference range is not stored | `Positive` with range 0–5 | The value as text |
| The Prism deployment stores only numeric reference ranges | `Negatief` as `reference_low`, against a deployment without text-range support | The result, without its text range |

```
WARNING cavell_client.labs: 2 lab result(s): the value is not a plain number, so it is stored as text (valueString) without unit, reference range or H/L interpretation. If it is a measurement, put only the number in value — optionally with <, <=, > or >= — and the unit or flag in their own columns
WARNING cavell_client.labs:   lab_result LAB-0412 patient=MRN-20003 row=411: value '5.2 H'
WARNING cavell_client.labs:   lab_result LAB-0977 patient=MRN-20010 row=976: value '< 5.0 mmol/L'
```

A warning never rejects a row and is not given for a row that is rejected
later or whose bundle your FHIR server refuses — those are reported as such. Rows already stored are not re-sent, so fix the source before the first
run if you want the value stored differently.

---

## Where to go next

- [Clinical notes pipeline](ingestion.md) — seeding, ordering, updates, error handling
- [Lab results pipeline](labs.md) — the full lab walkthrough and return types
- [Demo datasets](notebooks/README.md) — real CSVs you can run end to end
