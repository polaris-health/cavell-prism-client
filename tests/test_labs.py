"""Lab-results ingestion: row building, fail-closed resolution, persistence."""

import json
from typing import Any
from urllib.parse import quote

import pytest

from cavell_client import (
    CavellAPIError,
    FHIRConnectionError,
    LabIngestionPipeline,
    LabResult,
)
from cavell_client.fhir import (
    ENCOUNTER_IDENTIFIER_SYSTEM,
    IDENTIFIER_SYSTEM,
    PRACTITIONER_IDENTIFIER_SYSTEM,
)
from tests.helpers import API_URL, mock_api_preflight

ENCOUNTER_SYSTEM_ENCODED = quote(ENCOUNTER_IDENTIFIER_SYSTEM, safe="")
PRACTITIONER_SYSTEM_ENCODED = quote(PRACTITIONER_IDENTIFIER_SYSTEM, safe="")

FHIR = "http://localhost:8080/fhir"


def _result(**overrides) -> LabResult:
    base: dict[str, Any] = {
        "patient_identifier": "MRN-1",
        "test_name": "Potassium",
        "value": "4.2",
        "unit": "mmol/L",
        "collected_datetime": "2025-03-18T08:15:00+01:00",
        "lab_result_id": "LAB-1",
    }
    base.update(overrides)
    return LabResult(**base)


def mock_patient_lookup(
    httpx_mock, mrn, fhir_id, repeat=False, system=IDENTIFIER_SYSTEM, others=()
):
    """Mock the identifier search find_patient_by_identifier runs.

    The search names no identifier system, so the patient is found by ``mrn``
    whatever ``system`` it carries it under. ``others`` are further patients
    carrying ``mrn``, as ``(fhir_id, system)`` pairs.
    """
    entry = [
        {
            "resource": {
                "resourceType": "Patient",
                "id": patient_id,
                "identifier": [{"system": patient_system, "value": mrn}],
            }
        }
        for patient_id, patient_system in ((fhir_id, system), *others)
        if patient_id
    ]
    httpx_mock.add_response(
        method="GET",
        url=f"{FHIR}/Patient?identifier={mrn}",
        json={"resourceType": "Bundle", "entry": entry},
        repeat=repeat,
    )


def mock_encounter_lookup(httpx_mock, patient_fhir_id, encounter_id, fhir_id, **kw):
    """Mock the patient-scoped Encounter identifier search."""
    entry = (
        [{"resource": {"resourceType": "Encounter", "id": fhir_id}}] if fhir_id else []
    )
    httpx_mock.add_response(
        method="GET",
        url=(
            f"{FHIR}/Encounter?subject={patient_fhir_id}&_count=500"
            f"&identifier={ENCOUNTER_SYSTEM_ENCODED}%7C{quote(encounter_id, safe='')}"
        ),
        json={"resourceType": "Bundle", "entry": entry},
        **kw,
    )


def mock_practitioner_lookup(httpx_mock, identifier, fhir_id, **kw):
    """Mock the Practitioner identifier search."""
    entry = (
        [{"resource": {"resourceType": "Practitioner", "id": fhir_id}}]
        if fhir_id
        else []
    )
    httpx_mock.add_response(
        method="GET",
        url=f"{FHIR}/Practitioner?identifier={PRACTITIONER_SYSTEM_ENCODED}%7C{identifier}",
        json={"resourceType": "Bundle", "entry": entry},
        **kw,
    )


def _observation(lab_result_id, reference_text=None):
    resource = {
        "resourceType": "Observation",
        "identifier": [{"system": "urn:cavell:lab-result", "value": lab_result_id}],
    }
    if reference_text is not None:
        resource["referenceRange"] = [{"text": reference_text}]
    return resource


def _api_response(lab_result_ids, rejected=(), reference_texts=None):
    """A canned /ingest/lab-results body: one bundle entry per id.

    ``reference_texts`` (id -> text) plays a Prism deployment that stores
    text ranges; without it the response is an older deployment's.
    """
    reference_texts = reference_texts or {}
    return {
        "bundle": {
            "resourceType": "Bundle",
            "type": "transaction",
            "entry": [
                {
                    "fullUrl": f"urn:uuid:{i}",
                    "resource": _observation(rid, reference_texts.get(rid)),
                    "request": {
                        "method": "POST",
                        "url": "Observation",
                        "ifNoneExist": (
                            f"identifier=urn:cavell:lab-result|{rid}"
                            "&subject=Patient/pat-1"
                        ),
                    },
                }
                for i, rid in enumerate(lab_result_ids)
            ],
        },
        "count": len(lab_result_ids),
        "rejected": list(rejected),
    }


def mock_ingest_endpoint(httpx_mock, body, **kw):
    httpx_mock.add_response(
        method="POST", url=f"{API_URL}/ingest/lab-results", json=body, **kw
    )


def mock_transaction(httpx_mock, statuses, **kw):
    """Mock the FHIR transaction POST with per-entry response statuses."""
    httpx_mock.add_response(
        method="POST",
        url=f"{FHIR}/",
        json={
            "resourceType": "Bundle",
            "type": "transaction-response",
            "entry": [{"response": {"status": s}} for s in statuses],
        },
        **kw,
    )


# --- LabResult.from_rows ---


def test_from_rows_maps_columns_applies_defaults():
    """Columns map by name, defaults apply to every row, blanks become None."""
    rows = [
        {
            "id": "LAB-1",
            "mrn": "MRN-1",
            "test": "Potassium",
            "loinc": "2823-3",
            "val": "4.2",
            "u": "mmol/L",
            "lo": "3,5",
            "hi": "5.0",
            "enc": "V-1",
            "doc": "",
            "at": "2025-03-18",
        }
    ]
    [result] = LabResult.from_rows(
        rows,
        columns={
            "lab_result_id": "id",
            "patient_identifier": "mrn",
            "test_name": "test",
            "loinc_code": "loinc",
            "value": "val",
            "unit": "u",
            "reference_low": "lo",
            "reference_high": "hi",
            "encounter_id": "enc",
            "practitioner_id": "doc",
            "collected_datetime": "at",
        },
        status="preliminary",
    )
    assert result.lab_result_id == "LAB-1"
    assert result.reference_low == 3.5  # European comma coerced
    assert result.reference_high == 5.0
    assert result.practitioner_id is None  # blank cell normalized away
    assert result.encounter_id == "V-1"
    assert result.status == "preliminary"


def test_from_rows_optional_field_can_be_disabled_with_none():
    """Mapping an optional field to None skips it without a column."""
    rows = [
        {"id": "LAB-1", "mrn": "MRN-1", "test": "K", "val": "4", "at": "2025-03-18"}
    ]
    [result] = LabResult.from_rows(
        rows,
        columns={
            "lab_result_id": "id",
            "patient_identifier": "mrn",
            "test_name": "test",
            "value": "val",
            "collected_datetime": "at",
            "loinc_code": None,
        },
    )
    assert result.loinc_code is None


def test_from_rows_unknown_field_raises():
    """A typo'd field name fails loudly instead of being dropped."""
    with pytest.raises(ValueError, match="Unknown LabResult field"):
        LabResult.from_rows(
            [{"id": "1"}],
            columns={
                "lab_result_id": "id",
                "patient_identifier": "id",
                "test_name": "id",
                "value": "id",
                "collected_datetime": "id",
                "loinc": "id",
            },
        )


def test_from_rows_required_mapping_cannot_be_disabled():
    """None only disables optional fields; required ones refuse it."""
    with pytest.raises(ValueError, match="'value' — it is a required"):
        LabResult.from_rows(
            [{"id": "1"}],
            columns={
                "lab_result_id": "id",
                "patient_identifier": "id",
                "test_name": "id",
                "value": None,
                "collected_datetime": "id",
            },
        )


# --- pipeline ---


def test_ingest_happy_path(httpx_mock, client):
    """References resolve, payload carries resolved FHIR ids, bundle persists."""
    mock_api_preflight(httpx_mock)
    mock_patient_lookup(httpx_mock, "MRN-1", "pat-1")
    mock_encounter_lookup(httpx_mock, "pat-1", "V-1", "enc-9")
    mock_practitioner_lookup(httpx_mock, "DOC-1", "prac-9")
    mock_ingest_endpoint(httpx_mock, _api_response(["LAB-1", "LAB-2"]))
    mock_transaction(httpx_mock, ["201 Created", "201 Created"])

    pipeline = LabIngestionPipeline(client)
    outcome = pipeline.ingest(
        [
            _result(
                lab_result_id="LAB-1",
                encounter_id="V-1",
                practitioner_id="DOC-1",
                loinc_code="2823-3",
                reference_low=3.5,
                reference_high=5.0,
            ),
            _result(
                lab_result_id="LAB-2", test_name="Blood culture", value="No growth"
            ),
        ]
    )

    assert outcome.total == 2
    assert outcome.accepted == 2
    assert outcome.created == 2
    assert outcome.skipped_existing == 0
    assert outcome.rejected == []
    assert outcome.success
    [(mrn, persist)] = outcome.persistence
    assert mrn == "MRN-1"
    assert persist.created == 2

    ingest_request = next(
        r
        for r in httpx_mock.get_requests()
        if str(r.url).endswith("/ingest/lab-results")
    )
    payload = json.loads(ingest_request.content)
    assert payload["patient_id"] == "pat-1"
    assert payload["rows"][0] == {
        "lab_result_id": "LAB-1",
        "test_name": "Potassium",
        "value": "4.2",
        "collected_datetime": "2025-03-18T08:15:00+01:00",
        "status": "final",
        "loinc_code": "2823-3",
        "unit": "mmol/L",
        "reference_low": 3.5,
        "reference_high": 5.0,
        "encounter_id": "enc-9",  # resolved FHIR id, not "V-1"
        "practitioner_id": "prac-9",  # resolved FHIR id, not "DOC-1"
    }
    assert payload["rows"][1] == {
        "lab_result_id": "LAB-2",
        "test_name": "Blood culture",
        "value": "No growth",
        "collected_datetime": "2025-03-18T08:15:00+01:00",
        "status": "final",
        "unit": "mmol/L",
    }


def test_unknown_patient_rejects_all_rows_without_api_call(httpx_mock, client):
    """A patient missing from FHIR rejects every row referencing it."""
    mock_api_preflight(httpx_mock)
    mock_patient_lookup(httpx_mock, "MRN-404", None)

    outcome = LabIngestionPipeline(client).ingest(
        [
            _result(patient_identifier="MRN-404", lab_result_id="LAB-1"),
            _result(patient_identifier="MRN-404", lab_result_id="LAB-2"),
        ]
    )

    assert outcome.accepted == 0
    assert outcome.persistence == []
    assert [(r.index, r.stage, r.reason) for r in outcome.rejected] == [
        (0, "reference", "unknown patient 'MRN-404'"),
        (1, "reference", "unknown patient 'MRN-404'"),
    ]
    assert not any(
        str(r.url).endswith("/ingest/lab-results") for r in httpx_mock.get_requests()
    )


def test_patient_found_by_an_identifier_of_another_system(httpx_mock, client):
    """A former hospital number on the Patient finds it like the MRN does."""
    mock_api_preflight(httpx_mock)
    mock_patient_lookup(httpx_mock, "H-0050", "pat-1", system="urn:example:hospital")
    mock_ingest_endpoint(httpx_mock, _api_response(["LAB-1"]))
    mock_transaction(httpx_mock, ["201 Created"])

    outcome = LabIngestionPipeline(client).ingest(
        [_result(patient_identifier="H-0050")]
    )

    assert outcome.accepted == 1
    ingest_request = next(
        r
        for r in httpx_mock.get_requests()
        if str(r.url).endswith("/ingest/lab-results")
    )
    assert json.loads(ingest_request.content)["patient_id"] == "pat-1"


def test_identifier_carried_by_two_patients_rejects_rows_without_api_call(
    httpx_mock, client
):
    """Picking one of them could store the results under the wrong person."""
    mock_api_preflight(httpx_mock)
    mock_patient_lookup(
        httpx_mock,
        "H-0050",
        "pat-1",
        system="urn:example:hospital",
        others=[("pat-2", "urn:example:hospital")],
    )

    outcome = LabIngestionPipeline(client).ingest(
        [_result(patient_identifier="H-0050")]
    )

    assert outcome.accepted == 0
    [rejection] = outcome.rejected
    assert rejection.stage == "reference"
    assert "'H-0050' matches 2 patients (FHIR ids pat-1, pat-2)" in rejection.reason
    assert not any(
        str(r.url).endswith("/ingest/lab-results") for r in httpx_mock.get_requests()
    )


def test_unknown_encounter_rejects_only_rows_carrying_it(httpx_mock, client):
    """A missing encounter rejects its rows; the patient's others proceed."""
    mock_api_preflight(httpx_mock)
    mock_patient_lookup(httpx_mock, "MRN-1", "pat-1")
    mock_encounter_lookup(httpx_mock, "pat-1", "V-404", None)
    mock_ingest_endpoint(httpx_mock, _api_response(["LAB-2"]))
    mock_transaction(httpx_mock, ["201 Created"])

    outcome = LabIngestionPipeline(client).ingest(
        [
            _result(lab_result_id="LAB-1", encounter_id="V-404"),
            _result(lab_result_id="LAB-2"),
        ]
    )

    assert outcome.accepted == 1
    [rejection] = outcome.rejected
    assert rejection.index == 0
    assert rejection.stage == "reference"
    assert rejection.reason == "unknown encounter 'V-404' for patient 'MRN-1'"


def test_unknown_practitioner_rejects_only_carrying_rows(httpx_mock, client):
    """A missing practitioner rejects its rows; the lookup is cached globally."""
    mock_api_preflight(httpx_mock)
    mock_patient_lookup(httpx_mock, "MRN-1", "pat-1")
    mock_patient_lookup(httpx_mock, "MRN-2", "pat-2")
    # One registration, no repeat: a second GET would fail the test, proving
    # the cache spans patients.
    mock_practitioner_lookup(httpx_mock, "DOC-404", None)
    mock_ingest_endpoint(httpx_mock, _api_response(["LAB-2"]))
    mock_ingest_endpoint(httpx_mock, _api_response(["LAB-4"]))
    mock_transaction(httpx_mock, ["201 Created"], repeat=True)

    outcome = LabIngestionPipeline(client).ingest(
        [
            _result(lab_result_id="LAB-1", practitioner_id="DOC-404"),
            _result(lab_result_id="LAB-2"),
            _result(
                patient_identifier="MRN-2",
                lab_result_id="LAB-3",
                practitioner_id="DOC-404",
            ),
            _result(patient_identifier="MRN-2", lab_result_id="LAB-4"),
        ]
    )

    assert outcome.accepted == 2
    assert [(r.index, r.reason) for r in outcome.rejected] == [
        (0, "unknown practitioner 'DOC-404'"),
        (2, "unknown practitioner 'DOC-404'"),
    ]
    practitioner_lookups = [
        r for r in httpx_mock.get_requests() if "/Practitioner?" in str(r.url)
    ]
    assert len(practitioner_lookups) == 1


def test_fhir_error_on_encounter_lookup_aborts(httpx_mock, client):
    """Infrastructure trouble is not bad data: a lookup error aborts the run,
    wrapped in the library's own exception type per the documented contract."""
    mock_api_preflight(httpx_mock)
    mock_patient_lookup(httpx_mock, "MRN-1", "pat-1")
    mock_encounter_lookup(httpx_mock, "pat-1", "V-1", None, status_code=500)

    with pytest.raises(FHIRConnectionError, match="Encounter lookup 'V-1'"):
        LabIngestionPipeline(client).ingest(
            [_result(lab_result_id="LAB-1", encounter_id="V-1")]
        )


def test_row_validation_rejections(httpx_mock, client):
    """Content problems reject rows before any FHIR or API traffic."""
    mock_api_preflight(httpx_mock)
    mock_patient_lookup(httpx_mock, "MRN-1", "pat-1")
    mock_ingest_endpoint(httpx_mock, _api_response(["LAB-1"]))
    mock_transaction(httpx_mock, ["201 Created"])

    outcome = LabIngestionPipeline(client).ingest(
        [
            _result(lab_result_id="LAB-1"),
            _result(lab_result_id="LAB-2", value="   "),
            # "<5" is an upper limit: it belongs in reference_high.
            _result(lab_result_id="LAB-3", reference_low="<5"),
            _result(lab_result_id="LAB-4", status="bogus"),
            _result(lab_result_id="LAB-1", value="9.9"),  # duplicate id
            _result(lab_result_id="LAB 6"),  # space breaks the query string
            _result(lab_result_id="LAB-7", reference_high="1,000"),
        ]
    )

    assert outcome.accepted == 1
    assert [(r.index, r.stage) for r in outcome.rejected] == [
        (1, "validation"),
        (2, "validation"),
        (3, "validation"),
        (4, "validation"),
        (5, "validation"),
        (6, "validation"),
    ]
    reasons = [r.reason for r in outcome.rejected]
    assert reasons[0] == "value must be non-empty"
    assert reasons[1] == (
        "reference_low '<5' is an upper limit, so it belongs in reference_high"
    )
    assert "status must be one of" in reasons[2]
    assert reasons[3] == "duplicate lab_result_id (first used by row 0)"
    assert "lab_result_id may only contain" in reasons[4]
    # '1,000' is ambiguous (1.0 vs 1000) — rejected, never guessed at.
    assert reasons[5].startswith(
        "reference_high '1,000' is ambiguous: write numbers with a period as the "
        "decimal separator"
    )


def test_server_rejections_mapped_to_original_indices(httpx_mock, client):
    """The API's request-relative indexes come back input-relative."""
    mock_api_preflight(httpx_mock)
    mock_patient_lookup(httpx_mock, "MRN-1", "pat-1")
    # Input row 0 fails validation, so request row 0 is input row 1 and
    # request row 1 is input row 2 — the API rejects its row 1.
    mock_ingest_endpoint(
        httpx_mock,
        _api_response(
            ["LAB-2"],
            rejected=[
                {
                    "index": 1,
                    "lab_result_id": "LAB-3",
                    "reason": "collected_datetime must be YYYY-MM-DD or a full "
                    "ISO datetime with a timezone offset: '2025-03-18T08:15:00'",
                }
            ],
        ),
    )
    mock_transaction(httpx_mock, ["201 Created"])

    outcome = LabIngestionPipeline(client).ingest(
        [
            _result(lab_result_id="LAB-1", value=""),
            _result(lab_result_id="LAB-2"),
            _result(lab_result_id="LAB-3", collected_datetime="2025-03-18T08:15:00"),
        ]
    )

    assert outcome.accepted == 1
    server_rejection = next(r for r in outcome.rejected if r.stage == "server")
    assert server_rejection.index == 2  # input-relative, not the API's 1
    assert server_rejection.lab_result_id == "LAB-3"
    assert "timezone offset" in server_rejection.reason


def test_rerun_counts_skipped_existing(httpx_mock, client):
    """200s from conditional creates surface as skipped_existing, not created."""
    mock_api_preflight(httpx_mock)
    mock_patient_lookup(httpx_mock, "MRN-1", "pat-1")
    mock_ingest_endpoint(httpx_mock, _api_response(["LAB-1", "LAB-2"]))
    mock_transaction(httpx_mock, ["200 OK", "200 OK"])

    outcome = LabIngestionPipeline(client).ingest(
        [_result(lab_result_id="LAB-1"), _result(lab_result_id="LAB-2")]
    )

    assert outcome.accepted == 2
    assert outcome.created == 0
    assert outcome.skipped_existing == 2
    assert outcome.success
    assert "2 already present" in str(outcome)


def test_ingest_requires_lab_result_objects(client):
    """Raw CSV rows fail up front with a pointed message."""
    with pytest.raises(TypeError, match="not LabResult"):
        rows = [{"lab_result_id": "LAB-1"}]
        LabIngestionPipeline(client).ingest(rows)  # ty: ignore[invalid-argument-type]


def test_all_rows_rejected_skips_api_and_fhir(httpx_mock, client):
    """Nothing valid to send means no ingest call and no transaction."""
    mock_api_preflight(httpx_mock)

    outcome = LabIngestionPipeline(client).ingest([_result(value="")])

    assert outcome.accepted == 0
    assert outcome.persistence == []
    assert len(outcome.rejected) == 1
    paths = [str(r.url) for r in httpx_mock.get_requests()]
    assert all(
        "/ingest/lab-results" not in p and not p.endswith("/fhir/") for p in paths
    )


# --- CavellAPI.ingest_lab_results ---


def test_api_ingest_lab_results_retries_on_429(httpx_mock, client):
    """The shared 429 contract applies: Retry-After honoured, then success."""
    httpx_mock.add_response(
        method="POST",
        url=f"{API_URL}/ingest/lab-results",
        status_code=429,
        headers={"Retry-After": "0"},
        json={"detail": "rate limited"},
    )
    mock_ingest_endpoint(httpx_mock, _api_response(["LAB-1"]))

    body = client._api.ingest_lab_results(patient_id="pat-1", rows=[{"x": 1}])
    assert body["count"] == 1


def test_api_ingest_404_names_the_missing_route(httpx_mock, client):
    """A 404 explains the deployment predates lab ingestion."""
    httpx_mock.add_response(
        method="POST",
        url=f"{API_URL}/ingest/lab-results",
        status_code=404,
        json={"detail": "Not Found"},
    )

    with pytest.raises(CavellAPIError, match="predates structured lab ingestion"):
        client._api.ingest_lab_results(patient_id="pat-1", rows=[{"x": 1}])


def test_dataframe_style_rows_normalized():
    """Numbers and NaN from df.to_dict('records') don't break the contract:
    a numeric zero is a real result, floats become text, NaN is absent."""
    zero = LabResult(
        patient_identifier="MRN-1",
        test_name="Blasts",
        value=0.0,
        collected_datetime="2025-03-18",
        lab_result_id="LAB-1",
    )
    assert zero.value == "0.0"
    fancy = LabResult(
        patient_identifier="MRN-1",
        test_name="Potassium",
        value=4.2,
        collected_datetime="2025-03-18",
        lab_result_id="LAB-2",
        reference_low=3.5,
        reference_high=float("nan"),
    )
    assert fancy.value == "4.2"
    assert fancy.reference_high is None
    nan_value = LabResult(
        patient_identifier="MRN-1",
        test_name="eGFR",
        value=float("nan"),
        collected_datetime="2025-03-18",
        lab_result_id="LAB-3",
    )
    assert nan_value.value == ""  # rejected later as "value must be non-empty"


def test_european_decimal_bounds_coerced():
    """'3,5' can only be a decimal — coerced; grouping stays a rejection."""
    r = LabResult(
        patient_identifier="MRN-1",
        test_name="K",
        value="4.2",
        collected_datetime="2025-03-18",
        lab_result_id="LAB-1",
        reference_low="3,5",
        reference_high="5.0",
    )
    assert r.reference_low == 3.5
    assert r.reference_high == 5.0


def test_large_patient_is_chunked(httpx_mock, client, monkeypatch):
    """A patient over the API's row cap is sent in chunks, with server
    rejection indexes mapped back through the chunk offset."""
    from cavell_client import labs

    monkeypatch.setattr(labs, "_MAX_ROWS_PER_REQUEST", 2)
    mock_api_preflight(httpx_mock)
    mock_patient_lookup(httpx_mock, "MRN-1", "pat-1")
    # 5 rows -> chunks of 2/2/1; the third chunk's server rejection (its
    # request index 0) is input row 4.
    mock_ingest_endpoint(httpx_mock, _api_response(["LAB-1", "LAB-2"]))
    mock_ingest_endpoint(httpx_mock, _api_response(["LAB-3", "LAB-4"]))
    mock_ingest_endpoint(
        httpx_mock,
        _api_response(
            [], rejected=[{"index": 0, "lab_result_id": "LAB-5", "reason": "bad"}]
        ),
    )
    mock_transaction(httpx_mock, ["201 Created", "201 Created"], repeat=True)

    outcome = LabIngestionPipeline(client).ingest(
        [_result(lab_result_id=f"LAB-{i}") for i in range(1, 6)]
    )

    ingest_calls = [
        r
        for r in httpx_mock.get_requests()
        if str(r.url).endswith("/ingest/lab-results")
    ]
    assert len(ingest_calls) == 3
    assert outcome.accepted == 4
    [rejection] = outcome.rejected
    assert rejection.index == 4  # input-relative, not the chunk's 0
    assert rejection.stage == "server"


def test_failed_transaction_rows_are_not_counted_accepted(httpx_mock, client):
    """A wholesale transaction failure must not print a success headline."""
    mock_api_preflight(httpx_mock)
    mock_patient_lookup(httpx_mock, "MRN-1", "pat-1")
    mock_ingest_endpoint(httpx_mock, _api_response(["LAB-1", "LAB-2"]))
    httpx_mock.add_response(
        method="POST",
        url=f"{FHIR}/",
        status_code=500,
        json={"resourceType": "OperationOutcome"},
    )

    outcome = LabIngestionPipeline(client).ingest(
        [_result(lab_result_id="LAB-1"), _result(lab_result_id="LAB-2")]
    )

    assert outcome.accepted == 0
    assert not outcome.success
    [(_, persist)] = outcome.persistence
    assert persist.status == "failed"
    assert "0/2 rows accepted" in str(outcome)


def test_negative_retry_after_is_floored(httpx_mock, client):
    """A clock-skewed proxy's 'Retry-After: -1' must not crash time.sleep."""
    httpx_mock.add_response(
        method="POST",
        url=f"{API_URL}/ingest/lab-results",
        status_code=429,
        headers={"Retry-After": "-1"},
        json={"detail": "rate limited"},
    )
    mock_ingest_endpoint(httpx_mock, _api_response(["LAB-1"]))

    body = client._api.ingest_lab_results(patient_id="pat-1", rows=[{"x": 1}])
    assert body["count"] == 1


# --- value spellings, reference-range formats, notes ---


@pytest.mark.parametrize(
    ("raw", "sent"),
    [
        ("≤5", "<=5"),
        ("⩽ 5", "<=5"),
        ("=<5", "<=5"),
        ("< =5", "<=5"),
        ("≥60", ">=60"),
        ("⩾60", ">=60"),
        ("=> 60", ">=60"),
        ("> = 60", ">=60"),
        ("≤0,5", "<=0,5"),  # the API reads the decimal comma
        # Already what the API reads, or text: left exactly as given.
        ("<5", "<5"),
        ("<= 5", "<= 5"),
        (">=60", ">=60"),
        ("≥ 5 mmol/L", "≥ 5 mmol/L"),
        ("≤ 3 maanden", "≤ 3 maanden"),
        ("Negatief", "Negatief"),
    ],
)
def test_comparator_spellings_normalized(raw, sent):
    """Other spellings of <= and >= become the ones the API reads, but only
    in front of a plain number: a text result stays verbatim."""
    assert _result(value=raw).value == sent


@pytest.mark.parametrize(
    ("low", "high", "expected"),
    [
        # Numbers, as before.
        (3.5, 5.1, (3.5, 5.1)),
        ("3,5", "5,1", (3.5, 5.1)),
        # A limit on its own side: the symbol is dropped, the number kept.
        (None, "<5", (None, 5.0)),
        (None, "<= 5", (None, 5.0)),
        (None, "≤5", (None, 5.0)),
        (">60", None, (60.0, None)),
        (">= 60", None, (60.0, None)),
        ("≥60", None, (60.0, None)),
        ("> 0,5", None, (0.5, None)),
        (">60", "<120", (60.0, 120.0)),
        ("3.5", "<5", (3.5, 5.0)),
    ],
)
def test_reference_numbers_and_limits(low, high, expected):
    from cavell_client.labs import _reference_range

    reference = _reference_range(_result(reference_low=low, reference_high=high))
    assert (reference.low, reference.high) == expected
    assert reference.problem is None
    assert reference.text is None


@pytest.mark.parametrize(
    ("low", "high", "field", "text"),
    [
        ("Negatief", None, "reference_low", "Negatief"),
        (None, "neg", "reference_high", "neg"),
        # A range in one field is not split: it is text.
        ("3.5-5.1", None, "reference_low", "3.5-5.1"),
        (None, "<5 mg/L", "reference_high", "<5 mg/L"),
    ],
)
def test_text_reference_bound_is_a_text_range(low, high, field, text):
    from cavell_client.labs import _content_problem, _reference_range

    result = _result(reference_low=low, reference_high=high)
    reference = _reference_range(result)
    assert (reference.low, reference.high) == (None, None)
    assert (reference.text_field, reference.text) == (field, text)
    assert _content_problem(result) is None


@pytest.mark.parametrize(
    ("low", "high", "reason"),
    [
        (
            "<5",
            None,
            "reference_low '<5' is an upper limit, so it belongs in reference_high",
        ),
        (
            None,
            ">60",
            "reference_high '>60' is a lower limit, so it belongs in reference_low",
        ),
        (
            "1,000",
            None,
            "reference_low '1,000' is ambiguous: write numbers with a period",
        ),
        (None, "<1,000", "reference_high '<1,000' is ambiguous"),
        ("1.234,5", None, "reference_low '1.234,5' is ambiguous"),
        ("150 000", None, "reference_low '150 000' is ambiguous"),
        (
            "Negatief",
            "neg",
            "reference_low 'Negatief' and reference_high 'neg': text is accepted "
            "in only one of reference_low and reference_high",
        ),
        ("see report", 5.1, "reference_low 'see report' and reference_high '5.1'"),
        (0.0, "Negatief", "reference_low '0' and reference_high 'Negatief'"),
    ],
)
def test_reference_rejections(low, high, reason):
    from cavell_client.labs import _content_problem

    problem = _content_problem(_result(reference_low=low, reference_high=high))
    assert problem is not None
    assert reason in problem


# --- decimal_separator ---


@pytest.mark.parametrize(
    ("separator", "value", "sent"),
    [
        (",", "0,014", "0.014"),
        (",", "1.234,5", "1234.5"),
        (",", "1,000", "1.000"),  # digits kept as written: precision survives
        (",", "<0,5", "<0.5"),
        (",", ">= 1.000", ">=1000"),
        (",", "≤0,014", "<=0.014"),
        (",", "12", "12"),
        (",", "Negatief", "Negatief"),
        (".", "150,000", "150000"),
        (".", "1,234.5", "1234.5"),
        (".", "<0.5", "<0.5"),
        (".", "No growth", "No growth"),
        # Without a declared separator the value is sent as given; the API
        # reads '6,4' and rejects '1,000' as ambiguous itself.
        (None, "6,4", "6,4"),
        (None, "1,000", "1,000"),
    ],
)
def test_decimal_separator_value_sent(separator, value, sent):
    from cavell_client.labs import _content_problem, _value_for_api

    result = _result(value=value, decimal_separator=separator)
    assert _content_problem(result) is None
    assert _value_for_api(result) == sent


@pytest.mark.parametrize(
    ("separator", "low", "high", "expected"),
    [
        (",", "0,010", "0,014", (0.010, 0.014)),
        (",", "1.000", "1.500,5", (1000.0, 1500.5)),
        (",", None, "<0,014", (None, 0.014)),
        (".", "150,000", "450,000", (150000.0, 450000.0)),
        (".", ">1,000", None, (1000.0, None)),
    ],
)
def test_decimal_separator_bounds(separator, low, high, expected):
    from cavell_client.labs import _reference_range

    result = _result(
        reference_low=low, reference_high=high, decimal_separator=separator
    )
    reference = _reference_range(result)
    assert reference.problem is None
    assert (reference.low, reference.high) == expected


@pytest.mark.parametrize(
    ("separator", "fields", "reason"),
    [
        (
            ",",
            {"value": "3.5"},
            "value '3.5' is not a number written with decimal_separator=','",
        ),
        (",", {"value": "<3.5"}, "value '<3.5' is not a number written with"),
        (",", {"value": "1,2,3"}, "value '1,2,3' is not a number written with"),
        (
            ".",
            {"value": "6,4"},
            "value '6,4' is not a number written with decimal_separator='.'",
        ),
        (
            ",",
            {"reference_low": "3.5"},
            "reference_low '3.5' is not a number written with",
        ),
        (
            ".",
            {"reference_high": "<5,1"},
            "reference_high '<5,1' is not a number written with",
        ),
    ],
)
def test_decimal_separator_mismatch_rejected(separator, fields, reason):
    from cavell_client.labs import _content_problem

    # A whole number, valid in either format, unless the case is the value.
    fields = {"value": "4", **fields}
    problem = _content_problem(_result(decimal_separator=separator, **fields))
    assert problem is not None
    assert problem.startswith(reason)


def test_decimal_separator_leaves_numbers_given_as_numbers_alone():
    """A float, int or Decimal is a number already, whatever the export's text
    format: it is sent and stored as that number."""
    from decimal import Decimal

    from cavell_client.labs import _content_problem, _value_for_api

    for value, sent in [(3.5, "3.5"), (12, "12"), (Decimal("0.0140"), "0.0140")]:
        result = _result(
            value=value,
            reference_low=Decimal("0.010"),
            reference_high=1.5,
            decimal_separator=",",
        )
        assert _content_problem(result) is None
        assert _value_for_api(result) == sent
        assert (result.reference_low, result.reference_high) == (0.010, 1.5)


def test_decimal_separator_invalid_raises():
    with pytest.raises(ValueError, match="decimal_separator must be ',' or '.'"):
        _result(decimal_separator=";")
    assert _result(decimal_separator="").decimal_separator is None


def test_decimal_separator_as_a_from_rows_default():
    rows = [
        {
            "id": "LAB-1",
            "mrn": "MRN-1",
            "test": "Troponin T",
            "val": "0,014",
            "hi": "0,014",
            "at": "2025-03-18",
        },
    ]
    [result] = LabResult.from_rows(
        rows,
        columns={
            "lab_result_id": "id",
            "patient_identifier": "mrn",
            "test_name": "test",
            "value": "val",
            "reference_high": "hi",
            "collected_datetime": "at",
        },
        decimal_separator=",",
    )
    assert result.decimal_separator == ","
    assert result.reference_high == 0.014


@pytest.mark.parametrize(
    ("value", "kind"),
    [
        ("212", "number"),
        ("-0.3", "number"),
        ("6,4", "number"),
        ("<5", "number"),
        ("< 5", "number"),
        (">=60", "number"),
        ("<0,5", "number"),
        ("1,234", "ambiguous"),
        ("1.234,5", "ambiguous"),
        ("150 000", "ambiguous"),
        ("< 1,000", "ambiguous"),
        ("Negatief", "text"),
        ("++", "text"),
        ("-", "text"),
        ("1:160", "text"),
        ("5.2 H", "text"),
        ("< 5.0 mmol/L", "text"),
        ("=<", "text"),
    ],
)
def test_value_kind_mirrors_the_api(value, kind):
    from cavell_client.labs import _value_kind

    assert _value_kind(value) == kind


def _ingest_request_rows(httpx_mock):
    request = next(
        r
        for r in httpx_mock.get_requests()
        if str(r.url).endswith("/ingest/lab-results")
    )
    return json.loads(request.content)["rows"]


def test_ingest_sends_reference_limits_and_declared_decimals(
    httpx_mock, client, caplog
):
    """Limits reach the API as numbers on their own side, declared decimal
    commas as periods; a text bound is left out without rejecting the row."""
    ids = ["LAB-1", "LAB-2", "LAB-3", "LAB-4", "LAB-5"]
    mock_api_preflight(httpx_mock)
    mock_patient_lookup(httpx_mock, "MRN-1", "pat-1")
    mock_ingest_endpoint(httpx_mock, _api_response(ids))
    mock_transaction(httpx_mock, ["201 Created"] * len(ids))

    outcome = LabIngestionPipeline(client).ingest(
        [
            _result(lab_result_id="LAB-1", value="3", unit="mg/L", reference_high="<5"),
            _result(
                lab_result_id="LAB-2", value="70", unit="mL/min", reference_low=">60"
            ),
            _result(
                lab_result_id="LAB-3",
                test_name="Troponin T",
                value="0,021",
                unit="ug/L",
                reference_high="0,014",
                decimal_separator=",",
            ),
            _result(
                lab_result_id="LAB-4",
                value="Negatief",
                unit=None,
                reference_low="Negatief",
            ),
            _result(
                lab_result_id="LAB-5", value="≤5", unit="mg/L", reference_high="10"
            ),
        ]
    )

    assert outcome.rejected == []
    assert outcome.accepted == 5
    rows = {r["lab_result_id"]: r for r in _ingest_request_rows(httpx_mock)}
    assert rows["LAB-1"]["reference_high"] == 5.0
    assert "reference_low" not in rows["LAB-1"]
    assert rows["LAB-2"]["reference_low"] == 60.0
    assert "reference_high" not in rows["LAB-2"]
    assert rows["LAB-3"]["value"] == "0.021"
    assert rows["LAB-3"]["reference_high"] == 0.014
    assert "reference_low" not in rows["LAB-4"]
    assert "reference_high" not in rows["LAB-4"]
    assert rows["LAB-4"]["reference_text"] == "Negatief"
    assert rows["LAB-5"]["value"] == "<=5"
    assert all("reference_text" not in rows[i] for i in ("LAB-1", "LAB-2", "LAB-3"))

    # The canned response is an older deployment's: it kept no text range.
    notes = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
    assert notes == [
        "1 lab result(s): this Prism deployment stores only numeric reference "
        "ranges, so a text range is left out; the result itself is stored. Prism "
        "versions that support it keep the text as referenceRange.text",
        "  lab_result LAB-4 patient=MRN-1 row=3: reference_low 'Negatief'",
    ]


def test_text_range_stored_by_the_deployment_gets_no_warning(
    httpx_mock, client, caplog
):
    mock_api_preflight(httpx_mock)
    mock_patient_lookup(httpx_mock, "MRN-1", "pat-1")
    mock_ingest_endpoint(
        httpx_mock, _api_response(["LAB-1"], reference_texts={"LAB-1": "Negatief"})
    )
    mock_transaction(httpx_mock, ["201 Created"])

    outcome = LabIngestionPipeline(client).ingest(
        [_result(value="Positief", unit=None, reference_high="Negatief")]
    )

    assert outcome.accepted == 1
    [row] = _ingest_request_rows(httpx_mock)
    assert row["reference_text"] == "Negatief"
    assert "reference_high" not in row
    assert [r for r in caplog.records if r.levelname == "WARNING"] == []


def test_no_text_range_note_for_a_row_the_api_rejected(httpx_mock, client, caplog):
    """A row the API rejects is reported by its rejection only."""
    mock_api_preflight(httpx_mock)
    mock_patient_lookup(httpx_mock, "MRN-1", "pat-1")
    mock_ingest_endpoint(
        httpx_mock,
        _api_response(
            [], rejected=[{"index": 0, "lab_result_id": "LAB-1", "reason": "bad"}]
        ),
    )

    outcome = LabIngestionPipeline(client).ingest(
        [_result(value="Positief", unit=None, reference_low="Negatief")]
    )

    assert [r.stage for r in outcome.rejected] == ["server"]
    assert [r for r in caplog.records if r.levelname == "WARNING"] == []


def test_notes_grouped_for_text_values(httpx_mock, client, caplog):
    """Values that will be stored as text are reported once per kind, with a
    count and the first rows — not one line per row."""
    count = 8
    ids = [f"LAB-{i}" for i in range(count)]
    mock_api_preflight(httpx_mock)
    mock_patient_lookup(httpx_mock, "MRN-1", "pat-1")
    mock_ingest_endpoint(httpx_mock, _api_response(ids))
    mock_transaction(httpx_mock, ["201 Created"] * count)

    results = [
        _result(lab_result_id=f"LAB-{i}", value="Negative", unit="IU/mL")
        for i in range(count - 2)
    ]
    results.append(_result(lab_result_id="LAB-6", value="< 5.0 mmol/L", unit=None))
    results.append(
        _result(
            lab_result_id="LAB-7",
            value="5.2 H",
            unit=None,
            reference_low=3.5,
            reference_high=5.1,
        )
    )
    outcome = LabIngestionPipeline(client).ingest(results)

    assert outcome.rejected == []
    notes = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
    assert notes[0].startswith("2 lab result(s): the value is not a plain number")
    assert notes[1] == "  lab_result LAB-6 patient=MRN-1 row=6: value '< 5.0 mmol/L'"
    assert notes[2] == "  lab_result LAB-7 patient=MRN-1 row=7: value '5.2 H'"
    assert notes[3].startswith("6 lab result(s): the value is text, so its unit")
    assert notes[4] == (
        "  lab_result LAB-0 patient=MRN-1 row=0: value 'Negative', unit 'IU/mL'"
    )
    assert notes[9] == "  ... and 1 more"
    assert notes[10].startswith("1 lab result(s): the value is text, so its reference")
    assert notes[11] == (
        "  lab_result LAB-7 patient=MRN-1 row=7: value '5.2 H', range 3.5..5.1"
    )
    assert len(notes) == 12


def test_no_notes_for_numbers_or_plain_text(httpx_mock, client, caplog):
    """A number, a comparator value and an ordinary text result carry no note."""
    ids = ["LAB-1", "LAB-2", "LAB-3"]
    mock_api_preflight(httpx_mock)
    mock_patient_lookup(httpx_mock, "MRN-1", "pat-1")
    mock_ingest_endpoint(httpx_mock, _api_response(ids))
    mock_transaction(httpx_mock, ["201 Created"] * 3)

    LabIngestionPipeline(client).ingest(
        [
            _result(lab_result_id="LAB-1", reference_low=3.5, reference_high=5.1),
            _result(lab_result_id="LAB-2", value="<5", reference_high=5.0),
            _result(lab_result_id="LAB-3", value="No growth", unit=None),
        ]
    )
    assert [r for r in caplog.records if r.levelname == "WARNING"] == []


def test_no_notes_for_rows_rejected_later(httpx_mock, client, caplog):
    """A row rejected at the reference stage is reported by its rejection only."""
    mock_api_preflight(httpx_mock)
    mock_patient_lookup(httpx_mock, "MRN-9", None)

    outcome = LabIngestionPipeline(client).ingest(
        [_result(patient_identifier="MRN-9", value="Negatief", reference_low="neg")]
    )

    assert [r.stage for r in outcome.rejected] == ["reference"]
    assert [r for r in caplog.records if r.levelname == "WARNING"] == []


def test_decimal_bounds_from_a_database_are_numbers():
    """NUMERIC columns arrive as Decimal; they are numbers, not text."""
    from decimal import Decimal

    from cavell_client.labs import _content_problem

    result = _result(reference_low=Decimal("3.50"), reference_high=Decimal("5.1"))
    assert (result.reference_low, result.reference_high) == (3.5, 5.1)
    assert _content_problem(result) is None
    assert _result(reference_low=Decimal("NaN")).reference_low is None


# --- regressions from review ---


@pytest.mark.parametrize(
    ("separator", "fields"),
    [
        (",", {"value": "0.014"}),
        (",", {"value": "<0.014"}),
        (",", {"value": "-0.500"}),
        (",", {"value": "00.123"}),
        (".", {"value": "0,014"}),
        (",", {"reference_high": "0.014"}),
        (",", {"reference_high": "<0.014"}),
        (".", {"reference_low": "0,500"}),
    ],
)
def test_leading_zero_group_is_never_thousands_grouping(separator, fields):
    """'0.014' with ',' declared is a mismatch, not fourteen."""
    from cavell_client.labs import _content_problem

    fields = {"value": "4", **fields}
    problem = _content_problem(_result(decimal_separator=separator, **fields))
    assert problem is not None
    assert "is not a number written with decimal_separator" in problem


@pytest.mark.parametrize(
    ("value", "separator"),
    [
        ("≥1.2.3", None),
        ("≤01.02.2024", None),
        ("=>5.", None),
        ("≥1,000", None),  # ambiguous without a declared separator: left alone
        ("≤3.5", ","),  # not a number in the declared format
    ],
)
def test_comparator_spelling_kept_when_no_number_follows(value, separator):
    assert _result(value=value, decimal_separator=separator).value == value


def test_comparator_spelling_rewritten_for_a_declared_format_number():
    assert _result(value="≤0,014", decimal_separator=",").value == "<=0,014"
    assert _result(value="≥1,000", decimal_separator=".").value == ">=1,000"


@pytest.mark.parametrize(
    ("low", "high", "expected"),
    [(None, "< =5", (None, 5.0)), ("> = 60", None, (60.0, None))],
)
def test_spaced_comparators_in_reference_fields(low, high, expected):
    from cavell_client.labs import _reference_range

    reference = _reference_range(_result(reference_low=low, reference_high=high))
    assert reference.problem is None
    assert (reference.low, reference.high) == expected


def test_decimal_separator_cannot_be_a_column():
    with pytest.raises(ValueError, match="describes the whole feed"):
        LabResult.from_rows(
            [{"id": "L", "mrn": "M", "t": "K", "v": "4", "at": "2025-03-18", "s": ","}],
            columns={
                "lab_result_id": "id",
                "patient_identifier": "mrn",
                "test_name": "t",
                "value": "v",
                "collected_datetime": "at",
                "decimal_separator": "s",
            },
        )


def test_invalid_decimal_separator_default_fails_before_any_row():
    with pytest.raises(ValueError, match="decimal_separator must be ',' or '.'"):
        LabResult.from_rows(
            [],
            columns={
                "lab_result_id": "id",
                "patient_identifier": "mrn",
                "test_name": "t",
                "value": "v",
                "collected_datetime": "at",
            },
            decimal_separator="comma",
        )


def test_float_in_exponent_form_is_a_number():
    from cavell_client.labs import _value_for_api, _value_kind

    for separator in (None, ",", "."):
        result = _result(value=1.5e-05, decimal_separator=separator)
        assert _value_kind(_value_for_api(result)) == "number"
        assert float(_value_for_api(result)) == 1.5e-05


def test_rejection_message_numbers_are_readable():
    from cavell_client.labs import _content_problem

    problem = _content_problem(
        _result(reference_low=1234567.0, reference_high="Negatief")
    )
    assert problem is not None
    assert "reference_low '1234567'" in problem


def test_no_notes_for_rows_of_a_refused_bundle(httpx_mock, client, caplog):
    """A row whose bundle the FHIR server refused is reported by that
    failure; a note on what it would have lost is noise."""
    mock_api_preflight(httpx_mock)
    mock_patient_lookup(httpx_mock, "MRN-1", "pat-1")
    mock_ingest_endpoint(httpx_mock, _api_response(["LAB-1"]))
    httpx_mock.add_response(
        method="POST",
        url=f"{FHIR}/",
        status_code=422,
        json={"resourceType": "OperationOutcome", "issue": []},
    )

    outcome = LabIngestionPipeline(client).ingest(
        [_result(value="Negatief", unit="IU/mL")]
    )

    assert not outcome.success
    notes = [r.getMessage() for r in caplog.records if r.name == "cavell_client.labs"]
    assert not any(n.startswith("1 lab result(s)") for n in notes)
