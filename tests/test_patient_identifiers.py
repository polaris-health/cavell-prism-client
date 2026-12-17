"""A patient is found by any identifier it carries, whatever the system.

A hospital can know one patient under several numbers — the current one and
the ones it replaced — and keep them all on the FHIR Patient resource next to
the ``urn:cavell:patient`` identifier seeding writes. Notes and lab results
exported under any of those numbers belong to that one patient.

The FHIR server and the Prism API are in-memory fakes with real state
(tests/fakes.py); the pipelines' own code runs unchanged, and the fake applies
the client's own matching rule (``index_patients``) to what it stores.
"""

import logging
import sqlite3
import threading

import pytest

import cavell_client.ingestion as ingestion_module
from cavell_client import (
    DatabaseSource,
    Document,
    IngestionPipeline,
    LabIngestionPipeline,
    LabResult,
    Organization,
    Patient,
)
from cavell_client.fhir import IDENTIFIER_SYSTEM
from tests.fakes import OTHER_SYSTEM, fake_client

NOTE_COLUMNS = ("note_id", "patient_id", "patient_name", "note_date", "note_text")
DOCUMENT_MAPPING = {
    "document_id": "note_id",
    "patient_identifier": "patient_id",
    "date": "note_date",
    "text": "note_text",
}
PATIENT_MAPPING = {"name": "patient_name"}


@pytest.fixture(autouse=True)
def _no_backoff(monkeypatch):
    monkeypatch.setattr(ingestion_module.time, "sleep", lambda s: None)


@pytest.fixture
def client():
    return fake_client()


@pytest.fixture
def conn():
    connection = sqlite3.connect(":memory:")
    connection.execute(f"CREATE TABLE notes ({', '.join(NOTE_COLUMNS)})")
    yield connection
    connection.close()


def _insert(conn, *notes):
    """``(note_id, patient_id, note_date)`` or ``(..., note_text)`` rows."""
    conn.executemany(
        "INSERT INTO notes VALUES (?, ?, ?, ?, ?)",
        [
            (
                note_id,
                patient_id,
                f"Name of {patient_id}",
                note_date,
                text[0] if text else f"Clinical note {note_id} for {patient_id}.",
            )
            for note_id, patient_id, note_date, *text in notes
        ],
    )
    conn.commit()


def _pipeline(client, patients=(), **kwargs):
    pipeline = IngestionPipeline(client, default_organization="ORG-1", **kwargs)
    pipeline.seed(
        organizations=[Organization(identifier="ORG-1", name="General Hospital")],
        patients=[
            p if isinstance(p, Patient) else Patient(identifier=p) for p in patients
        ],
    )
    return pipeline


def _run_database(client, conn, **kwargs):
    return _pipeline(client, **kwargs.pop("pipeline", {})).extract_from_database(
        DatabaseSource(conn, table="notes"),
        columns=DOCUMENT_MAPPING,
        patient_columns=PATIENT_MAPPING,
        **kwargs,
    )


def _document(document_id, patient, date="2024-03-01", text=None):
    return Document(
        text=text or f"Clinical note {document_id} for {patient}, long enough.",
        patient_identifier=patient,
        date=date,
        document_id=document_id,
    )


def _existing_patient(client, identifier="MRN-1", **other_identifiers):
    """Seed ``identifier`` and give it the identifiers another system would
    add, as ``value=use`` pairs. Returns the patient's FHIR id."""
    _pipeline(client, patients=[identifier])
    fhir_id = client._fhir.ids[(IDENTIFIER_SYSTEM, identifier)]
    for value, use in other_identifiers.items():
        client._fhir.add_patient_identifier(identifier, value, use=use)
    return fhir_id


class TestDatabaseExtraction:
    def test_note_under_a_former_number_goes_to_the_existing_patient(
        self, client, conn
    ):
        _insert(conn, ("n1", "MRN-1", "2024-01-10"))
        _run_database(client, conn)
        fhir_id = client._fhir.add_patient_identifier("MRN-1", "H-0050", use="old")
        client._fhir.add_patient_identifier("MRN-1", "H-0100", use="official")
        _insert(conn, ("n2", "H-0050", "2024-02-10"), ("n3", "H-0100", "2024-02-11"))

        report = _run_database(client, conn)

        assert report.success
        assert report.already_extracted == 1
        assert report.extracted == 2
        assert list(client._fhir.patients) == [fhir_id]  # nobody was created
        assert set(client._fhir.documents) == {
            (fhir_id, "n1"),
            (fhir_id, "n2"),
            (fhir_id, "n3"),
        }

    def test_rerun_skips_what_was_extracted_under_another_number(self, client, conn):
        _existing_patient(client, **{"H-0050": "old"})
        _insert(conn, ("n1", "MRN-1", "2024-01-10"), ("n2", "H-0050", "2024-02-10"))
        _run_database(client, conn)
        client._api.extracted.clear()

        report = _run_database(client, conn)

        assert report.already_extracted == 2
        assert client._api.extracted == []

    def test_two_numbers_of_one_patient_are_one_timeline(
        self, client, conn, monkeypatch
    ):
        """Documents of one patient extract one after another: each sees what
        the previous one persisted. Two numbers must not become two workers."""
        fhir_id = _existing_patient(client, **{"H-0050": "old"})
        _insert(
            conn,
            *((f"a{n}", "MRN-1", f"2024-01-{n + 10}") for n in range(4)),
            *((f"b{n}", "H-0050", f"2024-01-{n + 10}") for n in range(4)),
            ("c1", "MRN-2", "2024-01-10"),
        )
        lock = threading.Lock()
        active: dict[str, int] = {}
        overlapped: set[str] = set()
        original = client._api.extract_raw

        def extract_raw(**kw):
            patient = kw["patient_id"]
            with lock:
                active[patient] = active.get(patient, 0) + 1
                if active[patient] > 1:
                    overlapped.add(patient)
            threading.Event().wait(0.02)  # hold the slot; time.sleep is stubbed
            try:
                return original(**kw)
            finally:
                with lock:
                    active[patient] -= 1

        monkeypatch.setattr(client._api, "extract_raw", extract_raw)

        report = _run_database(client, conn, pipeline={"max_concurrency": 8})

        assert report.extracted == 9
        assert overlapped == set()
        both = [d for d in client._api.extracted if d[0] in "ab"]
        assert [d[1] for d in both] == sorted(d[1] for d in both)  # by date
        assert len({p for p, _ in client._fhir.documents}) == 2
        assert sum(p == fhir_id for p, _ in client._fhir.documents) == 8

    def test_backdated_note_under_a_former_number_is_out_of_order(self, client, conn):
        """The patient's newest document counts whichever number filed it."""
        _existing_patient(client, **{"H-0050": "old"})
        _insert(conn, ("n1", "MRN-1", "2024-06-01"))
        _run_database(client, conn)
        _insert(conn, ("n2", "H-0050", "2024-01-01"))
        outcomes = []

        _run_database(client, conn, on_batch=outcomes.extend)

        assert [(o.document_id, o.success, o.out_of_order) for o in outcomes] == [
            ("n2", True, True)
        ]

    def test_document_id_used_under_two_numbers_is_extracted_once(self, client, conn):
        """Document ids are unique per patient — across all its numbers."""
        fhir_id = _existing_patient(client, **{"H-0050": "old"})
        _insert(
            conn,
            ("n1", "H-0050", "2024-01-10"),
            ("n1", "MRN-1", "2024-01-10"),
            ("n2", "MRN-1", "2024-01-11"),
        )

        report = _run_database(client, conn, batch_size=1)

        assert report.extracted == 2
        assert sorted(client._api.extracted) == ["n1", "n2"]
        assert set(client._fhir.documents) == {(fhir_id, "n1"), (fhir_id, "n2")}
        assert report.already_extracted == 0
        [rejection] = report.rejected
        assert rejection.category == "data"
        assert rejection.patient_identifier == "MRN-1"
        assert "'H-0050' identifies the same patient" in rejection.reason

    def test_copy_of_a_note_under_another_number_is_not_extracted_twice(
        self, client, conn
    ):
        _existing_patient(client, **{"H-0050": "old"})
        text = "Same note, exported once per patient number."
        _insert(
            conn,
            ("n1", "MRN-1", "2024-01-10", text),
            ("n2", "H-0050", "2024-01-10", text),
        )

        report = _run_database(client, conn)

        assert report.extracted == 1
        assert report.duplicates_skipped == 1

    def test_number_carried_by_two_patients_is_rejected_not_guessed(
        self, client, conn, tmp_path
    ):
        first = _existing_patient(client, "MRN-1", **{"H-0050": "old"})
        _pipeline(client, patients=["MRN-2"])
        second = client._fhir.add_patient_identifier("MRN-2", "H-0050", use="old")
        _insert(
            conn,
            ("n1", "H-0050", "2024-01-10"),
            ("n2", "MRN-1", "2024-01-11"),
            ("n3", "H-0050", "2024-01-12"),
        )

        report = _run_database(client, conn, batch_size=1)

        assert client._api.extracted == ["n2"]
        assert set(client._fhir.patients) == {first, second}  # no third patient
        assert [(r.document_id, r.category) for r in report.rejected] == [
            ("n1", "reference"),
            ("n3", "reference"),
        ]
        reason = report.rejected[0].reason
        assert "patient identifier 'H-0050' matches 2 patients" in reason
        assert first in reason and second in reason

    def test_number_that_is_a_patients_own_identifier_means_that_patient(
        self, client, conn
    ):
        """MRN-2 is patient 2's urn:cavell:patient identifier; that patient 1
        also carries it as a former number does not redirect patient 2's
        notes."""
        _pipeline(client, patients=["MRN-1", "MRN-2"])
        client._fhir.add_patient_identifier("MRN-1", "MRN-2", use="old")
        second = client._fhir.ids[(IDENTIFIER_SYSTEM, "MRN-2")]
        _insert(conn, ("n1", "MRN-2", "2024-01-10"))

        report = _run_database(client, conn)

        assert report.success
        assert set(client._fhir.documents) == {(second, "n1")}

    def test_unknown_number_still_creates_the_patient(self, client, conn):
        _existing_patient(client, **{"H-0050": "old"})
        _insert(conn, ("n1", "MRN-9", "2024-01-10"))

        report = _run_database(client, conn)

        assert report.success
        assert (IDENTIFIER_SYSTEM, "MRN-9") in client._fhir.ids
        assert len(client._fhir.patients) == 2


class TestSeeding:
    def test_reseeding_keeps_the_identifiers_another_system_added(self, client):
        """An update replaces the whole Patient resource, so seeding has to
        write the other identifiers back or it deletes them — and the patient
        stops being found by them."""
        fhir_id = _existing_patient(client, **{"H-0100": "official", "H-0050": "old"})

        _pipeline(client, patients=[Patient(identifier="MRN-1", gender="female")])

        resource = client._fhir.patients[fhir_id]
        assert resource["gender"] == "female"  # the update still happened
        assert resource["identifier"] == [
            {"system": IDENTIFIER_SYSTEM, "value": "MRN-1"},
            {"system": OTHER_SYSTEM, "value": "H-0100", "use": "official"},
            {"system": OTHER_SYSTEM, "value": "H-0050", "use": "old"},
        ]
        found = client._fhir.find_patient_by_identifier("H-0050")
        assert found is not None and found[0] == fhir_id

    def test_reseeding_twice_does_not_multiply_identifiers(self, client):
        fhir_id = _existing_patient(client, **{"H-0050": "old"})

        _pipeline(client, patients=["MRN-1"])
        _pipeline(client, patients=["MRN-1"])

        assert len(client._fhir.patients[fhir_id]["identifier"]) == 2

    def test_seeding_a_former_number_uses_the_existing_patient(self, client, caplog):
        fhir_id = _existing_patient(client, **{"H-0050": "old"})
        before = dict(client._fhir.patients[fhir_id])

        with caplog.at_level(logging.INFO, logger="cavell_client.ingestion"):
            pipeline = _pipeline(
                client, patients=[Patient(identifier="H-0050", gender="male")]
            )

        assert list(client._fhir.patients) == [fhir_id]  # no second patient
        assert client._fhir.patients[fhir_id] == before  # and left unchanged
        assert pipeline._id_map[(IDENTIFIER_SYSTEM, "H-0050")] == fhir_id
        assert "already in FHIR under another identifier" in caplog.text

    def test_seeding_a_number_two_patients_carry_creates_nobody(self, client, caplog):
        _existing_patient(client, "MRN-1", **{"H-0050": "old"})
        _pipeline(client, patients=["MRN-2"])
        client._fhir.add_patient_identifier("MRN-2", "H-0050", use="old")

        with caplog.at_level(logging.WARNING, logger="cavell_client.ingestion"):
            pipeline = _pipeline(client, patients=["H-0050", "MRN-3"])

        assert len(client._fhir.patients) == 3  # MRN-3 was still seeded
        assert (IDENTIFIER_SYSTEM, "H-0050") not in pipeline._id_map
        assert "Not seeding patient 'H-0050'" in caplog.text

    def test_many_patients_are_looked_up_with_one_scan(self, client):
        identifiers = [f"MRN-{n}" for n in range(60)]
        _pipeline(client, patients=identifiers)
        client._fhir.add_patient_identifier("MRN-7", "H-0007", use="old")
        client._fhir.calls.clear()

        _pipeline(client, patients=identifiers)

        assert client._fhir.calls.count("list_patient_ids") == 1
        assert "find_patient_by_identifier" not in client._fhir.calls
        fhir_id = client._fhir.ids[(IDENTIFIER_SYSTEM, "MRN-7")]
        assert len(client._fhir.patients[fhir_id]["identifier"]) == 2
        assert len(client._fhir.patients) == 60


class TestDocumentExtraction:
    """extract() / extract_all(): the patient list is seeded up front."""

    def test_document_under_a_former_number_needs_no_seeding(self, client):
        fhir_id = _existing_patient(client, **{"H-0050": "old"})
        pipeline = _pipeline(client, patients=["MRN-1"])

        outcomes = pipeline.extract_all(
            [_document("d1", "MRN-1", "2024-01-10"), _document("d2", "H-0050")]
        )

        assert [(o.document_id, o.success) for o in outcomes] == [
            ("d1", True),
            ("d2", True),
        ]
        assert [o.patient_identifier for o in outcomes] == ["MRN-1", "H-0050"]
        assert set(client._fhir.documents) == {(fhir_id, "d1"), (fhir_id, "d2")}

    def test_patient_seeded_by_an_earlier_run_resolves(self, client):
        """Found in FHIR is found: the patient does not have to be in this
        run's seed list."""
        fhir_id = _existing_patient(client)
        pipeline = _pipeline(client)

        [outcome] = pipeline.extract([_document("d1", "MRN-1")])

        assert outcome.success
        assert set(client._fhir.documents) == {(fhir_id, "d1")}

    def test_unknown_patient_is_still_rejected(self, client):
        _existing_patient(client, **{"H-0050": "old"})
        pipeline = _pipeline(client, patients=["MRN-1"])

        [outcome] = pipeline.extract_all([_document("d1", "H-9999")])

        assert outcome.rejected and not outcome.success
        assert "unknown patient 'H-9999'" in (outcome.error or "")
        assert client._api.extracted == []
        assert len(client._fhir.patients) == 1

    def test_number_carried_by_two_patients_is_rejected(self, client):
        _existing_patient(client, "MRN-1", **{"H-0050": "old"})
        _pipeline(client, patients=["MRN-2"])
        client._fhir.add_patient_identifier("MRN-2", "H-0050", use="old")
        pipeline = _pipeline(client, patients=["MRN-1", "MRN-2"])

        outcomes = pipeline.extract_all(
            [_document("d1", "H-0050"), _document("d2", "MRN-2")]
        )

        by_id = {o.document_id: o for o in outcomes}
        assert by_id["d2"].success
        assert by_id["d1"].rejected
        assert "matches 2 patients" in (by_id["d1"].error or "")
        assert client._api.extracted == ["d2"]

    def test_rerun_skips_a_document_extracted_under_another_number(self, client):
        _existing_patient(client, **{"H-0050": "old"})
        pipeline = _pipeline(client, patients=["MRN-1"])
        pipeline.extract([_document("d1", "MRN-1")])

        outcomes = pipeline.extract([_document("d1", "H-0050")])

        assert outcomes == []
        assert client._api.extracted == ["d1"]

    def test_document_id_used_under_two_numbers_is_a_duplicate(self, client):
        _existing_patient(client, **{"H-0050": "old"})
        pipeline = _pipeline(client, patients=["MRN-1"])

        outcomes = pipeline.extract_all(
            [_document("d1", "MRN-1", text="One note."), _document("d1", "H-0050")],
        )

        rejected = [o for o in outcomes if o.rejected]
        assert [o.patient_identifier for o in rejected] == ["H-0050"]
        assert "duplicate document_id 'd1'" in (rejected[0].error or "")
        assert client._api.extracted == ["d1"]

    def test_two_numbers_of_one_patient_extract_in_date_order(self, client):
        _existing_patient(client, **{"H-0050": "old"})
        pipeline = _pipeline(client, patients=["MRN-1"], max_concurrency=8)

        pipeline.extract(
            [
                _document("d3", "MRN-1", "2024-03-01"),
                _document("d2", "H-0050", "2024-02-01"),
                _document("d4", "H-0050", "2024-04-01"),
                _document("d1", "MRN-1", "2024-01-01"),
            ]
        )

        assert client._api.extracted == ["d1", "d2", "d3", "d4"]


class TestLabIngestion:
    def _result(self, lab_result_id, patient):
        return LabResult(
            patient_identifier=patient,
            test_name="Potassium",
            value="4.2",
            unit="mmol/L",
            collected_datetime="2025-03-18T08:15:00+01:00",
            lab_result_id=lab_result_id,
        )

    def test_results_under_a_former_number_go_to_the_existing_patient(self, client):
        fhir_id = _existing_patient(client, **{"H-0050": "old"})

        outcome = LabIngestionPipeline(client).ingest(
            [self._result("L1", "MRN-1"), self._result("L2", "H-0050")]
        )

        assert outcome.accepted == 2
        assert client._fhir.labs == {(fhir_id, "L1"), (fhir_id, "L2")}

    def test_number_carried_by_two_patients_rejects_its_rows(self, client):
        _existing_patient(client, "MRN-1", **{"H-0050": "old"})
        _pipeline(client, patients=["MRN-2"])
        client._fhir.add_patient_identifier("MRN-2", "H-0050", use="old")

        outcome = LabIngestionPipeline(client).ingest(
            [self._result("L1", "H-0050"), self._result("L2", "MRN-2")]
        )

        assert outcome.accepted == 1
        [rejection] = outcome.rejected
        assert rejection.stage == "reference"
        assert "patient identifier 'H-0050' matches 2 patients" in rejection.reason

    def test_database_rows_under_a_former_number(self, client):
        fhir_id = _existing_patient(client, **{"H-0050": "old"})
        _pipeline(client, patients=["MRN-2"])
        client._fhir.add_patient_identifier("MRN-2", "H-0777")
        client._fhir.add_patient_identifier("MRN-1", "H-0777")
        connection = sqlite3.connect(":memory:")
        connection.execute(
            "CREATE TABLE labs (lab_result_id TEXT, patient_id TEXT, test_name "
            "TEXT, value TEXT, unit TEXT, collected TEXT)"
        )
        connection.executemany(
            "INSERT INTO labs VALUES (?, ?, 'CRP', '3', 'mg/L', '2024-01-11')",
            [("L1", "H-0050"), ("L2", "MRN-1"), ("L3", "H-0777")],
        )
        connection.commit()
        columns = {
            "lab_result_id": "lab_result_id",
            "patient_identifier": "patient_id",
            "test_name": "test_name",
            "value": "value",
            "unit": "unit",
            "collected_datetime": "collected",
        }

        def ingest():
            return LabIngestionPipeline(client).ingest_from_database(
                DatabaseSource(connection, table="labs"), columns=columns
            )

        outcome = ingest()

        assert outcome.accepted == 2
        assert client._fhir.labs == {(fhir_id, "L1"), (fhir_id, "L2")}
        [rejection] = outcome.rejected
        assert rejection.category == "reference"
        assert "'H-0777' matches 2 patients" in rejection.reason
        assert ingest().accepted == 0  # the re-run finds both already stored
        connection.close()
