"""Shared test helpers."""

API_URL = "https://qa.prism.cavell.app/api"


def mock_fhir_auth(httpx_mock):
    """Add FHIR auth token mock."""
    httpx_mock.add_response(
        method="POST",
        url="http://localhost:8080/auth/token",
        json={"access_token": "fhir-token"},
    )


def mock_api_preflight(httpx_mock):
    """Mock the key-validating GET /key/info pre-flight used by extract()."""
    httpx_mock.add_response(
        method="GET",
        url=f"{API_URL}/key/info",
        json={"valid": True},
        repeat=True,
    )


def mock_fhir_preflight(httpx_mock, base_url="http://localhost:8080/fhir"):
    """Mock the GET /metadata pre-flight CavellClient runs at construction."""
    httpx_mock.add_response(
        method="GET",
        url=f"{base_url}/metadata",
        json={"resourceType": "CapabilityStatement", "status": "active"},
        repeat=True,
    )


def mock_no_existing_patients(httpx_mock, base_url="http://localhost:8080/fhir"):
    """Mock the patient lookups seed() and extract() make: nobody is in FHIR
    yet under any identifier.

    A prefix match, so a test that wants a patient to exist registers that
    lookup's exact URL — exact registrations win.
    """
    prefix = f"{base_url}/Patient?identifier="
    if not any(r["url_prefix"] == prefix for r in httpx_mock._responses):
        httpx_mock.add_response(
            method="GET",
            url_prefix=prefix,
            json={"resourceType": "Bundle", "entry": []},
            repeat=True,
        )


def mock_related_documents(
    httpx_mock, patient_fhir_id, provenance=(), repeat=True, status_code=200
):
    """Mock the document-provenance query that classifies split context.

    provenance: (date, [refs...]) pairs, one per already-processed document —
    e.g. ``[("2024-06-01", ["Condition/c-1"])]`` marks Condition/c-1 as
    knowledge that only arrived on 2024-06-01. An empty list means the patient
    has no processed documents, so nothing is dated and everything reads as
    past.
    """
    httpx_mock.add_response(
        method="GET",
        url=(
            f"http://localhost:8080/fhir/DocumentReference?patient={patient_fhir_id}"
            f"&identifier=urn%3Acavell%3Adocument%7C&_elements=date%2Ccontext"
            f"&_count=1000"
        ),
        json={
            "resourceType": "Bundle",
            "entry": [
                {
                    "resource": {
                        "resourceType": "DocumentReference",
                        "date": date,
                        "context": {
                            "related": [{"reference": ref} for ref in refs],
                        },
                    }
                }
                for date, refs in provenance
            ],
        },
        status_code=status_code,
        replace=True,
        repeat=repeat,
    )


def mock_watermark(
    httpx_mock, patient_fhir_id, date=None, repeat=True, status_code=200
):
    """Mock the newest-document-date query for a patient.

    date=None → no processed documents (empty bundle). Replaces any
    previously registered watermark for the same patient (the shared
    extract-plumbing helper registers an empty one).
    """
    entry = (
        []
        if date is None
        else [{"resource": {"resourceType": "DocumentReference", "date": date}}]
    )
    httpx_mock.add_response(
        method="GET",
        url=(
            f"http://localhost:8080/fhir/DocumentReference?patient={patient_fhir_id}"
            f"&identifier=urn%3Acavell%3Adocument%7C&_sort=-date&_count=1"
            f"&_elements=date"
        ),
        json={"resourceType": "Bundle", "entry": entry},
        status_code=status_code,
        replace=True,
        repeat=repeat,
    )


def load_table(conn, rows: list[dict[str, str]], table: str = "notes") -> None:
    """Create ``table`` in a sqlite3 connection with the rows' columns (all
    TEXT) and insert them. Blank cells become NULL — what a real database
    export would hold."""
    cols = list(rows[0])
    conn.execute(f"CREATE TABLE {table} ({', '.join(f'{c} TEXT' for c in cols)})")
    conn.executemany(
        f"INSERT INTO {table} VALUES ({', '.join('?' for _ in cols)})",
        [tuple(r[c] or None for c in cols) for r in rows],
    )
    conn.commit()
