"""Local FHIR server operations with OAuth2 authentication."""

import datetime
import json
import logging
import re
import threading
from collections.abc import Collection, Iterable, Iterator, Mapping, Sequence
from typing import Any
from urllib.parse import urlparse

import httpx

from cavell_client.models import (
    AmbiguousPatientError,
    FHIRAuthError,
    FHIRConnectionError,
    PatientNotFoundError,
    PersistResult,
)

logger = logging.getLogger(__name__)

#: Identifier system the client writes on every Patient it creates. Lookups
#: accept an identifier under *any* system (see :func:`index_patients`); this
#: one only decides which patient a value means when several carry it.
IDENTIFIER_SYSTEM = "urn:cavell:patient"
DOCUMENT_IDENTIFIER_SYSTEM = "urn:cavell:document"
ORGANIZATION_IDENTIFIER_SYSTEM = "urn:cavell:organization"
PRACTITIONER_IDENTIFIER_SYSTEM = "urn:cavell:practitioner"
PRACTITIONER_ROLE_IDENTIFIER_SYSTEM = "urn:cavell:practitioner-role"
#: Identifier system the extraction API stamps on every Encounter it creates
#: from a ``Document.encounter_id``; ``find_encounter`` searches on it.
ENCOUNTER_IDENTIFIER_SYSTEM = "urn:cavell:encounter"
#: Identifier system on every lab Observation created from a ``lab_result_id``.
LAB_RESULT_IDENTIFIER_SYSTEM = "urn:cavell:lab-result"

#: Page size requested by the bulk identifier scans. Servers may cap it lower;
#: pagination follows whatever they return.
_BULK_PAGE_SIZE = 1000
#: Pagination backstop for the bulk scans — 50M resources even on a server
#: that caps pages at 50. Reaching it raises: a partial scan would make the
#: pipelines re-extract documents that are already done.
_BULK_MAX_PAGES = 1_000_000
#: Up to this many patients, :meth:`FHIRClient.resolve_patients` looks each
#: one up with its own search; beyond it, one scan of every Patient is
#: cheaper than that many round trips.
_PATIENT_LOOKUP_LIMIT = 50

# Default resource types to fetch for context. Every entry here must be a type
# the extraction API actually reads (its ``CONTEXT_SLOTS`` map) — anything else
# is accepted by the API and silently ignored, so it would only inflate the
# payload. Identity resources are deliberately absent: Patient, Organization
# and Practitioner travel as explicit reference IDs instead. Encounter is
# absent too, but for a different reason: the API reads it from context, yet
# only the one matching the document's ``encounter_id`` is relevant, so the
# pipeline fetches that single resource with ``find_encounter`` rather than
# sending every encounter the patient ever had.
CONTEXT_RESOURCE_TYPES: tuple[str, ...] = (
    "Condition",
    "AllergyIntolerance",
    "Procedure",
    "MedicationRequest",
    "MedicationAdministration",
    "NutritionOrder",
    "Observation",
    "FamilyMemberHistory",
    "ResearchSubject",
    "CarePlan",
)

# FHIR search parameter that scopes a resource to a patient. Most resources use
# "subject"; a few use a different reference field. R4 defines no "subject"
# search param at all for NutritionOrder or FamilyMemberHistory — searching
# those by "subject" is a 400, not an empty result.
_PATIENT_SEARCH_PARAM: dict[str, str] = {
    "AllergyIntolerance": "patient",
    "FamilyMemberHistory": "patient",
    "NutritionOrder": "patient",
    "ResearchSubject": "individual",
}

# Observations can be voluminous, so the context is bounded twice over: to a
# recent window, and then to a count within it. See _observation_window_start.
MAX_CONTEXT_OBSERVATIONS = 50
OBSERVATION_CONTEXT_YEARS = 2

# Studies get no date bound — they carry no usable date (see
# search_research_studies) — so the count is the only guard on a registry that
# grows without limit and is fetched for every patient.
MAX_CONTEXT_STUDIES = 200

# ResearchStudy statuses that carry no extraction signal. Everything else —
# active, completed, closed-to-accrual, and the rest — stays in the context:
# a study the patient was enrolled in years ago is still the study a new note
# refers to, and dropping it once it leaves "active" makes the extractor
# re-create it under a fresh id.
_EXCLUDED_STUDY_STATUSES: tuple[str, ...] = ("entered-in-error", "withdrawn")


def _as_reference_date(
    reference_date: str | datetime.date | None,
) -> datetime.date:
    """Normalize a caller-supplied reference date to a ``datetime.date``.

    Accepts what callers actually hold: a ``date``, a ``datetime``, or an ISO
    string (possibly with a time part). Falls back to today when there is no
    date to offer or the one given is unparseable — an unusable reference
    should degrade the context window, not empty it or raise.
    """
    if isinstance(reference_date, datetime.datetime):
        return reference_date.date()
    if isinstance(reference_date, datetime.date):
        return reference_date
    if reference_date:
        try:
            return datetime.date.fromisoformat(str(reference_date)[:10])
        except ValueError:
            logger.warning(
                f"Unparseable reference date {reference_date!r} for the extraction "
                f"context; falling back to today"
            )
    return datetime.date.today()


def _as_iso_day(reference_date: str | datetime.date | None) -> str:
    """Normalize a reference date to a ``YYYY-MM-DD`` string.

    The provenance dates the split-context classifier compares against are
    day-resolution strings, so the reference has to be one too.
    """
    return _as_reference_date(reference_date).isoformat()


def _observation_window_start(reference_date: str | datetime.date | None) -> str:
    """First day of the Observation context window, as ``YYYY-MM-DD``.

    The window is anchored on the *document* being processed, not on today.
    Backfilling an archive of 2015 notes with a today-anchored window would put
    every stored observation outside it and hand the extractor nothing.
    """
    reference = _as_reference_date(reference_date)

    try:
        start = reference.replace(year=reference.year - OBSERVATION_CONTEXT_YEARS)
    except ValueError:
        # 29 February has no counterpart in a non-leap year.
        start = reference.replace(
            year=reference.year - OBSERVATION_CONTEXT_YEARS, day=28
        )
    return start.isoformat()


def _id_sort_key(resource_id: object) -> tuple[int, int, str]:
    """Sort FHIR ids numerically when numeric (HAPI default), else lexically."""
    text = str(resource_id)
    if text.isdecimal():
        return (0, int(text), text)
    return (1, 0, text)


def _escape_search_value(value: str) -> str:
    """Escape the characters that are syntax inside a FHIR search value.

    Unescaped, ``A|B`` reads as "code B in system A" and ``A,B`` as "A or B",
    so an identifier holding either would never match itself.
    """
    return re.sub(r"([\\,|$])", r"\\\1", value)


class PatientIndex(dict[str, str]):
    """Identifier value -> FHIR ``Patient.id``, over every identifier system.

    Built by :func:`index_patients`, which holds the matching rule. A value
    the rule cannot settle is absent from the mapping and listed in
    :attr:`ambiguous` instead.
    """

    def __init__(
        self,
        ids: "Mapping[str, str] | None" = None,
        ambiguous: "Mapping[str, tuple[str, ...]] | None" = None,
        identifiers: "Mapping[str, list[dict]] | None" = None,
    ) -> None:
        super().__init__(ids or {})
        #: Value -> the FHIR ids of the several patients carrying it, none
        #: of them as its ``urn:cavell:patient`` identifier.
        self.ambiguous: dict[str, tuple[str, ...]] = dict(ambiguous or {})
        #: FHIR id -> that patient's identifier entries, kept only for the
        #: patients the caller asked about.
        self.identifiers: dict[str, list[dict]] = dict(identifiers or {})

    def problem(self, identifier: str) -> str | None:
        """Why ``identifier`` cannot be resolved, if it is ambiguous."""
        patient_ids = self.ambiguous.get(identifier)
        if patient_ids is None:
            return None
        return str(AmbiguousPatientError(identifier, patient_ids))


def index_patients(
    resources: Iterable[dict], keep_identifiers_of: Collection[str] = ()
) -> PatientIndex:
    """Map every identifier value the Patient ``resources`` carry to a patient.

    This is the one place that decides which patient an identifier means:

    1. Every entry of ``Patient.identifier`` counts, whatever its ``system``
       (or without one) and whatever its ``use`` — a hospital number that was
       replaced still finds the patient it used to belong to.
    2. A value that is some patient's ``urn:cavell:patient`` identifier means
       that patient, even when another patient carries the same value under a
       different system. Should two patients carry it under
       ``urn:cavell:patient`` — seeding upserts on it, so only a manual write
       can do that — the smallest id wins, numeric-aware and warned, so every
       run picks the same one.
    3. Otherwise the value must belong to exactly one patient. Carried by
       several, it is ambiguous: left out of the mapping and reported in
       :attr:`PatientIndex.ambiguous`.

    Values are compared exactly, as FHIR token searches do.

    Args:
        resources: Patient resources; only ``id`` and ``identifier`` are read.
        keep_identifiers_of: Identifier values whose patient's whole
            identifier list is kept in :attr:`PatientIndex.identifiers`.
    """
    wanted = (
        keep_identifiers_of
        if isinstance(keep_identifiers_of, (set, frozenset))
        else set(keep_identifiers_of)
    )
    primary: dict[str, str] = {}
    other: dict[str, str] = {}
    duplicated: dict[str, set[str]] = {}
    ambiguous: dict[str, set[str]] = {}
    identifiers: dict[str, list[dict]] = {}
    for resource in resources:
        if not isinstance(resource, dict) or not resource.get("id"):
            continue
        patient_id = str(resource["id"])
        entries = [
            entry
            for entry in resource.get("identifier") or []
            if isinstance(entry, dict)
        ]
        for entry in entries:
            value = entry.get("value")
            if not isinstance(value, str) or not value:
                continue
            if value in wanted:
                identifiers[patient_id] = entries
            if entry.get("system") == IDENTIFIER_SYSTEM:
                known = primary.setdefault(value, patient_id)
                if known != patient_id:
                    duplicated.setdefault(value, {known}).add(patient_id)
                    primary[value] = min(known, patient_id, key=_id_sort_key)
            else:
                known = other.setdefault(value, patient_id)
                if known != patient_id:
                    ambiguous.setdefault(value, {known}).add(patient_id)
    for value, patient_ids in duplicated.items():
        logger.warning(
            f"{len(patient_ids)} Patients carry {IDENTIFIER_SYSTEM} identifier "
            f"'{value}'; using the oldest "
            f"({', '.join(sorted(patient_ids, key=_id_sort_key))})"
        )
    ids = {value: pid for value, pid in other.items() if value not in ambiguous}
    ids.update(primary)
    return PatientIndex(
        ids,
        {
            value: tuple(sorted(patient_ids, key=_id_sort_key))
            for value, patient_ids in ambiguous.items()
            if value not in primary
        },
        identifiers,
    )


def _strip_context_noise(resources: list[dict]) -> None:
    """Drop server bookkeeping and generated narrative from context resources.

    ``meta`` and ``text`` carry no extraction signal, so stripping them keeps
    the context payload small. Mutates in place.
    """
    for resource in resources:
        resource.pop("meta", None)
        resource.pop("text", None)


def _observation_signature(obs: dict) -> tuple[str, str, str] | None:
    """Build (date, code, value) signature for deduplication.

    A quantity is keyed on its normalized number only — never the unit. A
    discharge letter restates the admission bloods as "WBC 16.4, CRP 212" with
    no units, and those must match the lab report's "16.4 x10^9/L" already on
    the server; the same LOINC code, date and number in two different units is
    not a real case. Mirrors the extraction API's own signature.

    Returns None if observation lacks required fields.
    """
    date = obs.get("effectiveDateTime", "")[:10]
    if not date:
        return None

    code_obj = obs.get("code", {})
    codings = code_obj.get("coding", [])
    if codings:
        code = f"{codings[0].get('system', '')}|{codings[0].get('code', '')}"
    else:
        code = code_obj.get("text", "")
    if not code:
        return None

    if vq := obs.get("valueQuantity"):
        raw = vq.get("value")
        try:
            # 130, 130.0 and "130" are one value; 15 significant digits so a
            # 7-digit count (a viral load, platelets per µL) is never rounded
            # into its neighbour.
            value = f"{float(raw):.15g}"
        except (TypeError, ValueError):
            value = str(raw)
    elif vcc := obs.get("valueCodeableConcept"):
        value = vcc.get("text", "")
    elif vs := obs.get("valueString"):
        value = vs
    else:
        value = ""

    return (date, code, value)


def _rewrite_refs(entries: list[dict], mapping: dict[str, str]) -> None:
    """Rewrite ``reference`` values in every entry's resource, in place.

    ``mapping`` maps a removed entry's ``fullUrl`` placeholder to the server
    reference that satisfies it (``Observation/{id}``). A single recursive walk
    covers every reference field at any depth — ``Observation.hasMember``,
    ``partOf``, ``DocumentReference.context.related``,
    ``Encounter.reasonReference``, and any future shape.
    """
    if not mapping:
        return

    def walk(node: object) -> None:
        if isinstance(node, dict):
            ref = node.get("reference")
            if isinstance(ref, str) and (new_ref := mapping.get(ref)) is not None:
                node["reference"] = new_ref
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for item in node:
                walk(item)

    for entry in entries:
        walk(entry.get("resource", {}))


def _filter_stale_refs(entries: list[dict]) -> list[dict]:
    """Remove references to resources no longer in the bundle.

    After deduplication, DocumentReference and Encounter entries may reference
    observations that were removed. This filters those dangling references.
    Since ``_rewrite_refs`` repoints dropped duplicates to their server
    survivors, this is a backstop and normally finds nothing.
    """
    valid_refs = {e["fullUrl"] for e in entries if "fullUrl" in e}

    def _is_valid_ref(ref_str: str) -> bool:
        return not ref_str.startswith("urn:uuid:") or ref_str in valid_refs

    for entry in entries:
        resource = entry.get("resource", {})

        if resource.get("resourceType") == "DocumentReference":
            context = resource.get("context", {})
            related = context.get("related", [])
            if not related:
                continue
            filtered = [
                ref for ref in related if _is_valid_ref(ref.get("reference", ""))
            ]
            if len(filtered) < len(related):
                removed = len(related) - len(filtered)
                logger.debug(f"Removed {removed} stale ref(s) from DocumentReference")
                if filtered:
                    context["related"] = filtered
                else:
                    del context["related"]
                    if not context:
                        del resource["context"]

        elif resource.get("resourceType") == "Encounter":
            reason_refs = resource.get("reasonReference", [])
            if not reason_refs:
                continue
            filtered = [
                ref for ref in reason_refs if _is_valid_ref(ref.get("reference", ""))
            ]
            if len(filtered) < len(reason_refs):
                removed = len(reason_refs) - len(filtered)
                logger.debug(
                    f"Removed {removed} stale ref(s) from Encounter.reasonReference"
                )
                if filtered:
                    resource["reasonReference"] = filtered
                else:
                    del resource["reasonReference"]

    return entries


def _dedupe_entries_by_id(entries: list[dict]) -> tuple[list[dict], list[str]]:
    """Drop transaction entries that collide on FHIR logical id.

    HAPI rejects a whole transaction Bundle (HAPI-0535) if two entries carry
    the same (resourceType, id). The extraction service occasionally emits the
    same existing resource twice (parallel general+radiology extractors). Keep
    the FIRST entry for each (resourceType, id) and drop later collisions so the
    rest of the transaction can still persist.

    NOTE: defensive client-side guard only; the proper field-level merge belongs
    upstream in the extraction service. Diverging fields on dropped copies (e.g.
    a second bodySite) are lost for this run.

    Entries without a logical id (creates with urn:uuid fullUrls) are never
    deduped and always kept. Returns (deduped_entries, dropped_keys) where
    dropped_keys lists the string id-keys dropped (e.g. "Procedure/5380").
    """

    def _id_key(entry: dict) -> str | None:
        resource = entry.get("resource", {})
        rtype = resource.get("resourceType")
        rid = resource.get("id")
        if rtype and rid:
            return f"{rtype}/{rid}"
        # Fallback: PUT-with-id request.url ("Procedure/5380"); never a create
        # ("Procedure") or conditional url ("Procedure?identifier=x|y").
        url = entry.get("request", {}).get("url", "")
        if url and "/" in url and "?" not in url:
            return url
        return None

    seen: set[str] = set()
    deduped: list[dict] = []
    dropped: list[str] = []
    for entry in entries:
        key = _id_key(entry)
        if key is None:
            deduped.append(entry)
            continue
        if key in seen:
            dropped.append(key)
            continue
        seen.add(key)
        deduped.append(entry)
    return deduped, dropped


class FHIRClient:
    """Client for local FHIR server operations."""

    def __init__(
        self,
        base_url: str,
        client_id: str | None = None,
        client_secret: str | None = None,
        api_path: str = "/fhir",
    ):
        """Initialize FHIR client.

        Args:
            base_url: FHIR server base URL (e.g., "http://localhost:8090")
            client_id: OAuth2 client ID (None to skip auth)
            client_secret: OAuth2 client secret (None to skip auth)
            api_path: API path prefix (e.g., "/fhir" for Aidbox, "" for HAPI)
        """
        self.base_url = base_url.rstrip("/")
        self.client_id = client_id
        self.client_secret = client_secret
        self.api_path = api_path.rstrip("/") if api_path else ""
        if (client_id is None) != (client_secret is None):
            raise ValueError("Provide both client_id and client_secret, or neither")
        self._no_auth = client_id is None

        self._access_token: str | None = None
        self._client: httpx.Client | None = None
        self._client_lock = threading.Lock()

    def _get_access_token(self) -> str:
        """Get OAuth2 access token using client credentials flow."""
        if self._access_token:
            return self._access_token

        token_url = f"{self.base_url}/auth/token"

        try:
            with httpx.Client() as client:
                response = client.post(
                    token_url,
                    data={
                        "grant_type": "client_credentials",
                        "client_id": self.client_id,
                        "client_secret": self.client_secret,
                    },
                )
            response.raise_for_status()
            data = response.json()
            token = data.get("access_token")
            if not token:
                raise FHIRAuthError(f"Token response missing 'access_token': {data}")
            self._access_token = token
            return self._access_token
        except httpx.HTTPStatusError as e:
            status = e.response.status_code
            raise FHIRAuthError(f"Token request failed: {status}") from e
        except Exception as e:
            raise FHIRAuthError(str(e)) from e

    def _get_client(self) -> httpx.Client:
        """Get or create the authenticated FHIR client."""
        if self._client is not None:
            return self._client

        with self._client_lock:
            if self._client is not None:
                return self._client

            headers = {}
            if not self._no_auth:
                token = self._get_access_token()
                headers["Authorization"] = f"Bearer {token}"
            self._client = httpx.Client(
                base_url=f"{self.base_url}{self.api_path}",
                headers=headers,
                timeout=30.0,
            )
            return self._client

    def _clear_auth(self, close_client: bool = True) -> None:
        """Clear cached token and client (forces re-auth on next request).

        With ``close_client=False`` the old client object is only dereferenced,
        not closed — used on the 401-refresh path, where other worker threads
        may still have in-flight requests on it (closing would raise on them).
        """
        with self._client_lock:
            self._access_token = None
            if self._client:
                if close_client:
                    self._client.close()
                self._client = None

    def close(self) -> None:
        """Close the HTTP client."""
        self._clear_auth()

    def check_connection(self) -> None:
        """Ping the FHIR server's metadata endpoint.

        Raises:
            FHIRAuthError: the OAuth2 handshake failed
            FHIRConnectionError: the server is unreachable, the URL is wrong,
                or /metadata came back with an error status. Raw httpx errors
                are wrapped so callers can distinguish a FHIR misconfiguration
                from a Cavell API one.
        """
        try:
            self._make_request("GET", "/metadata")
        except FHIRAuthError:
            raise
        except httpx.HTTPStatusError as e:
            raise FHIRConnectionError(
                f"{self.base_url}{self.api_path}/metadata returned "
                f"{e.response.status_code}"
            ) from None
        except httpx.HTTPError as e:
            raise FHIRConnectionError(f"{self.base_url} ({e})") from None

    def _make_request(self, method: str, path: str, **kwargs) -> httpx.Response:
        """Make authenticated request to FHIR server.

        Automatically retries once on 401 (token expired).
        Bypasses server-side search caches on GET requests.
        """
        # Bypass HAPI's search result cache so we always get fresh results.
        if method.upper() == "GET":
            headers = kwargs.pop("headers", {})
            headers["Cache-Control"] = "no-cache"
            kwargs["headers"] = headers

        client = self._get_client()
        response = client.request(method, path, **kwargs)

        # Retry once on 401 (token expired)
        if response.status_code == 401:
            logger.info("FHIR token expired, refreshing")
            self._clear_auth(close_client=False)
            client = self._get_client()
            response = client.request(method, path, **kwargs)

        response.raise_for_status()
        return response

    # Runaway-pagination backstop: a misbehaving server returning a
    # self-referencing "next" link would otherwise loop forever.
    _MAX_PAGES = 10_000

    def _iter_bundle_entries(
        self, method: str, path: str, *, max_pages: int | None = None, **kwargs: Any
    ) -> Iterator[dict]:
        """Yield bundle entries, following FHIR pagination links.

        Stops with a warning after :attr:`_MAX_PAGES` pages. With
        ``max_pages`` — for scans that must be complete — reaching the limit
        raises instead.

        Raises:
            FHIRConnectionError: If ``max_pages`` is given and reached.
        """
        limit = self._MAX_PAGES if max_pages is None else max_pages
        response = self._make_request(method, path, **kwargs)
        bundle = response.json()

        for _page in range(limit):
            yield from bundle.get("entry", [])

            next_url = None
            for link in bundle.get("link", []):
                if link.get("relation") == "next":
                    next_url = link["url"]
                    break
            if not next_url:
                return

            response = self._make_request("GET", next_url)
            bundle = response.json()
        message = f"Pagination stopped after {limit} pages for {path}"
        if max_pages is not None:
            raise FHIRConnectionError(
                f"{message}: the scan is incomplete, so what is already "
                f"processed cannot be known — misbehaving server?"
            )
        logger.warning(f"{message} — misbehaving server?")

    def _scan_identifiers(
        self, resource_type: str, system: str, elements: str
    ) -> Iterator[tuple[str, str, dict]]:
        """Yield ``(identifier value, subject patient id, resource)`` for every
        ``resource_type`` carrying an identifier in ``system``.

        One paginated search over the whole server, asking only for
        ``elements`` — a few hundred bytes per resource, so millions of
        resources cost thousands of requests rather than one query per
        patient. The subject id is ``""`` when absent.

        Raises:
            FHIRConnectionError: If the scan cannot be completed.
        """
        params = {
            "identifier": f"{system}|",
            "_elements": elements,
            "_count": str(_BULK_PAGE_SIZE),
        }
        subjects: dict[str, str] = {}  # one string per patient, not per resource
        for entry in self._iter_bundle_entries(
            "GET", f"/{resource_type}", params=params, max_pages=_BULK_MAX_PAGES
        ):
            resource = entry.get("resource", {})
            ref = (resource.get("subject") or {}).get("reference") or ""
            # Relative ("Patient/1") or absolute ("https://host/fhir/Patient/1").
            _, found, rest = ref.rpartition("Patient/")
            subject = rest.split("/", 1)[0] if found else ""
            subject = subjects.setdefault(subject, subject)
            for ident in resource.get("identifier", []):
                if ident.get("system") == system and ident.get("value"):
                    yield ident["value"], subject, resource

    def list_patient_ids(
        self, keep_identifiers_of: Collection[str] = ()
    ) -> PatientIndex:
        """Map every patient identifier on the server to its FHIR Patient.id.

        One bulk scan of every Patient instead of one lookup per patient. Used
        by the database pipelines to find which patients exist. Identifiers
        under any system count; :func:`index_patients` holds the rule, and
        values it cannot settle are in :attr:`PatientIndex.ambiguous`.

        Args:
            keep_identifiers_of: Passed to :func:`index_patients`.

        Raises:
            FHIRConnectionError: If the scan cannot be completed.
        """
        params = {"_elements": "identifier", "_count": str(_BULK_PAGE_SIZE)}
        return index_patients(
            (
                entry.get("resource") or {}
                for entry in self._iter_bundle_entries(
                    "GET", "/Patient", params=params, max_pages=_BULK_MAX_PAGES
                )
            ),
            keep_identifiers_of,
        )

    def resolve_patients(self, identifiers: Collection[str]) -> PatientIndex:
        """Look up the patients these ``identifiers`` belong to.

        The same answers :meth:`find_patient_by_identifier` gives one at a
        time — and, up to ``_PATIENT_LOOKUP_LIMIT`` identifiers, obtained that
        way. Beyond it one scan of every Patient replaces the lookups.

        Returns:
            A :class:`PatientIndex` holding the identifiers that resolved, the
            ambiguous ones in ``ambiguous``, and each found patient's
            identifier entries in ``identifiers``. With the scan it also maps
            identifiers that were not asked about.
        """
        wanted = set(identifiers)
        if len(wanted) > _PATIENT_LOOKUP_LIMIT:
            return self.list_patient_ids(keep_identifiers_of=wanted)
        index = PatientIndex()
        for identifier in sorted(wanted):
            try:
                found = self.find_patient_by_identifier(identifier)
            except AmbiguousPatientError as e:
                index.ambiguous[identifier] = e.patient_ids
                continue
            if found is not None:
                patient_id, resource = found
                index[identifier] = patient_id
                index.identifiers[patient_id] = [
                    entry
                    for entry in resource.get("identifier") or []
                    if isinstance(entry, dict)
                ]
        return index

    def list_document_keys(self) -> dict[tuple[str, str], str]:
        """Every processed document: ``(patient FHIR id, document_id)`` ->
        its date (``YYYY-MM-DD``, ``""`` when it has none).

        The whole-server counterpart of :meth:`list_document_identifiers`
        (document ids only need to be unique per patient, so each one is
        paired with its patient) and of :meth:`get_latest_document_date`.
        """
        dates: dict[str, str] = {}  # one string per distinct date
        return {
            (subject, value): dates.setdefault(
                d := str(resource.get("date") or "")[:10], d
            )
            for value, subject, resource in self._scan_identifiers(
                "DocumentReference",
                DOCUMENT_IDENTIFIER_SYSTEM,
                "identifier,subject,date",
            )
            if subject
        }

    def list_lab_result_keys(self) -> set[tuple[str, str]]:
        """Every ingested lab result as ``(patient FHIR id, lab_result_id)``."""
        return {
            (subject, value)
            for value, subject, _ in self._scan_identifiers(
                "Observation", LAB_RESULT_IDENTIFIER_SYSTEM, "identifier,subject"
            )
            if subject
        }

    def get_patient_everything(self, patient_id: str) -> list[dict]:
        """Fetch all resources for a patient via $everything.

        Follows pagination links to collect all pages.

        Args:
            patient_id: FHIR Patient.id

        Returns:
            List of FHIR resources (excluding the Patient itself)
        """
        return [
            resource
            for entry in self._iter_bundle_entries(
                "GET", f"/Patient/{patient_id}/$everything"
            )
            if (resource := entry.get("resource", {})).get("resourceType") != "Patient"
        ]

    def delete_patient_resources(self, patient_id: str) -> None:
        """Delete a patient and all resources referencing them.

        Uses HAPI's cascade delete to walk the reference graph.
        Requires ``allow_cascading_deletes=true`` in HAPI config.

        Args:
            patient_id: FHIR Patient.id to delete
        """
        self._make_request(
            "DELETE", f"/Patient/{patient_id}", params={"_cascade": "delete"}
        )

    def count_resources(self, resource_type: str) -> int:
        """Count resources of a given type on the FHIR server.

        Args:
            resource_type: FHIR resource type (e.g., "Patient", "Condition")

        Returns:
            Total count
        """
        response = self._make_request(
            "GET", f"/{resource_type}", params={"_summary": "count"}
        )
        return response.json().get("total", 0)

    def list_document_identifiers(self, patient: str | None = None) -> set[str]:
        """Return the set of document identifiers from FHIR DocumentReferences.

        Queries DocumentReference resources filtered by identifier system
        and collects ``identifier[].value`` where
        ``system == DOCUMENT_IDENTIFIER_SYSTEM``.

        Args:
            patient: FHIR Patient.id to scope the query to. Without it the
                whole server is scanned — on a shared server prefer the
                patient-scoped form.
        """
        params = {} if patient is None else {"patient": patient}
        params.update(
            {
                "identifier": f"{DOCUMENT_IDENTIFIER_SYSTEM}|",
                "_elements": "identifier",
                "_count": "1000",
            }
        )
        document_ids: set[str] = set()
        for entry in self._iter_bundle_entries(
            "GET", "/DocumentReference", params=params
        ):
            for ident in entry.get("resource", {}).get("identifier", []):
                if ident.get("system") == DOCUMENT_IDENTIFIER_SYSTEM:
                    document_ids.add(ident["value"])
        return document_ids

    def get_latest_document_date(self, patient_id: str) -> str | None:
        """Return the date (YYYY-MM-DD) of the newest processed document.

        Queries the patient's pipeline-created DocumentReferences sorted by
        date descending. Returns None when the patient has no processed
        documents (or the newest one carries no date).
        """
        response = self._make_request(
            "GET",
            "/DocumentReference",
            params={
                "patient": patient_id,
                "identifier": f"{DOCUMENT_IDENTIFIER_SYSTEM}|",
                "_sort": "-date",
                "_count": "1",
                "_elements": "date",
            },
        )
        entries = response.json().get("entry", [])
        if not entries:
            return None
        date = entries[0].get("resource", {}).get("date", "")
        return date[:10] or None

    def get_related_document_dates(self, patient_id: str) -> dict[str, str]:
        """Map each resource a document touched to its newest source-document date.

        Walks the patient's pipeline-created DocumentReferences and their
        ``context.related`` references (the resources each document created or
        updated). Returns {"Type/id": "YYYY-MM-DD"} keeping the newest date
        per resource — the provenance the update guard compares against.
        """
        related_dates: dict[str, str] = {}
        for entry in self._iter_bundle_entries(
            "GET",
            "/DocumentReference",
            params={
                "patient": patient_id,
                "identifier": f"{DOCUMENT_IDENTIFIER_SYSTEM}|",
                "_elements": "date,context",
                "_count": "1000",
            },
        ):
            resource = entry.get("resource", {})
            date = resource.get("date", "")[:10]
            if not date:
                continue
            for related in resource.get("context", {}).get("related", []):
                ref = related.get("reference", "")
                if not ref or ref.startswith("urn:"):
                    continue
                # Absolute references reduce to their last two path segments.
                segments = ref.split("/")
                if len(segments) < 2:
                    continue
                key = f"{segments[-2]}/{segments[-1]}"
                if date > related_dates.get(key, ""):
                    related_dates[key] = date
        return related_dates

    def get_resource(self, resource_type: str, resource_id: str) -> dict:
        """Fetch a single resource by type and id."""
        response = self._make_request("GET", f"/{resource_type}/{resource_id}")
        return response.json()

    def delete_meta_tags(
        self, resource_type: str, resource_id: str, tags: list[tuple[str, str]]
    ) -> None:
        """Remove meta.tag entries from a resource via $meta-delete.

        Args:
            resource_type: FHIR resource type (e.g., "Condition")
            resource_id: FHIR logical id
            tags: (system, code) pairs to remove
        """
        self._make_request(
            "POST",
            f"/{resource_type}/{resource_id}/$meta-delete",
            json={
                "resourceType": "Parameters",
                "parameter": [
                    {
                        "name": "meta",
                        "valueMeta": {
                            "tag": [
                                {"system": system, "code": code}
                                for system, code in tags
                            ]
                        },
                    }
                ],
            },
        )

    def search_patient_resources(
        self,
        patient_id: str,
        resource_type: str,
        params: "dict[str, str | list[str]] | None" = None,
        max_results: int | None = None,
    ) -> list[dict]:
        """Search for FHIR resources belonging to a patient.

        Args:
            patient_id: The patient ID to search for
            resource_type: FHIR resource type (e.g., "Condition")
            params: Additional query parameters (e.g., {"date": "2023-03-15"}).
                A list value repeats the parameter, which is how FHIR bounds a
                search on both sides: ``{"date": ["ge2018-06-01",
                "le2020-06-01"]}``.
            max_results: Stop after collecting this many resources, without
                fetching further pages (None = fetch all pages)

        Returns:
            List of matching FHIR resources
        """
        param_name = _PATIENT_SEARCH_PARAM.get(resource_type, "subject")
        page_size = min(max_results, 500) if max_results else 500
        query: dict[str, str | list[str]] = {
            param_name: patient_id,
            "_count": str(page_size),
        }
        if params:
            query.update(params)

        results: list[dict] = []
        for entry in self._iter_bundle_entries(
            "GET", f"/{resource_type}", params=query
        ):
            results.append(entry["resource"])
            if max_results is not None and len(results) >= max_results:
                break
        return results

    def search_research_studies(
        self,
        exclude_statuses: Sequence[str] = _EXCLUDED_STUDY_STATUSES,
        max_results: int | None = MAX_CONTEXT_STUDIES,
    ) -> list[dict]:
        """Search for ResearchStudy resources, minus the excluded statuses.

        ResearchStudy resources are not patient-scoped: a study applies to all
        patients, so they are always included in the extraction context for
        deduplication.

        Never filtered by date, and never split into past and future context
        for a reverse-chronological document. A ResearchStudy carries no
        clinical date to filter on — the extraction API writes only identifier,
        status, title and arms — and ``meta.lastUpdated`` is no substitute: it
        records when the row was written, so a backfill stamps every study with
        today and a window anchored on a historical document would exclude the
        lot. Every study therefore travels as ordinary context, which is the
        safe direction: a study the extractor cannot see is one it re-creates
        under a fresh id, and a duplicated study is wrong for every patient on
        the server. ``max_results`` is the only bound.

        Deliberately *not* filtered to ``status=active``. A study the patient
        joined two years ago is still the study a new note names, but its
        status moves on — to ``completed``, ``closed-to-accrual`` and the rest
        — and an active-only filter drops it from the context exactly then.
        The extractor matches studies by title and embedding similarity, so a
        study it cannot see is a study it re-creates under a fresh id.

        Excluded statuses are filtered client-side rather than with a
        ``status:not`` query: the multi-value semantics of ``:not`` differ
        between FHIR servers, and the excluded statuses are rare enough that
        fetching and dropping them costs nothing.

        Args:
            exclude_statuses: ResearchStudy.status values to leave out. The
                default drops only the two that carry no signal.
            max_results: Stop after collecting this many studies (None = all).
                Counted *after* the status filter, so the cap bounds what
                actually reaches the payload rather than what was fetched.

        Returns:
            List of matching ResearchStudy resources
        """
        excluded = set(exclude_statuses)
        results: list[dict] = []
        # -_lastUpdated orders, it does not filter: it only decides which
        # studies survive the cap on a server holding more than the limit,
        # making that recently-touched rather than whatever order the server
        # happened to return.
        for entry in self._iter_bundle_entries(
            "GET",
            "/ResearchStudy",
            params={"_count": "500", "_sort": "-_lastUpdated"},
        ):
            if (resource := entry["resource"]).get("status") in excluded:
                continue
            results.append(resource)
            if max_results is not None and len(results) >= max_results:
                break
        return results

    def search_practitioners(
        self,
        identifier: str | None = None,
        family_name: str | None = None,
        given_name: str | None = None,
        organization_id: str | None = None,
    ) -> list[dict]:
        """Search for Practitioner resources.

        Args:
            identifier: Practitioner identifier value
            family_name: Family name to search
            given_name: Given name to search
            organization_id: FHIR Organization ID to scope via PractitionerRole

        Returns:
            List of matching Practitioner resources
        """
        params: dict[str, str] = {}

        if identifier:
            params["identifier"] = f"{PRACTITIONER_IDENTIFIER_SYSTEM}|{identifier}"
        else:
            if family_name:
                params["family"] = family_name
            if given_name:
                params["given"] = given_name
            if organization_id:
                params["_has:PractitionerRole:practitioner:organization"] = (
                    f"Organization/{organization_id}"
                )

        response = self._make_request("GET", "/Practitioner", params=params)
        bundle = response.json()
        return [entry["resource"] for entry in bundle.get("entry", [])]

    def fetch_patient_context(
        self,
        patient_id: str,
        resource_types: Sequence[str] = CONTEXT_RESOURCE_TYPES,
        reference_date: str | datetime.date | None = None,
    ) -> list[dict]:
        """Fetch existing FHIR resources to use as extraction context.

        Includes the patient-scoped ``resource_types`` plus ResearchStudy
        resources, which are not patient-scoped but always provided as context
        for deduplication.

        Args:
            patient_id: The patient ID to fetch context for
            resource_types: Patient-scoped resource types to fetch
            reference_date: Date of the document being processed, used to
                anchor the Observation window. Defaults to today, which is only
                right when the documents being ingested are current.

        Returns:
            List of FHIR resources to use as context
        """
        all_resources: list[dict] = []
        for resource_type in resource_types:
            try:
                if resource_type == "Observation":
                    # Bounded twice: to a window ending at the document date,
                    # and to the newest MAX_CONTEXT_OBSERVATIONS within it. A
                    # patient with dense labs would otherwise spend the whole
                    # budget on a fortnight of bloods.
                    results = self._search_observations(patient_id, reference_date)
                else:
                    results = self._search_context_type(patient_id, resource_type)
                logger.debug(
                    f"Fetched {len(results)} {resource_type} for patient {patient_id}"
                )
                all_resources.extend(results)
            except Exception as e:
                logger.warning(
                    f"Failed to fetch {resource_type} for patient {patient_id}: {e}"
                )

        # Studies apply to all patients, so always include them.
        try:
            studies = self.search_research_studies()
            logger.debug(f"Fetched {len(studies)} ResearchStudy for context")
            all_resources.extend(studies)
        except Exception as e:
            logger.warning(f"Failed to fetch ResearchStudy: {e}")

        _strip_context_noise(all_resources)
        return all_resources

    def _search_context_type(self, patient_id: str, resource_type: str) -> list[dict]:
        """Fetch one patient-scoped context resource type, unbounded by date."""
        if resource_type == "CarePlan":
            # Only active plans can be meaningfully updated; ended plans would
            # grow the context forever for no benefit.
            return self.search_patient_resources(
                patient_id, resource_type, params={"status": "active"}
            )
        return self.search_patient_resources(patient_id, resource_type)

    def _search_observations(
        self,
        patient_id: str,
        reference_date: str | datetime.date | None,
        *,
        closed: bool = False,
    ) -> list[dict]:
        """Fetch up to MAX_CONTEXT_OBSERVATIONS ending at the reference date.

        The window runs from ``reference - OBSERVATION_CONTEXT_YEARS``, newest
        first. ``closed=True`` also bounds it at the reference date, which the
        split path needs: a single unbounded-above search spends its whole cap
        on the newest observations, so for a backdated document every one of
        them would postdate it and the past side would come back empty.

        There is deliberately no forward query. The extraction API matches an
        observation on ``(date, code, value)`` with an exact date, and a
        document can only report results at or before its own date — so an
        observation dated *after* the document could never match anything it
        proposes. The ones that matter, measured before the document but only
        recorded by a later one, come back from this query and are separated by
        provenance.
        """
        date_bounds = [f"ge{_observation_window_start(reference_date)}"]
        if closed:
            date_bounds.append(f"le{_as_iso_day(reference_date)}")
        return self.search_patient_resources(
            patient_id,
            "Observation",
            # A single bound stays a plain string so the in-order path's query
            # is byte-identical to what it sent before the split existed.
            params={
                "date": date_bounds[0] if len(date_bounds) == 1 else date_bounds,
                "_sort": "-date",
            },
            max_results=MAX_CONTEXT_OBSERVATIONS,
        )

    def fetch_split_patient_context(
        self,
        patient_id: str,
        reference_date: str | datetime.date | None = None,
        resource_types: Sequence[str] = CONTEXT_RESOURCE_TYPES,
    ) -> tuple[list[dict], list[dict]]:
        """Fetch context split into what predates a document and what follows it.

        For a document processed out of chronological order, the extraction API
        must be shown the patient as they were *at that document's date* — not
        as they are now — or knowledge from later notes leaks backwards and the
        extractor reasons about a future it should not be able to see.

        Resources are assigned by **provenance, not clinical date**: each is
        dated by the newest already-processed document that created or updated
        it (:meth:`get_related_document_dates`). What matters is when a fact
        entered the record, not when it happened — a Condition recorded last
        year with a 1998 onset is knowledge this document's author could not
        have had. A resource counts as past only when *every* document that
        touched it is at or before the reference date; anything a newer
        document has since modified carries that newer knowledge in its body
        and belongs to the future side.

        Resources with no provenance are treated as past. The extraction API
        lists every resource a document touched in its DocumentReference's
        ``context.related``, so this covers resources loaded outside the
        pipeline rather than any path the pipeline itself produces.

        ResearchStudy is exempt and always lands in the past side — see
        :meth:`search_research_studies` for why it cannot be dated.

        Args:
            patient_id: The patient ID to fetch context for
            resource_types: Patient-scoped resource types to fetch
            reference_date: Date of the document being processed. Everything is
                split around it.

        Returns:
            ``(past, future)`` — both in the shape :meth:`fetch_patient_context`
            returns, so either can be sent as a context payload as-is.
        """
        reference = _as_iso_day(reference_date)
        try:
            related_dates = self.get_related_document_dates(patient_id)
        except Exception as e:
            # Fail open, as the chronology check does: without provenance
            # every resource reads as past, which is exactly the unsplit
            # context this method replaces.
            logger.warning(
                f"Failed to fetch document provenance for patient {patient_id} "
                f"(context will not be split): {e}"
            )
            related_dates = {}

        past: list[dict] = []
        future: list[dict] = []

        def assign(resources: list[dict], resource_type: str) -> None:
            for resource in resources:
                key = f"{resource_type}/{resource.get('id')}"
                if related_dates.get(key, "") > reference:
                    future.append(resource)
                else:
                    past.append(resource)

        for resource_type in resource_types:
            try:
                if resource_type == "Observation":
                    assign(
                        self._search_observations(patient_id, reference, closed=True),
                        resource_type,
                    )
                else:
                    assign(
                        self._search_context_type(patient_id, resource_type),
                        resource_type,
                    )
            except Exception as e:
                logger.warning(
                    f"Failed to fetch {resource_type} for patient {patient_id}: {e}"
                )

        try:
            past.extend(self.search_research_studies())
        except Exception as e:
            logger.warning(f"Failed to fetch ResearchStudy: {e}")

        logger.debug(
            f"Split context for patient {patient_id} around {reference}: "
            f"{len(past)} past, {len(future)} future"
        )
        _strip_context_noise(past)
        _strip_context_noise(future)
        return past, future

    def find_encounter_strict(self, patient_id: str, encounter_id: str) -> dict | None:
        """Return the patient's Encounter carrying ``encounter_id``, if any.

        Searches ``Encounter?subject={patient_id}&identifier=urn:cavell:encounter|
        {encounter_id}`` — patient-scoped, so an identifier reused across
        hospitals cannot pull in another patient's stay. The resource comes
        back stripped of ``meta`` and ``text`` like every other context
        resource, ready to append to the extraction payload's ``context``.

        Several matches should not happen (the API creates one Encounter per
        identifier and updates it thereafter), but a manual write or a race
        could leave two. The one with the smallest id wins, numeric-aware,
        so consecutive documents keep updating the same resource;
        ``meta.lastUpdated`` would be useless for that, since every update
        bumps it and the choice would alternate.

        FAILS CLOSED: not-found returns ``None``, but a lookup *error* raises.
        Callers that must distinguish "the encounter does not exist" (reject
        the row) from "the lookup failed" (abort, retry later) — the lab
        pipeline — need the difference; :meth:`find_encounter` is the
        fail-open view for the document pipeline.
        """
        matches = self.search_patient_resources(
            patient_id,
            "Encounter",
            params={"identifier": f"{ENCOUNTER_IDENTIFIER_SYSTEM}|{encounter_id}"},
        )
        matches = [m for m in matches if isinstance(m, dict) and m.get("id")]
        if not matches:
            return None
        matches.sort(key=lambda m: _id_sort_key(m["id"]))
        if len(matches) > 1:
            logger.warning(
                f"{len(matches)} Encounters carry identifier '{encounter_id}' for "
                f"patient {patient_id}; updating the oldest "
                f"({', '.join(str(m['id']) for m in matches)})"
            )
        _strip_context_noise(matches[:1])
        return matches[0]

    def find_encounter(self, patient_id: str, encounter_id: str) -> dict | None:
        """Fail-open view of :meth:`find_encounter_strict`.

        On any error the lookup logs a warning and returns ``None``, which
        makes the extraction API create the Encounter — the same outcome as
        the visit's first document.
        """
        try:
            return self.find_encounter_strict(patient_id, encounter_id)
        except Exception as e:
            logger.warning(
                f"Failed to look up Encounter '{encounter_id}' for patient "
                f"{patient_id} (the API will create it): {e}"
            )
            return None

    def find_practitioner_by_identifier(self, identifier: str) -> dict | None:
        """The Practitioner carrying this urn:cavell:practitioner identifier.

        Not-found returns ``None``; lookup errors raise (fail-closed, like
        :meth:`find_encounter_strict`). Duplicates should not happen (seeding
        upserts conditionally on the identifier), but a manual write could
        leave two — the smallest id wins, numeric-aware and warned, so every
        run attributes results to the same resource instead of whichever one
        the server happened to return first.
        """
        matches = [
            m
            for m in self.search_practitioners(identifier=identifier)
            if isinstance(m, dict) and m.get("id")
        ]
        if not matches:
            return None
        matches.sort(key=lambda m: _id_sort_key(m["id"]))
        if len(matches) > 1:
            logger.warning(
                f"{len(matches)} Practitioners carry identifier '{identifier}'; "
                f"using the oldest ({', '.join(str(m['id']) for m in matches)})"
            )
        return matches[0]

    def find_patient_by_identifier(self, identifier: str) -> tuple[str, dict] | None:
        """Search for Patient by identifier, return (id, resource) if found.

        The patient is found by any entry of its ``identifier`` list, whatever
        the identifier system — the ``urn:cavell:patient`` one seeding writes,
        or a current or former hospital number another system added.
        :func:`index_patients` holds the rule for a value several patients
        carry.

        Args:
            identifier: One of the patient's identifiers (e.g. an MRN)

        Returns:
            Tuple of (Patient.id, Patient resource) if found, None otherwise

        Raises:
            AmbiguousPatientError: If several patients carry ``identifier``
                and none of them as its ``urn:cavell:patient`` identifier.
        """
        if not identifier:
            return None  # an empty search value would match every patient
        matches: dict[str, dict] = {}
        for entry in self._iter_bundle_entries(
            "GET", "/Patient", params={"identifier": _escape_search_value(identifier)}
        ):
            resource = entry.get("resource") or {}
            if resource.get("resourceType") == "Patient" and resource.get("id"):
                matches[str(resource["id"])] = resource
        # Indexing the matches applies the rule and, as it only maps values
        # the resources really carry, ignores anything a server matched loosely.
        index = index_patients(matches.values())
        if identifier in index.ambiguous:
            raise AmbiguousPatientError(identifier, index.ambiguous[identifier])
        patient_id = index.get(identifier)
        if patient_id is None:
            logger.debug(f"Patient not found for identifier: {identifier}")
            return None
        return patient_id, matches[patient_id]

    def get_patient(self, patient_id: str) -> dict:
        """Get a Patient resource by ID.

        Args:
            patient_id: FHIR Patient.id

        Returns:
            Patient resource dict

        Raises:
            PatientNotFoundError: If patient not found
        """
        try:
            response = self._make_request("GET", f"/Patient/{patient_id}")
            return response.json()
        except httpx.HTTPStatusError as e:
            if e.response.status_code in (404, 410):
                raise PatientNotFoundError(patient_id) from None
            raise

    def create_patient(self, identifier: str | None = None) -> tuple[str, dict]:
        """Create a new Patient resource.

        Args:
            identifier: Optional hospital patient identifier (MRN)

        Returns:
            Tuple of (patient_id, patient_resource)
        """
        patient: dict = {"resourceType": "Patient"}
        if identifier:
            patient["identifier"] = [{"system": IDENTIFIER_SYSTEM, "value": identifier}]

        response = self._make_request("POST", "/Patient", json=patient)
        created = response.json()
        return created["id"], created

    def ensure_patient(
        self,
        identifier: str | None,
        patient_id: str | None,
    ) -> tuple[str, dict]:
        """Resolve or create patient, return (patient_id, patient_resource).

        Resolution flow:
        1. If patient_id provided -> verify exists, return it
        2. If identifier provided -> search, create if not found
        3. If neither -> create new Patient

        Args:
            identifier: Hospital's patient identifier (MRN)
            patient_id: FHIR Patient.id from previous call

        Returns:
            Tuple of (patient_id, patient_resource)

        Raises:
            PatientNotFoundError: If patient_id not found
            AmbiguousPatientError: If identifier matches several patients
                (see :meth:`find_patient_by_identifier`)
        """
        # Case 1: patient_id provided - verify exists
        if patient_id:
            patient = self.get_patient(patient_id)
            return patient_id, patient

        # Case 2: identifier provided - search first
        if identifier:
            result = self.find_patient_by_identifier(identifier)
            if result:
                return result

            # Not found - create new patient with identifier
            return self.create_patient(identifier)

        # Case 3: Neither - create new patient
        return self.create_patient()

    def post_bundle(self, entries: list[dict]) -> PersistResult:
        """Post a FHIR transaction Bundle and return result.

        Uses transaction (not batch) so the server resolves urn:uuid: references
        between resources in the same bundle.

        Args:
            entries: List of Bundle entries

        Returns:
            PersistResult with created/updated counts and errors
        """
        if not entries:
            return PersistResult(status="success", created=0, updated=0, errors=[])

        entries, dropped_ids = _dedupe_entries_by_id(entries)
        if dropped_ids:
            logger.warning(
                f"Dropped {len(dropped_ids)} duplicate bundle entry(ies) "
                f"colliding on logical id: {', '.join(dropped_ids)}"
            )

        bundle = {
            "resourceType": "Bundle",
            "type": "transaction",
            "entry": entries,
        }

        # Route through _make_request so an expired OAuth token refreshes
        # instead of surfacing as a deterministic persist failure.
        try:
            response = self._make_request("POST", "/", json=bundle)
        except httpx.HTTPStatusError as e:
            response = e.response

        # Transaction failure returns OperationOutcome
        if response.status_code >= 400:
            try:
                outcome = response.json()
            except Exception:
                outcome = {}
            error_msg = self._extract_error_message(outcome, str(response.status_code))
            if logger.isEnabledFor(logging.DEBUG):
                for i, entry in enumerate(entries):
                    res = entry.get("resource", {})
                    rtype = res.get("resourceType", "Unknown")
                    full_url = entry.get("fullUrl", "no-fullUrl")
                    logger.debug(
                        f"Bundle entry {i}: {rtype} ({full_url})\n{json.dumps(res)}"
                    )
            logger.error(f"Transaction failed: {error_msg}")
            return PersistResult(
                status="failed",
                created=0,
                updated=0,
                errors=[{"resource": "Bundle", "error": error_msg}],
            )

        response_bundle = response.json()
        created = 0
        updated = 0
        errors: list[dict] = []

        for original, response_entry in zip(
            entries, response_bundle.get("entry", []), strict=False
        ):
            response_info = response_entry.get("response", {})
            status = response_info.get("status", "")
            if status.startswith("2"):
                # 201 = created, 200 = updated
                if status.startswith("201"):
                    created += 1
                else:
                    updated += 1
            else:
                outcome = (
                    response_entry.get("resource", {})
                    if response_entry.get("resource", {}).get("resourceType")
                    == "OperationOutcome"
                    else response_info.get("outcome", {})
                )
                error_msg = self._extract_error_message(outcome, status)
                resource_type = original.get("resource", {}).get(
                    "resourceType", "Unknown"
                )
                logger.warning(f"FHIR {status} for {resource_type}: {error_msg}")
                errors.append({"resource": resource_type, "error": error_msg})

        if errors:
            status = "partial_failure" if created + updated > 0 else "failed"
        else:
            status = "success"

        return PersistResult(
            status=status, created=created, updated=updated, errors=errors
        )

    def seed_bundle(
        self, resources: list[dict]
    ) -> tuple[PersistResult, dict[tuple[str, str], str]]:
        """Seed resources via conditional PUT (upsert) and return id_map.

        Each resource must have an identifier[0] with system and value.
        Uses PUT with ?identifier= query to create-or-update.

        Args:
            resources: List of FHIR resources with identifiers

        Returns:
            Tuple of (PersistResult, id_map) where id_map maps
            (system, value) → server-assigned FHIR id
        """
        if not resources:
            return PersistResult(status="success", created=0, updated=0, errors=[]), {}

        entries = []
        id_keys: list[tuple[str, str]] = []
        for resource in resources:
            resource_type = resource["resourceType"]
            system = resource["identifier"][0]["system"]
            value = resource["identifier"][0]["value"]
            id_keys.append((system, value))
            entries.append(
                {
                    "resource": resource,
                    "request": {
                        "method": "PUT",
                        "url": f"{resource_type}?identifier={system}|{value}",
                    },
                }
            )

        bundle = {
            "resourceType": "Bundle",
            "type": "transaction",
            "entry": entries,
        }

        response = self._make_request("POST", "/", json=bundle)
        response_bundle = response.json()

        created = 0
        updated = 0
        errors: list[dict] = []
        id_map: dict[tuple[str, str], str] = {}

        for idx, (key, response_entry) in enumerate(
            zip(id_keys, response_bundle.get("entry", []), strict=False)
        ):
            response_info = response_entry.get("response", {})
            status = response_info.get("status", "")

            # Extract server ID from response.location
            server_id = self._extract_id_from_location(
                response_info.get("location", "")
            )
            if not server_id:
                server_id = response_entry.get("resource", {}).get("id")

            if status.startswith("2"):
                if status.startswith("201"):
                    created += 1
                else:
                    updated += 1
                if server_id:
                    id_map[key] = server_id
            else:
                resource_type = entries[idx]["resource"]["resourceType"]
                error_msg = self._extract_error_message(
                    response_info.get("outcome", {}), status
                )
                errors.append({"resource": resource_type, "error": error_msg})

        if errors:
            result_status = "partial_failure" if created + updated > 0 else "failed"
        else:
            result_status = "success"

        return (
            PersistResult(
                status=result_status, created=created, updated=updated, errors=errors
            ),
            id_map,
        )

    @staticmethod
    def _extract_id_from_location(location: str) -> str | None:
        """Extract resource id from transaction response location.

        Supports both relative and absolute formats, e.g.
        - Organization/org-1/_history/1
        - https://example.com/fhir/Organization/org-1/_history/1
        """
        if not location:
            return None

        parsed = urlparse(location)
        path = parsed.path if (parsed.scheme or parsed.netloc) else location
        segments = [segment for segment in path.split("/") if segment]

        if not segments:
            return None

        if "_history" in segments:
            history_index = segments.index("_history")
            if history_index >= 1:
                return segments[history_index - 1]
            return None

        if len(segments) >= 2:
            return segments[-1]
        return None

    def deduplicate_observations(
        self, entries: list[dict], patient_id: str
    ) -> list[dict]:
        """Remove bundle entries for observations that already exist in FHIR.

        Queries FHIR per unique date in the batch (typically 1-2 queries),
        builds (date, code, value) signatures, and filters out matches.

        Every reference to a removed entry — ``Observation.hasMember`` (a TNM
        stage group's members), ``partOf``, ``DocumentReference.context.related``,
        ``Encounter.reasonReference`` — is **repointed to the existing server
        observation** (``Observation/{id}``). Dropping without repointing left
        placeholders nothing in the bundle satisfies, which HAPI rejects with
        HAPI-0541, failing the whole document. An existing match without an
        ``id`` cannot be referenced, so its duplicate entry is kept rather
        than stranding referrers.

        Args:
            entries: Bundle entries from extraction
            patient_id: FHIR Patient.id for querying existing observations

        Returns:
            Filtered entries with duplicates removed and referrers repointed
        """
        obs_entries = [
            e
            for e in entries
            if e.get("resource", {}).get("resourceType") == "Observation"
        ]
        if not obs_entries:
            return entries

        # Collect unique dates from new observations
        dates: set[str] = set()
        for entry in obs_entries:
            if date := entry["resource"].get("effectiveDateTime"):
                dates.add(date[:10])
        if not dates:
            return entries

        # Existing signature -> the server reference that satisfies it. Only
        # id-carrying matches count: without an id there is nothing referrers
        # could be repointed to.
        existing_by_sig: dict[tuple[str, str, str], str] = {}
        for date in dates:
            try:
                existing = self.search_patient_resources(
                    patient_id, "Observation", params={"date": date}
                )
                for obs in existing:
                    if (sig := _observation_signature(obs)) and (oid := obs.get("id")):
                        existing_by_sig.setdefault(sig, f"Observation/{oid}")
            except Exception as e:
                logger.warning(f"Failed to fetch observations for dedup on {date}: {e}")

        if not existing_by_sig:
            return entries

        # Filter out duplicates, mapping each dropped entry's placeholder to
        # its server survivor.
        other_entries = [
            e
            for e in entries
            if e.get("resource", {}).get("resourceType") != "Observation"
        ]
        kept: list[dict] = []
        repoint: dict[str, str] = {}
        skipped = 0
        for entry in obs_entries:
            sig = _observation_signature(entry["resource"])
            survivor = existing_by_sig.get(sig) if sig else None
            if survivor is not None:
                skipped += 1
                logger.debug(f"Skipping duplicate observation: {sig}")
                if full_url := entry.get("fullUrl"):
                    repoint[full_url] = survivor
            else:
                kept.append(entry)

        if skipped:
            logger.info(f"Deduplicated {skipped} observation(s)")

        result = other_entries + kept
        _rewrite_refs(result, repoint)
        # Backstop only: the repointing above should leave nothing dangling.
        return _filter_stale_refs(result)

    @staticmethod
    def _extract_error_message(outcome: dict, status: str = "") -> str:
        """Extract error message from OperationOutcome."""
        issues = outcome.get("issue", [])
        if issues:
            issue = issues[0]
            msg = (
                issue.get("diagnostics")
                or issue.get("details", {}).get("text")
                or issue.get("code")
            )
            location = issue.get("expression") or issue.get("location")
            if location:
                if isinstance(location, list):
                    loc_str = ", ".join(location)
                else:
                    loc_str = location
                msg = f"{msg} at {loc_str}" if msg else loc_str
            if msg:
                return msg
        if outcome:
            logger.debug(f"Full OperationOutcome: {json.dumps(outcome)}")
        return f"HTTP {status}" if status else "Unknown error"
