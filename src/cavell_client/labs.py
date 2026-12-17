"""Deterministic lab-results ingestion.

Structured lab rows (CSV/LIS exports) become FHIR Observations without an
LLM: the pipeline validates every reference against the FHIR server
(fail-closed — patients, encounters and practitioners must already exist),
sends the surviving rows to Prism's ``POST /ingest/lab-results`` per patient,
and persists the returned bundle. Rows that fail validation, reference
resolution, or the API's own content checks are skipped and reported with a
reason — one bad row never sinks the batch.

Unlike document extraction there are no phases, no seeding, no chronology
watermarks and no per-document retries: the endpoint is deterministic and its
bundle entries are conditional creates on each row's ``urn:cavell:lab-result``
identifier, so re-running a feed is idempotent by construction.
"""

import decimal
import logging
import math
import os
import re
from collections import defaultdict
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, fields, replace
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Literal

import httpx

from cavell_client.api import CavellAPI
from cavell_client.database import UnreadableRow, cell_to_text
from cavell_client.fhir import LAB_RESULT_IDENTIFIER_SYSTEM, FHIRClient, PatientIndex
from cavell_client.ingestion import (
    _forbid_key_defaults,
    _require_available_columns,
    _require_default_columns,
    _validate_columns,
)
from cavell_client.models import (
    AmbiguousPatientError,
    FHIRConnectionError,
    PersistResult,
)
from cavell_client.reporting import (
    FailureCategory,
    FailureRecord,
    FailureReporter,
    persist_error_detail,
)

if TYPE_CHECKING:
    from cavell_client.client import CavellClient
    from cavell_client.database import DatabaseSource

logger = logging.getLogger(__name__)

#: LabResult fields ``from_rows`` must be given a real column for. The values
#: are still only *content*-checked by ``ingest()`` (skip-and-report); this
#: decides which keys the caller has to map.
_REQUIRED_LAB_COLUMNS = (
    "patient_identifier",
    "lab_result_id",
    "test_name",
    "value",
    "collected_datetime",
)

_ALLOWED_STATUSES = frozenset({"preliminary", "final", "amended", "cancelled"})

#: The API caps rows per request (max_length=5000); bigger patients are sent
#: in chunks so one prolific patient cannot 422 the run.
_MAX_ROWS_PER_REQUEST = 5000

#: Mirrors the API's charset rule: the id lands in a FHIR conditional-create
#: query string, where metacharacters would change the query's meaning.
#: Checking client-side turns 5000 round-tripped server rejections into
#: local "validation"-stage ones.
_LAB_RESULT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,199}$")

# A number as the API reads one when no decimal separator is declared. A comma
# is a decimal separator only when it cannot be a grouping one (one comma, one
# or two decimals): float('1,000'.replace(',', '.')) would silently read a
# thousands-separated value as 1.0. Mirrors the API's rule for `value`.
_NUMBER = r"[+-]?\d+(?:\.\d+|,\d{1,2})?"
_NUMBER_RE = re.compile(_NUMBER)
# With a declared decimal separator every one of them is decimal, and the
# other character may only group digits in threes: '1.234,5' with ',' and
# '1,234.5' with '.'.
_DECLARED_NUMBER_RE: dict[str, re.Pattern[str]] = {
    # The first group of a grouped number never starts with 0: '0.014' is
    # not fourteen, whatever the declared separator.
    ",": re.compile(r"[+-]?(?:[1-9]\d{0,2}(?:\.\d{3})+|\d+)(?:,\d+)?"),
    ".": re.compile(r"[+-]?(?:[1-9]\d{0,2}(?:,\d{3})+|\d+)(?:\.\d+)?"),
}
DecimalSeparator = Literal[",", "."]
# Digits and separators that do not form a number in the format in force
# ('1,000' or '0,014' by default): rejected rather than guessed at.
_NUMERIC_LOOKALIKE_RE = re.compile(r"[+-]?[\d.,\s]+")
# The comparators the API reads in `value`.
_VALUE_COMPARATOR_RE = re.compile(r"^(<=|>=|<|>)\s*")
# Other spellings of <= and >= found in lab exports: the single-character
# symbols, the reversed order, and a space inside the pair.
_ALT_COMPARATOR_RE = re.compile(r"^(≤|⩽|≥|⩾|=<|=>|<\s+=|>\s+=)\s*(.+)$")
_ALT_COMPARATORS = {"≤": "<=", "⩽": "<=", "=<": "<=", "≥": ">=", "⩾": ">=", "=>": ">="}
# A text value that reads like a measurement: it starts with a comparator, or
# is a number followed by more text ('5.2 H', '< 5.0 mmol/L').
_MEASUREMENT_LIKE_RE = re.compile(r"^(?:[<>≤≥⩽⩾]|=[<>])|^[+-]?\d+(?:[.,]\d+)?\s+\S")
# A reference bound written as a limit: '<5', '<= 5', '≥60'.
_BOUND_LIMIT_RE = re.compile(r"^(<\s*=|>\s*=|<|>|≤|⩽|≥|⩾|=<|=>)\s*(.+)$")


def _canonical_number(text: str, separator: DecimalSeparator | None) -> str | None:
    """``text`` as a plain number — period decimal, no grouping, the digits as
    written, so "7.0" keeps its precision — or None when it is not a number
    in that format."""
    if separator is None:
        return text.replace(",", ".") if _NUMBER_RE.fullmatch(text) else None
    if not _DECLARED_NUMBER_RE[separator].fullmatch(text):
        return None
    grouping = "." if separator == "," else ","
    return text.replace(grouping, "").replace(separator, ".")


def _check_decimal_separator(value: Any) -> "DecimalSeparator | None":
    """A declared separator, or None; anything else is a configuration error."""
    separator = _as_text(value) or None
    if separator == ",":
        return ","
    if separator == ".":
        return "."
    if separator is None:
        return None
    raise ValueError(f"decimal_separator must be ',' or '.', got {value!r}")


def _format_problem(name: str, raw: str, separator: DecimalSeparator | None) -> str:
    if separator is None:
        return (
            f"{name} '{raw}' is ambiguous: write numbers with a period as the "
            "decimal separator and no digit grouping, or pass "
            "decimal_separator=',' or '.' to say how your export writes them"
        )
    return (
        f"{name} '{raw}' is not a number written with decimal_separator='{separator}'"
    )


def _normalize_value(text: str, separator: "DecimalSeparator | None") -> str:
    """``≤5``, ``=<5`` or ``< =5`` as ``<=5`` (and likewise for ``>=``), so
    the API reads a number with a comparator — but only when what follows is
    a number in the format in force. Anything else is returned untouched: a
    text result (``≤01.02.2024``) stays verbatim."""
    match = _ALT_COMPARATOR_RE.match(text)
    if match is None:
        return text
    number = match.group(2).strip()
    if _canonical_number(number, separator) is None:
        return text
    return f"{_comparator(match.group(1))}{number}"


def _comparator(spelled: str) -> str:
    """Any accepted spelling of a comparator as the API's own."""
    compact = re.sub(r"\s", "", spelled)
    return _ALT_COMPARATORS.get(compact, compact)


def _split_comparator(value: str) -> tuple[str, str]:
    match = _VALUE_COMPARATOR_RE.match(value)
    if match is None:
        return "", value
    return match.group(1), value[match.end() :].strip()


def _value_for_api(result: "LabResult") -> str:
    """``value`` as sent. With a declared decimal separator a number (comparator
    allowed) is rewritten with a period and no grouping; otherwise it is sent
    as given and the API applies its own rule."""
    if result.decimal_separator is None:
        return str(result.value)
    comparator, rest = _split_comparator(str(result.value))
    canonical = _canonical_number(rest, result.decimal_separator)
    return str(result.value) if canonical is None else f"{comparator}{canonical}"


def _value_problem(result: "LabResult") -> str | None:
    """A numeric-looking value that does not fit the declared separator.
    Without one, the API judges ambiguity itself."""
    if result.decimal_separator is None:
        return None
    _, rest = _split_comparator(str(result.value))
    if _canonical_number(rest, result.decimal_separator) is None and (
        rest and _NUMERIC_LOOKALIKE_RE.fullmatch(rest)
    ):
        return _format_problem("value", str(result.value), result.decimal_separator)
    return None


ValueKind = Literal["number", "ambiguous", "text"]


def _value_kind(value: str) -> ValueKind:
    """How the API reads ``value``: a number (comparator allowed), an
    ambiguous number it rejects, or text it stores verbatim as valueString.
    Mirrors the API's own rule."""
    _, rest = _split_comparator(value)
    if _NUMBER_RE.fullmatch(rest):
        return "number"
    if rest and _NUMERIC_LOOKALIKE_RE.fullmatch(rest):
        return "ambiguous"
    return "text"


def _as_text(value: Any) -> str:
    """``value`` as stripped text.

    Rows often arrive from dataframes rather than csv.DictReader, so numbers
    are legitimate input: they become their text form (the API's `value` is a
    string). ``None`` and non-finite floats (a pandas NaN) become "" so the
    row is rejected with a reason instead of crashing the whole request.
    """
    return cell_to_text(value).strip()


def _coerce_bound(
    value: Any, separator: DecimalSeparator | None = None
) -> float | str | None:
    """A reference bound as float, ``None`` when absent, or the text as given
    when it is not a number in the format in force — a limit such as ``<5``,
    text, or a malformed number, which ``ingest()`` reads (see
    ``_reference_range``)."""
    if value is None:
        return None
    if isinstance(value, bool):
        return str(value)
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, int):
        return float(value)
    if not isinstance(value, str):
        # Database drivers return Decimal (NUMERIC columns), numpy integers
        # and the like: numbers already, whose text uses a period.
        value, separator = cell_to_text(value), None
    text = value.strip()
    if not text:
        return None
    canonical = _canonical_number(text, separator)
    return float(canonical) if canonical is not None else text


@dataclass(frozen=True)
class _ReferenceRange:
    """A row's reference range as sent to the API, read from both fields."""

    low: float | None = None
    high: float | None = None
    #: Why the row must be rejected, if it must.
    problem: str | None = None
    #: A text range, sent as ``reference_text`` (it replaces the bounds, so
    #: it only ever comes alone), and the field it was given in.
    text: str | None = None
    text_field: str | None = None


def _reference_range(result: "LabResult") -> _ReferenceRange:
    """Read ``reference_low`` / ``reference_high``.

    Each field holds a number, a limit on its own side (``<5`` in
    ``reference_high``, ``>60`` in ``reference_low``: the symbol is dropped,
    the number kept), or text. A limit in the wrong field, a malformed number
    and text next to anything in the other field reject the row; text alone
    is not sent, but does not reject the row either.
    """
    separator = result.decimal_separator
    bounds: dict[str, float] = {}
    given: list[str] = []
    texts: list[tuple[str, str]] = []
    for name, side in (("reference_low", "low"), ("reference_high", "high")):
        raw = getattr(result, name)
        if raw is None:
            continue
        given.append(f"{name} '{_bound_text(raw)}'")
        if isinstance(raw, float):
            bounds[side] = raw
            continue
        number = raw
        if match := _BOUND_LIMIT_RE.match(raw):
            number = match.group(2).strip()
            canonical = _canonical_number(number, separator)
            if canonical is not None:
                upper = _comparator(match.group(1)).startswith("<")
                if upper != (side == "high"):
                    kind, home = (
                        ("an upper", "reference_high")
                        if upper
                        else ("a lower", "reference_low")
                    )
                    problem = f"{name} '{raw}' is {kind} limit, so it belongs in {home}"
                    return _ReferenceRange(problem=problem)
                bounds[side] = float(canonical)
                continue
        if _NUMERIC_LOOKALIKE_RE.fullmatch(number):
            return _ReferenceRange(problem=_format_problem(name, raw, separator))
        texts.append((name, raw))
    if texts and len(given) > 1:
        return _ReferenceRange(
            problem=(
                f"{' and '.join(given)}: text is accepted in only one of "
                "reference_low and reference_high, with the other left empty"
            )
        )
    if texts:
        name, text = texts[0]
        return _ReferenceRange(text=text, text_field=name)
    return _ReferenceRange(low=bounds.get("low"), high=bounds.get("high"))


def _bound_text(raw: float | str) -> str:
    return raw if isinstance(raw, str) else _number_text(raw)


def _number_text(number: float) -> str:
    """``5.0`` as ``5``, ``1234567.0`` as ``1234567`` — not ``1.23457e+06``."""
    text = repr(number)
    return text[:-2] if text.endswith(".0") else text


@dataclass(frozen=True)
class _LabNote:
    """A row that is sent, but not stored exactly as given."""

    index: int
    result: "LabResult"
    kind: str
    #: The row's own values the note is about.
    detail: str


#: Per note kind, what happened and what to do — logged once per group.
_NOTE_SUMMARIES: dict[str, str] = {
    "value_as_text": (
        "the value is not a plain number, so it is stored as text (valueString) "
        "without unit, reference range or H/L interpretation. If it is a "
        "measurement, put only the number in value — optionally with <, <=, > "
        "or >= — and the unit or flag in their own columns"
    ),
    "unit_dropped": (
        "the value is text, so its unit is not stored (a text result in FHIR "
        "has no unit)"
    ),
    "range_dropped": (
        "the value is text, so its reference range is not stored (a text "
        "result cannot be compared against a numeric range)"
    ),
    "reference_text": (
        "this Prism deployment stores only numeric reference ranges, so a "
        "text range is left out; the result itself is stored. Prism versions "
        "that support it keep the text as referenceRange.text"
    ),
}

#: Rows named per note kind before the rest are only counted.
_NOTE_EXAMPLES = 5


def _row_notes(index: int, result: "LabResult") -> list[_LabNote]:
    """What will not be stored exactly as given for a row that is sent."""
    reference = _reference_range(result)
    notes: list[_LabNote] = []
    text = str(result.value)
    if _value_kind(_value_for_api(result)) != "text":
        return notes
    value = f"value '{text}'"
    if _MEASUREMENT_LIKE_RE.match(text):
        notes.append(_LabNote(index, result, "value_as_text", value))
    if result.unit:
        notes.append(
            _LabNote(index, result, "unit_dropped", f"{value}, unit '{result.unit}'")
        )
    if reference.low is not None or reference.high is not None:
        bounds = f"{_bound_or_blank(reference.low)}..{_bound_or_blank(reference.high)}"
        notes.append(
            _LabNote(index, result, "range_dropped", f"{value}, range {bounds}")
        )
    return notes


def _unstored_reference_texts(
    sent: list[tuple[int, "LabResult"]], entries: list[dict[str, Any]]
) -> list[_LabNote]:
    """Notes for text ranges the API did not put in the Observation.

    An older Prism deployment ignores ``reference_text`` rather than refusing
    it, so the returned resource is the only way to tell whether it was kept.
    A row without a returned resource (rejected by the API) gets no note."""
    returned: dict[str, dict[str, Any]] = {}
    for entry in entries:
        resource = entry.get("resource") or {}
        for identifier in resource.get("identifier", []):
            if identifier.get("system") == LAB_RESULT_IDENTIFIER_SYSTEM:
                returned[identifier.get("value")] = resource
    notes = []
    for index, result in sent:
        reference = _reference_range(result)
        resource = returned.get(result.lab_result_id)
        if reference.text is None or resource is None:
            continue
        if not any(r.get("text") for r in resource.get("referenceRange", [])):
            detail = f"{reference.text_field} '{reference.text}'"
            notes.append(_LabNote(index, result, "reference_text", detail))
    return notes


def _bound_or_blank(bound: float | None) -> str:
    return "" if bound is None else _number_text(bound)


def _log_notes(notes: list[_LabNote], row_of: Callable[[int], int] = int) -> None:
    """One WARNING per note kind with a count, then the first rows of it.

    Grouped, because a feed that always fills the unit column carries the
    same note on every qualitative row."""
    by_kind: dict[str, list[_LabNote]] = defaultdict(list)
    for note in notes:
        by_kind[note.kind].append(note)
    for kind in _NOTE_SUMMARIES:  # a fixed order, most actionable first
        group = by_kind.get(kind)
        if not group:
            continue
        logger.warning(f"{len(group)} lab result(s): {_NOTE_SUMMARIES[kind]}")
        for note in group[:_NOTE_EXAMPLES]:
            r = note.result
            logger.warning(
                f"  lab_result {r.lab_result_id} patient={r.patient_identifier} "
                f"row={row_of(note.index)}: {note.detail}"
            )
        if len(group) > _NOTE_EXAMPLES:
            logger.warning(f"  ... and {len(group) - _NOTE_EXAMPLES} more")


#: How many offending items to name before truncating the error message.
_MAX_LISTED_NON_RESULTS = 10


#: The ``columns`` a lab table is read with when none are given: the example
#: lab CSV's column names (``docs/notebooks/lab_results.csv``).
DEFAULT_LAB_COLUMNS: Mapping[str, str] = MappingProxyType(
    {
        "lab_result_id": "lab_result_id",
        "patient_identifier": "patient_id",
        "test_name": "test_name",
        "value": "value",
        "collected_datetime": "collected_datetime",
        "loinc_code": "loinc_code",
        "unit": "unit",
        "reference_low": "reference_low",
        "reference_high": "reference_high",
        "encounter_id": "encounter_id",
        "practitioner_id": "practitioner_id",
    }
)


def _check_lab_columns(
    columns: Mapping[str, str | None], defaults: Mapping[str, Any]
) -> dict[str, str]:
    """Validate a LabResult column mapping; return field -> column for the
    mapped (not disabled) fields.

    Raises:
        ValueError: On an unknown field or an unmapped required field.
    """
    valid_fields = {f.name for f in fields(LabResult)}
    for required in _REQUIRED_LAB_COLUMNS:
        if not columns.get(required):
            raise ValueError(
                f"columns must include '{required}' — it is a required "
                f"LabResult field and cannot be disabled"
            )
    for key in columns:
        if key not in valid_fields:
            raise ValueError(f"Unknown LabResult field in columns: '{key}'")
    if columns.get("decimal_separator"):
        raise ValueError(
            "decimal_separator describes the whole feed: pass it as "
            "decimal_separator=',' (or '.'), not as a column"
        )
    for key in defaults:
        if key not in valid_fields:
            raise ValueError(f"Unknown LabResult field in defaults: '{key}'")
    _check_decimal_separator(defaults.get("decimal_separator"))
    return {k: v for k, v in columns.items() if isinstance(v, str)}


RejectionStage = Literal["validation", "reference", "server"]

#: Failure category (who has to act) for each rejection stage.
_STAGE_CATEGORY: dict[str, FailureCategory] = {
    "validation": "data",
    "reference": "reference",
    "server": "prism_rejected",
}


@dataclass
class LabResult:
    """One structured lab result to ingest.

    Content problems (blank value, malformed datetime) never raise here —
    :meth:`LabIngestionPipeline.ingest` skips and reports them, so one bad CSV
    row cannot sink the batch. Construction only normalizes: strings are
    stripped, empty optionals become ``None``, a value such as ``≤5`` or
    ``=<5`` is spelled ``<=5``, and reference bounds that are numbers are
    coerced to float. Only an invalid ``decimal_separator`` raises (it is
    configuration, not content).
    """

    #: The hospital's patient identifier (MRN, ``urn:cavell:patient``) — NOT a
    #: FHIR id. The pipeline resolves it and rejects rows whose patient is not
    #: already in the FHIR server.
    patient_identifier: str
    test_name: str
    #: Result as text: numeric (comparators ``<``, ``<=``, ``>``, ``>=``
    #: allowed, also written ``≤``, ``≥``, ``=<`` or ``=>``) becomes a
    #: valueQuantity server-side, anything else a verbatim valueString.
    #: How a number is written: see ``decimal_separator``.
    #: Dataframe-shaped rows may pass a number; it is normalized to text
    #: (NaN becomes absent, so the row is rejected with a reason).
    value: str | float | int
    #: ``YYYY-MM-DD``, or a full ISO datetime WITH a timezone offset (FHIR
    #: requires one alongside a time; the API rejects offset-less times).
    collected_datetime: str
    #: Your unique id for this result (e.g. a LIS accession number),
    #: keyword-only like ``Document.document_id``. It is the idempotency key:
    #: the Observation carries it as its ``urn:cavell:lab-result`` identifier
    #: and the API's conditional create matches on it scoped to the patient,
    #: so re-submitting a feed matches instead of duplicating. Must be unique
    #: per patient (unique across the whole feed is safest). Letters, digits
    #: and ``. _ : / -`` only, max 200 characters. Note that ingestion only
    #: CREATES: re-sending an existing id never updates the stored
    #: Observation, so a corrected (amended) result needs a new id.
    lab_result_id: str = field(kw_only=True)
    loinc_code: str | None = None
    unit: str | None = None
    #: Lower bound of the normal range: a number, or a lower limit such as
    #: ``>60`` or ``>=60`` (the symbol is dropped, the number kept). A number
    #: is coerced to float; anything else is kept as given and read by
    #: ``ingest()``, which rejects an upper limit here (``<5`` belongs in
    #: ``reference_high``) and a malformed number. Text (``Negatief``,
    #: ``3.5-5.1``) is accepted in only one of the two fields, with the other
    #: empty, and becomes the Observation's ``referenceRange.text``.
    reference_low: float | str | None = None
    #: Upper bound of the normal range: a number, or an upper limit such as
    #: ``<5`` or ``<=5``. Same rules as ``reference_low``, mirrored.
    reference_high: float | str | None = None
    #: Your identifier for the visit (``urn:cavell:encounter``) — NOT a FHIR
    #: id. When set it must resolve for this patient or the row is rejected;
    #: when ``None`` the Observation simply has no encounter reference.
    encounter_id: str | None = None
    #: Your identifier for the performing practitioner
    #: (``urn:cavell:practitioner``) — NOT a FHIR id. Same semantics as
    #: ``encounter_id``: present means it must resolve.
    practitioner_id: str | None = None
    status: str = "final"
    #: How your export writes numbers in ``value``, ``reference_low`` and
    #: ``reference_high``. ``None`` (the default) reads a period as the
    #: decimal separator, and a comma only when it cannot be a grouping one
    #: (``6,4``); anything else that looks numeric (``1,000``, ``0,014``) is
    #: rejected as ambiguous. ``","`` reads every comma as decimal and allows
    #: periods only as thousands separators (``0,014``, ``1.234,5``); ``"."``
    #: is the reverse (``1,234.5``, ``150,000``). Numbers passed as numbers
    #: (int, float, Decimal) are unaffected. Usually given once for a whole
    #: feed: ``LabResult.from_rows(rows, columns, decimal_separator=",")``.
    decimal_separator: DecimalSeparator | None = None

    def __post_init__(self) -> None:
        self.decimal_separator = _check_decimal_separator(self.decimal_separator)
        given_value = self.value
        for name in (
            "patient_identifier",
            "test_name",
            "value",
            "collected_datetime",
            "lab_result_id",
        ):
            setattr(self, name, _as_text(getattr(self, name)))
        if isinstance(given_value, float) and "e" in str(self.value).lower():
            # 1.5e-05 from a dataframe is a number too, not text.
            self.value = format(decimal.Decimal(str(self.value)), "f")
        if (
            self.decimal_separator == ","
            and self.value
            and not isinstance(given_value, str | bool)
        ):
            # A number given as a number: written as the declared format
            # reads it, so it is sent back unchanged.
            self.value = str(self.value).replace(".", ",")
        self.value = _normalize_value(str(self.value), self.decimal_separator)
        self.status = _as_text(self.status) or "final"
        for name in ("loinc_code", "unit", "encounter_id", "practitioner_id"):
            setattr(self, name, _as_text(getattr(self, name)) or None)
        for name in ("reference_low", "reference_high"):
            setattr(
                self, name, _coerce_bound(getattr(self, name), self.decimal_separator)
            )

    @classmethod
    def from_rows(
        cls,
        rows: list[dict[str, str]],
        columns: Mapping[str, str | None],
        **defaults: str,
    ) -> "list[LabResult]":
        """Build a list of LabResults from CSV/dict rows.

        Args:
            rows: List of dicts (e.g. from csv.DictReader).
            columns: Maps LabResult field names to column names. ``None`` is
                how you disable an optional field whose column your export
                does not have. Must include a real column name for
                "patient_identifier", "lab_result_id", "test_name", "value"
                and "collected_datetime" — those are required and cannot be
                disabled that way.
            **defaults: Literal values applied to every result
                (e.g. ``status="preliminary"``).

        Returns:
            List of LabResult, one per row — no rows are dropped here; content
            problems surface as rejections from :meth:`LabIngestionPipeline.ingest`.
        """
        flat_columns = _check_lab_columns(columns, defaults)
        if not rows:
            return []
        _validate_columns(flat_columns, rows)

        return [_lab_from_row(row, flat_columns, defaults) for row in rows]


#: LabResult fields that carry a number.
_NUMBER_FIELDS = ("value", "reference_low", "reference_high")


def _typed_numbers(
    row: Mapping[str, str], columns: list[str], source: "DatabaseSource"
) -> Mapping[str, Any]:
    """The database layer hands rows over as text, so a NUMERIC column's
    ``12.5`` would be read like a text column's — and with
    ``decimal_separator=","`` rejected. A column the driver returned numbers
    for is turned back into Decimal, which is read as the number it is.

    "Returned numbers" is judged by the column's first non-NULL value. Typed
    databases are exact; a SQLite column mixing numbers and text is judged
    by whichever comes first, and a cell of the other kind may be rejected.
    """
    numeric = [c for c in columns if source._is_numeric_column(c)]
    if not numeric:
        return row
    typed: dict[str, Any] = dict(row)
    for column in numeric:
        if text := typed.get(column):
            try:
                typed[column] = decimal.Decimal(text)
            except decimal.InvalidOperation:
                pass  # a mixed column (SQLite): this cell is text
    return typed


def _lab_from_row(
    row: Mapping[str, Any], flat_columns: Mapping[str, str], defaults: Mapping[str, Any]
) -> LabResult:
    kwargs: dict[str, Any] = dict(defaults)
    for field_name, col_name in flat_columns.items():
        kwargs[field_name] = row.get(col_name, "")
    return LabResult(**kwargs)


@dataclass(frozen=True)
class LabRejection:
    """One skipped row: where it was, which result, and why."""

    #: 0-based position in the list passed to ``ingest()`` — input-relative,
    #: even for rejections the API reported against its own request.
    index: int
    lab_result_id: str | None
    patient_identifier: str | None
    reason: str
    #: Where the row fell out: "validation" (content checks before any
    #: network), "reference" (patient/encounter/practitioner not found in
    #: FHIR), or "server" (the API's own row checks).
    stage: RejectionStage

    @property
    def category(self) -> FailureCategory:
        """Who has to act: ``data`` (fix the row), ``reference`` (the patient,
        encounter or practitioner is not in FHIR) or ``prism_rejected`` (the
        API refused the row's content)."""
        return _STAGE_CATEGORY[self.stage]

    def to_failure(self) -> FailureRecord:
        return FailureRecord(
            kind="lab_result",
            identifier=self.lab_result_id,
            patient_identifier=self.patient_identifier,
            status="rejected",
            category=self.category,
            reason=self.reason,
            row=self.index,
        )


@dataclass
class LabIngestionOutcome:
    """Result of one :meth:`LabIngestionPipeline.ingest` call."""

    total: int
    #: Rows actually persisted to the FHIR server — created or matched as
    #: already present. A row lost to a failed transaction is neither
    #: accepted nor rejected: it appears in its PersistResult's errors and
    #: flips :attr:`success`.
    accepted: int
    rejected: list[LabRejection]
    #: One (patient_identifier, PersistResult) per POSTED bundle, in
    #: processing order. A patient with more than the API's per-request row
    #: cap contributes several entries.
    persistence: list[tuple[str, PersistResult]]
    #: Rows not sent at all because their lab_result_id was already in FHIR
    #: for that patient (``ingest_from_database`` checks before sending).
    skipped_already_ingested: int = 0

    @property
    def created(self) -> int:
        """Observations newly created (201s)."""
        return sum(p.created for _, p in self.persistence)

    @property
    def skipped_existing(self) -> int:
        """Observations already present (200s — the conditional create matched)."""
        return sum(p.updated for _, p in self.persistence)

    @property
    def success(self) -> bool:
        """True when every posted bundle persisted cleanly.

        Rejected rows do not make a run unsuccessful — skipping and reporting
        them is the designed behaviour; check :attr:`rejected` for those.
        """
        return all(p.success for _, p in self.persistence)

    def __str__(self) -> str:
        text = (
            f"{self.accepted}/{self.total} rows accepted "
            f"({self.created} created, {self.skipped_existing} already present), "
            f"{len(self.rejected)} rejected"
        )
        if self.skipped_already_ingested:
            text += f", {self.skipped_already_ingested} skipped as already ingested"
        failed = [p for _, p in self.persistence if not p.success]
        if failed:
            text += f", {len(failed)} bundle(s) failed to persist"
        return text

    def failure_records(self) -> list[FailureRecord]:
        """Every rejection and failed bundle, as failure records."""
        records = [r.to_failure() for r in self.rejected]
        for patient, persist in self.persistence:
            if persist.success:
                continue
            records.append(
                FailureRecord(
                    kind="lab_result",
                    identifier=None,
                    patient_identifier=patient,
                    status="failed",
                    category="fhir_rejected",
                    reason=(
                        f"the FHIR server rejected a lab bundle for patient "
                        f"'{patient}' ({persist.status}); its rows were not "
                        f"stored and are retried on the next run"
                    ),
                    detail=persist_error_detail(persist.errors),
                )
            )
        return records


def _merge_lab_outcomes(
    outcomes: "list[LabIngestionOutcome]",
    total: int,
    skipped: int,
    rejected: "list[LabRejection]",
) -> "LabIngestionOutcome":
    rejected = sorted(
        [*rejected, *(r for o in outcomes for r in o.rejected)], key=lambda r: r.index
    )
    return LabIngestionOutcome(
        total=total,
        accepted=sum(o.accepted for o in outcomes),
        rejected=rejected,
        persistence=[p for o in outcomes for p in o.persistence],
        skipped_already_ingested=skipped,
    )


def _require_lab_results(results: list["LabResult"]) -> None:
    """Reject anything in the list that is not a :class:`LabResult`.

    Same rationale as the document pipeline's ``_require_documents``: handing
    raw CSV rows straight through is the obvious mistake, and it should fail
    up front with a pointed message, not as an ``AttributeError`` mid-run.

    Raises:
        TypeError: If any element is not a :class:`LabResult`.
    """
    wrong_type = [
        f"index {i}: got {type(item).__name__}"
        for i, item in enumerate(results)
        if not isinstance(item, LabResult)
    ]
    if not wrong_type:
        return
    listed = "\n".join(f"  - {w}" for w in wrong_type[:_MAX_LISTED_NON_RESULTS])
    if len(wrong_type) > _MAX_LISTED_NON_RESULTS:
        listed += f"\n  ... and {len(wrong_type) - _MAX_LISTED_NON_RESULTS} more"
    raise TypeError(
        f"{len(wrong_type)} of {len(results)} item(s) are not LabResult "
        f"objects. Build them with LabResult(...) or "
        f"LabResult.from_rows(...):\n{listed}"
    )


def _content_problem(result: LabResult) -> str | None:
    """The row's content problem, or None when it can be sent."""
    for name in (
        "patient_identifier",
        "lab_result_id",
        "test_name",
        "value",
        "collected_datetime",
    ):
        if not getattr(result, name):
            return f"{name} must be non-empty"
    if not _LAB_RESULT_ID_RE.match(result.lab_result_id):
        return (
            "lab_result_id may only contain letters, digits and . _ : / - "
            "(max 200 characters, starting with a letter or digit)"
        )
    if problem := _value_problem(result):
        return problem
    if problem := _reference_range(result).problem:
        return problem
    if result.status not in _ALLOWED_STATUSES:
        return f"status must be one of {sorted(_ALLOWED_STATUSES)}: '{result.status}'"
    return None


def _fail_closed(description: str, lookup: Callable[..., Any], *args: Any) -> Any:
    """Run a FHIR call, wrapping transport failures in the library's type.

    Callers of ``ingest()`` handle ``CavellError`` subclasses; a raw
    httpx exception escaping the public API would bypass that contract.
    """
    try:
        return lookup(*args)
    except httpx.HTTPError as e:
        raise FHIRConnectionError(f"{description}: {e}") from e


class LabIngestionPipeline:
    """Validates, sends and persists structured lab results.

    Unlike :class:`IngestionPipeline` there is no seeding and no phase
    machinery: everything the rows reference must already exist in the FHIR
    server (patients seeded, encounters and practitioners created by earlier
    document extraction or by you), and rows referencing anything unknown are
    rejected rather than created for.
    """

    def __init__(self, client: "CavellClient") -> None:
        self._api: CavellAPI = client._api
        self._fhir: FHIRClient = client._fhir
        #: The API key passed the pre-flight check; not repeated per chunk.
        self._key_checked = False

    def ingest(
        self,
        results: list[LabResult],
        *,
        failures_path: "str | os.PathLike[str] | None" = None,
    ) -> LabIngestionOutcome:
        """Ingest lab results: validate → resolve references → API → persist.

        Rows are processed patient by patient (sorted by identifier, so runs
        are deterministic); within a patient the request preserves input
        order. All lookups are fail-closed: a missing patient, encounter or
        practitioner rejects the rows that reference it, while an *error*
        talking to the FHIR server aborts the run — infrastructure trouble is
        not bad data and retrying later is the right move.

        Aborts are safe to retry: persistence is idempotent (conditional
        creates), so after fixing the infrastructure the same feed can simply
        be re-ingested — already-persisted rows come back as
        ``skipped_existing``.

        Every rejection and failed bundle is logged at ERROR with its
        category — who has to act: ``data`` (fix the row), ``reference``
        (patient/encounter/practitioner not in FHIR), ``prism_rejected`` (the
        API refused the row), ``fhir_rejected`` (your FHIR server refused the
        bundle) — followed by a summary line. Rows that are stored, but not
        exactly as given (a value stored as text, a unit or reference range
        dropped from a text result, a text range the Prism deployment does not
        store), are logged at WARNING, grouped by kind.

        Args:
            results: LabResult objects (see :meth:`LabResult.from_rows`).
            failures_path: Append every rejection and failed bundle to this
                file as JSON Lines.

        Returns:
            LabIngestionOutcome with accepted/rejected counts, per-row
            rejection reasons, and per-bundle persistence results.

        Raises:
            TypeError: If any element is not a :class:`LabResult`.
            CavellAPIError: If the Prism API rejects a request (a 404 names a
                deployment predating lab ingestion); auth and gateway
                problems raise the usual CavellAuthError /
                CavellGatewayUnavailableError.
            FHIRConnectionError: If a patient/encounter/practitioner lookup
                or bundle POST fails at the transport level — infrastructure
                trouble, not bad data.
        """
        reporter = FailureReporter(failures_path)
        outcome, notes = self._ingest(results)
        _log_notes(notes)
        reporter.add(outcome.failure_records())
        reporter.log_summary(f"ingest: {outcome}")
        return outcome

    def _ingest(
        self,
        results: list[LabResult],
        *,
        patient_ids: PatientIndex | None = None,
        practitioner_ids: dict[str, str | None] | None = None,
    ) -> tuple[LabIngestionOutcome, list[_LabNote]]:
        """The body of :meth:`ingest`, without the reporting.

        Returns the outcome and the notes on rows that were not rejected but
        are not stored exactly as given (indexes relative to ``results``).

        ``patient_ids`` (identifier -> FHIR id, from a bulk scan) replaces the
        per-patient FHIR lookup; a patient missing from it is unknown. Either
        way a patient is found by any identifier it carries, and an identifier
        several patients carry rejects its rows instead of picking one.
        ``practitioner_ids`` is a practitioner lookup cache to share across
        calls (it is filled in place).
        """
        _require_lab_results(results)
        if not self._key_checked:
            self._api.check_connection()
            self._key_checked = True

        rejections: list[LabRejection] = []
        notes: list[_LabNote] = []
        #: Rows of a bundle the FHIR server refused: reported by its failure.
        unstored_at: set[int] = set()

        def reject(
            index: int, result: LabResult, reason: str, stage: RejectionStage
        ) -> None:
            rejections.append(
                LabRejection(
                    index=index,
                    lab_result_id=result.lab_result_id or None,
                    patient_identifier=result.patient_identifier or None,
                    reason=reason,
                    stage=stage,
                )
            )

        # Validation stage: content checks, no network.
        by_patient: dict[str, list[tuple[int, LabResult]]] = defaultdict(list)
        first_seen: dict[str, int] = {}
        for index, result in enumerate(results):
            if problem := _content_problem(result):
                reject(index, result, problem, "validation")
                continue
            if result.lab_result_id in first_seen:
                reject(
                    index,
                    result,
                    "duplicate lab_result_id "
                    f"(first used by row {first_seen[result.lab_result_id]})",
                    "validation",
                )
                continue
            first_seen[result.lab_result_id] = index
            by_patient[result.patient_identifier].append((index, result))
            notes.extend(_row_notes(index, result))

        # Reference + send + persist, one patient at a time. The practitioner
        # cache is global: practitioners are shared across patients.
        persistence: list[tuple[str, PersistResult]] = []
        accepted = 0
        if practitioner_ids is None:
            practitioner_ids = {}
        for patient_identifier in sorted(by_patient):
            patient_rows = by_patient[patient_identifier]
            ambiguous: str | None = None
            if patient_ids is not None:
                known = patient_ids.get(patient_identifier)
                found = (known, {}) if known is not None else None
                ambiguous = patient_ids.problem(patient_identifier)
            else:
                try:
                    found = _fail_closed(
                        f"Patient lookup '{patient_identifier}'",
                        self._fhir.find_patient_by_identifier,
                        patient_identifier,
                    )
                except AmbiguousPatientError as e:
                    found, ambiguous = None, str(e)
            if found is None:
                for index, result in patient_rows:
                    reject(
                        index,
                        result,
                        ambiguous or f"unknown patient '{patient_identifier}'",
                        "reference",
                    )
                continue
            patient_fhir_id, _ = found

            encounter_ids: dict[str, str | None] = {}
            payload_rows: list[dict[str, Any]] = []
            sent: list[tuple[int, LabResult]] = []
            for index, result in patient_rows:
                encounter_fhir_id = None
                if result.encounter_id:
                    if result.encounter_id not in encounter_ids:
                        encounter = _fail_closed(
                            f"Encounter lookup '{result.encounter_id}'",
                            self._fhir.find_encounter_strict,
                            patient_fhir_id,
                            result.encounter_id,
                        )
                        encounter_ids[result.encounter_id] = (
                            encounter["id"] if encounter else None
                        )
                    encounter_fhir_id = encounter_ids[result.encounter_id]
                    if encounter_fhir_id is None:
                        reject(
                            index,
                            result,
                            f"unknown encounter '{result.encounter_id}' for "
                            f"patient '{patient_identifier}'",
                            "reference",
                        )
                        continue
                practitioner_fhir_id = None
                if result.practitioner_id:
                    if result.practitioner_id not in practitioner_ids:
                        practitioner = _fail_closed(
                            f"Practitioner lookup '{result.practitioner_id}'",
                            self._fhir.find_practitioner_by_identifier,
                            result.practitioner_id,
                        )
                        practitioner_ids[result.practitioner_id] = (
                            practitioner["id"] if practitioner else None
                        )
                    practitioner_fhir_id = practitioner_ids[result.practitioner_id]
                    if practitioner_fhir_id is None:
                        reject(
                            index,
                            result,
                            f"unknown practitioner '{result.practitioner_id}'",
                            "reference",
                        )
                        continue

                row: dict[str, Any] = {
                    "lab_result_id": result.lab_result_id,
                    "test_name": result.test_name,
                    "value": _value_for_api(result),
                    "collected_datetime": result.collected_datetime,
                    "status": result.status,
                }
                if result.loinc_code:
                    row["loinc_code"] = result.loinc_code
                if result.unit:
                    row["unit"] = result.unit
                reference = _reference_range(result)
                if reference.low is not None:
                    row["reference_low"] = reference.low
                if reference.high is not None:
                    row["reference_high"] = reference.high
                if reference.text is not None:
                    row["reference_text"] = reference.text
                if encounter_fhir_id:
                    row["encounter_id"] = encounter_fhir_id
                if practitioner_fhir_id:
                    row["practitioner_id"] = practitioner_fhir_id
                payload_rows.append(row)
                sent.append((index, result))

            # Chunked to the API's per-request row cap so one prolific
            # patient cannot 422 the whole run.
            for chunk_start in range(0, len(payload_rows), _MAX_ROWS_PER_REQUEST):
                chunk_rows = payload_rows[
                    chunk_start : chunk_start + _MAX_ROWS_PER_REQUEST
                ]
                chunk_sent = sent[chunk_start : chunk_start + _MAX_ROWS_PER_REQUEST]
                response = self._api.ingest_lab_results(
                    patient_id=patient_fhir_id, rows=chunk_rows
                )
                # The API's rejection indexes are request-relative; map them
                # back to positions in the caller's input.
                for server_rejection in response.get("rejected", []):
                    request_index = server_rejection.get("index")
                    if not isinstance(request_index, int) or not (
                        0 <= request_index < len(chunk_sent)
                    ):
                        logger.warning(
                            f"API rejection with unmappable index "
                            f"{request_index!r}: {server_rejection.get('reason')}"
                        )
                        continue
                    index, result = chunk_sent[request_index]
                    reject(
                        index,
                        result,
                        server_rejection.get("reason", "rejected by the API"),
                        "server",
                    )

                entries = response.get("bundle", {}).get("entry", [])
                notes.extend(_unstored_reference_texts(chunk_sent, entries))
                if not entries:
                    continue
                # Identifier-based conditional creates make re-runs
                # idempotent; deliberately NOT deduplicate_observations,
                # whose day-resolution signature would collapse distinct
                # same-day draws.
                persist_result = _fail_closed(
                    f"Bundle POST for patient '{patient_identifier}'",
                    self._fhir.post_bundle,
                    entries,
                )
                persistence.append((patient_identifier, persist_result))
                # Count what actually landed: a failed transaction persists
                # nothing, and reporting its rows as accepted would print a
                # success headline over a run that wrote nothing.
                accepted += persist_result.created + persist_result.updated
                if not persist_result.success:
                    unstored_at.update(index for index, _ in chunk_sent)
                logger.info(
                    f"Patient {patient_identifier}: {len(entries)} lab "
                    f"result(s) posted ({persist_result.created} created, "
                    f"{persist_result.updated} already present, "
                    f"{len(persist_result.errors)} errors)"
                )

        rejections.sort(key=lambda r: r.index)
        # A row rejected after validation (reference, server) or lost with a
        # refused bundle is reported as such; a note on what it would have
        # lost is noise.
        rejected_at = {r.index for r in rejections} | unstored_at
        outcome = LabIngestionOutcome(
            total=len(results),
            accepted=accepted,
            rejected=rejections,
            persistence=persistence,
        )
        return outcome, [n for n in notes if n.index not in rejected_at]

    def ingest_from_database(
        self,
        source: "DatabaseSource",
        *,
        columns: Mapping[str, str | None] | None = None,
        chunk_size: int = _MAX_ROWS_PER_REQUEST,
        failures_path: "str | os.PathLike[str] | None" = None,
        **defaults: Any,
    ) -> LabIngestionOutcome:
        """Ingest every not-yet-ingested lab row of a database table.

        The table has the same columns as the lab CSV, and ``columns`` is the
        same mapping :meth:`LabResult.from_rows` takes. Built for large,
        growing tables that are ingested again and again:

        1. Your FHIR server is scanned once for the seeded patients and the
           ``lab_result_id`` of every lab Observation already stored (bulk,
           paginated — not one query per patient).
        2. The table is streamed once (only the mapped columns). A row whose
           ``lab_result_id`` is already stored for its patient is skipped
           **before** anything is sent; a repeat of an id seen earlier in
           this run is rejected.
        3. The remaining rows go through :meth:`ingest` in chunks of
           ``chunk_size`` — the same validation, reference checks and
           skip-and-report rules as the CSV path.

        Rejection indexes are the row's 0-based position in the query result.
        Every rejection and failed bundle is logged at ERROR with its category
        and reason, the run ends with a summary, and ``failures_path``
        appends them to a JSON Lines file. Rejected rows are not stored, so
        the next run looks at them again.

        Args:
            source: A :class:`~cavell_client.DatabaseSource`.
            columns: Maps LabResult fields to column names. ``None`` reads
                the example lab CSV's columns (:data:`DEFAULT_LAB_COLUMNS`);
                every one of them must then be in the table under exactly
                that name.
            chunk_size: Rows per :meth:`ingest` call (memory per chunk).
            failures_path: Append every rejection and failed bundle to this
                file as JSON Lines, chunk by chunk.
            **defaults: Literal LabResult values for every row
                (e.g. ``status="preliminary"``).

        Returns:
            One :class:`LabIngestionOutcome` for the whole table, with
            ``skipped_already_ingested`` counting the rows not sent.

        Raises:
            ValueError: On a mapping mistake (unknown field, unmapped required
                field, column not in the table).
            FHIRConnectionError: If the FHIR server cannot be scanned or a
                bundle cannot be posted — infrastructure, so the run stops;
                re-run once it is fixed.
        """
        if chunk_size < 1:
            raise ValueError(f"chunk_size must be >= 1, got {chunk_size}")
        available = source.columns()
        if columns is None:
            columns = DEFAULT_LAB_COLUMNS
            _require_default_columns(columns.values(), available, "columns")
        flat_columns = _check_lab_columns(columns, defaults)
        _forbid_key_defaults(defaults, ("patient_identifier", "lab_result_id"))
        _require_available_columns(flat_columns, set(available))
        number_columns = [
            column for name, column in flat_columns.items() if name in _NUMBER_FIELDS
        ]
        key_columns = (
            flat_columns["patient_identifier"],
            flat_columns["lab_result_id"],
        )
        reporter = FailureReporter(failures_path)
        outcomes: list[LabIngestionOutcome] = []
        scanned: list[LabRejection] = []
        total = skipped = 0

        def summary(aborted_by: Exception | None) -> str:
            merged = _merge_lab_outcomes(outcomes, total, skipped, scanned)
            if aborted_by is None:
                return f"ingest_from_database: {merged}"
            return (
                f"ingest_from_database ABORTED by {type(aborted_by).__name__}: "
                f"{aborted_by} — so far: {merged}"
            )

        with reporter.summarize(summary):
            try:
                patient_ids = self._fhir.list_patient_ids()
                done = self._fhir.list_lab_result_keys()
            except httpx.HTTPError as e:
                raise FHIRConnectionError(f"Scanning existing lab results: {e}") from e
            logger.info(
                f"ingest_from_database: {len(done):,} lab result(s) already in "
                f"FHIR for {len(set(patient_ids.values())):,} patient(s); "
                f"scanning {source!r}"
            )
            pending, scanned, total, skipped = self._scan_lab_keys(
                source, key_columns, patient_ids, done
            )
            del done
            reporter.add([r.to_failure() for r in scanned])
            logger.info(
                f"ingest_from_database: {total:,} row(s) scanned — "
                f"{skipped:,} already ingested, {len(pending):,} "
                f"pending, {len(scanned):,} rejected"
            )

            # Pending rows, a chunk at a time, each chunk read completely
            # before anything is sent. Grouped by patient (stable, so a
            # patient's rows keep their table order): _ingest makes one API
            # call and one FHIR transaction per patient per chunk.
            pending.sort(key=lambda k: k[0])
            practitioner_ids: dict[str, str | None] = {}
            for start in range(0, len(pending), chunk_size):
                chunk = pending[start : start + chunk_size]
                fetched = source.fetch_unique(
                    key_columns,
                    [(p, i) for p, i, _ in chunk],
                    compare=flat_columns.values(),
                )
                results: list[LabResult] = []
                rows_at: list[int] = []
                conflicts: list[LabRejection] = []
                for raw_pid, raw_id, row_no in chunk:
                    row = fetched.get((raw_pid, raw_id))
                    if row is None:
                        continue  # gone since the scan (logged by fetch_unique)
                    if isinstance(row, ValueError):
                        conflicts.append(
                            LabRejection(
                                index=row_no,
                                lab_result_id=_as_text(raw_id),
                                patient_identifier=_as_text(raw_pid),
                                reason=str(row),
                                stage="validation",
                            )
                        )
                        continue
                    row = _typed_numbers(row, number_columns, source)
                    results.append(_lab_from_row(row, flat_columns, defaults))
                    rows_at.append(row_no)
                outcome, notes = self._ingest(
                    results, patient_ids=patient_ids, practitioner_ids=practitioner_ids
                )
                _log_notes(notes, row_of=rows_at.__getitem__)
                # Indexes come back chunk-relative; report query-result rows.
                outcome.rejected = [
                    *conflicts,
                    *(replace(r, index=rows_at[r.index]) for r in outcome.rejected),
                ]
                reporter.add(outcome.failure_records())
                outcomes.append(outcome)
                logger.info(f"ingest_from_database: chunk — {outcome}")
        return _merge_lab_outcomes(outcomes, total, skipped, scanned)

    @staticmethod
    def _scan_lab_keys(
        source: "DatabaseSource",
        key_columns: tuple[str, str],
        patient_ids: Mapping[str, str],
        done: set[tuple[str, str]],
    ) -> tuple[list[tuple[str, str, int]], list[LabRejection], int, int]:
        """Stream the two key columns, so nothing else is read for rows that
        are already stored.

        Returns:
            ``(pending, rejected, rows read, rows already stored)``, pending
            as ``(raw patient, raw id, row)``.

        lab_result_id is unique across a feed (as within one ingest() call):
        a repeat for another patient stays a rejected duplicate on every run,
        even once the first is stored.
        """
        done_ids = {lab_id for _, lab_id in done}
        rejected: list[LabRejection] = []
        total = skipped = 0
        first_seen: dict[str, int] = {}
        interned: dict[str, str] = {}
        pending: list[tuple[str, str, int]] = []
        for row_no, row in enumerate(source._scan(list(key_columns))):
            total += 1
            raw_pid, raw_id = (row.get(c, "") for c in key_columns)
            pid, lab_id = _as_text(raw_pid), _as_text(raw_id)
            if isinstance(row, UnreadableRow):
                reason = str(row.error)
            elif not pid or not lab_id:
                reason = (
                    f"{'patient_identifier' if not pid else 'lab_result_id'} "
                    f"must be non-empty"
                )
            elif (patient_ids.get(pid), lab_id) in done:
                skipped += 1
                continue
            elif lab_id in done_ids:
                reason = "duplicate lab_result_id (already stored for another patient)"
            elif lab_id in first_seen:
                reason = (
                    f"duplicate lab_result_id (first used by row {first_seen[lab_id]})"
                )
            else:
                first_seen[lab_id] = row_no
                pending.append((interned.setdefault(raw_pid, raw_pid), raw_id, row_no))
                continue
            rejected.append(
                LabRejection(
                    index=row_no,
                    lab_result_id=lab_id or None,
                    patient_identifier=pid or None,
                    reason=reason,
                    stage="validation",
                )
            )
        return pending, rejected, total, skipped
