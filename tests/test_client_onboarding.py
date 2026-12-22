import io
from datetime import date, timedelta
from types import SimpleNamespace

import pytest
from fastapi import UploadFile
from PIL import Image
from pydantic import ValidationError

from app.schemas.client import ClientCreate
from app.schemas.client_invite import ClientIntakeCreate
from app.schemas.vetting import VettingDrivingDetails
from app.routers.client_vetting import _save_client_driving_details
from app.core.errors import ValidationFailedError
from app.services.client_verification import missing_client_verification_requirements
from app.services.document_security import assert_allowed_content_type
from app.services.image_processing import process_upload


def basic_client_payload(**values):
    return {
        "first_name": "Amina",
        "last_name": "Otieno",
        "phone": "+254700000000",
        "id_number": "12345678",
        **values,
    }


def test_basic_client_can_be_created_before_driving_details_or_documents():
    client = ClientCreate(**basic_client_payload())

    assert client.driving_arrangement == "pending"
    assert client.dl_number is None
    assert client.driver is None


def test_public_intake_accepts_basic_details_without_driving_info_or_documents():
    client = ClientIntakeCreate(
        **basic_client_payload(id_type="national_id")
    )

    assert client.driving_arrangement == "pending"
    assert client.id_image_front is None
    assert client.dl_image_front is None


def test_public_intake_does_not_accept_an_id_back_upload_field():
    assert "id_image_back" not in ClientIntakeCreate.model_fields


@pytest.mark.parametrize(
    "values",
    [
        {"dl_number": "DL-123"},
    ],
)
def test_self_drive_requires_licence_number_and_expiry_date(values):
    with pytest.raises(ValidationError):
        ClientCreate(**basic_client_payload(driving_arrangement="self_drive", **values))


def test_self_drive_does_not_require_licence_issue_date():
    client = ClientCreate(
        **basic_client_payload(
            driving_arrangement="self_drive",
            dl_number="DL-123",
            dl_expiry=date.today() + timedelta(days=30),
        )
    )

    assert client.dl_issued_date is None


def test_self_drive_accepts_complete_licence_details():
    client = ClientCreate(
        **basic_client_payload(
            driving_arrangement="self_drive",
            dl_number="DL-123",
            dl_issued_date=date.today() - timedelta(days=30),
            dl_expiry=date.today() + timedelta(days=30),
        )
    )

    assert client.dl_issued_date == date.today() - timedelta(days=30)


@pytest.mark.parametrize(
    "driver_dates",
    [
        {"dl_issued_date": date.today() - timedelta(days=30)},
    ],
)
def test_own_driver_still_requires_licence_expiry_date(driver_dates):
    driver = {
        "full_name": "Brian Otieno",
        "phone": "+254711111111",
        "id_number": "87654321",
        "dl_number": "DL-456",
        **driver_dates,
    }

    with pytest.raises(ValidationError):
        ClientCreate(**basic_client_payload(driving_arrangement="own_driver", driver=driver))


def test_own_driver_accepts_complete_licence_details():
    client = ClientCreate(
        **basic_client_payload(
            driving_arrangement="own_driver",
            driver={
                "full_name": "Brian Otieno",
                "phone": "+254711111111",
                "id_number": "87654321",
                "dl_number": "DL-456",
                "dl_issued_date": date.today() - timedelta(days=30),
                "dl_expiry": date.today() + timedelta(days=30),
            },
        )
    )

    assert client.driver is not None
    assert client.driver.dl_issued_date == date.today() - timedelta(days=30)


def test_own_driver_does_not_require_licence_issue_date():
    client = ClientCreate(
        **basic_client_payload(
            driving_arrangement="own_driver",
            driver={
                "full_name": "Brian Otieno",
                "phone": "+254711111111",
                "id_number": "87654321",
                "dl_number": "DL-456",
                "dl_expiry": date.today() + timedelta(days=30),
            },
        )
    )

    assert client.driver is not None
    assert client.driver.dl_issued_date is None


def test_verification_does_not_require_self_drive_issue_date():
    details = VettingDrivingDetails(
        driving_arrangement="self_drive",
        dl_number="DL-123",
        dl_expiry=date.today() + timedelta(days=30),
    )

    assert details.dl_issued_date is None


def test_verification_still_requires_self_drive_licence_number_and_expiry():
    with pytest.raises(ValidationError):
        VettingDrivingDetails(
            driving_arrangement="self_drive",
            dl_number="DL-123",
        )


def test_verification_does_not_require_my_driver_issue_date():
    details = VettingDrivingDetails(
        driving_arrangement="own_driver",
        driver_full_name="Brian Otieno",
        driver_phone="+254711111111",
        driver_id_number="87654321",
        driver_dl_number="DL-456",
        driver_dl_expiry=date.today() + timedelta(days=30),
    )

    assert details.driver_dl_issued_date is None


@pytest.mark.parametrize(
    "content_type",
    [
        "image/jpeg", "image/png", "image/webp", "image/heic",
        "image/heif", "image/avif", "image/bmp", "image/tiff",
    ],
)
def test_vetting_accepts_supported_mobile_image_types(content_type):
    assert_allowed_content_type(content_type, allow_pdf=False)


def test_vetting_accepts_pdf_document():
    assert_allowed_content_type("application/pdf", allow_pdf=True)


def test_vetting_rejects_pdf_selfie():
    with pytest.raises(ValidationFailedError):
        assert_allowed_content_type("application/pdf", allow_pdf=False)


@pytest.mark.asyncio
async def test_vetting_image_pipeline_processes_avif_upload():
    source = io.BytesIO()
    Image.new("RGB", (32, 32), color="blue").save(source, format="AVIF")
    upload = UploadFile(
        filename="identity.avif",
        file=io.BytesIO(source.getvalue()),
        headers={"content-type": "image/avif"},
    )

    processed, extension = await process_upload(upload, "compliance")

    assert processed
    assert extension == "jpg"


@pytest.mark.asyncio
async def test_vetting_image_pipeline_preserves_pdf_documents():
    pdf_bytes = b"%PDF-1.4\nverification document"
    upload = UploadFile(
        filename="identity.pdf",
        file=io.BytesIO(pdf_bytes),
        headers={"content-type": "application/pdf"},
    )

    processed, extension = await process_upload(upload, "compliance")

    assert processed == pdf_bytes
    assert extension == "pdf"


def test_verification_still_requires_my_driver_licence_expiry():
    with pytest.raises(ValidationError):
        VettingDrivingDetails(
            driving_arrangement="own_driver",
            driver_full_name="Brian Otieno",
            driver_phone="+254711111111",
            driver_id_number="87654321",
            driver_dl_number="DL-456",
        )


def test_saving_same_driving_details_preserves_uploaded_evidence():
    client = SimpleNamespace(
        driving_arrangement="self_drive",
        dl_number="DL-123",
        dl_expiry=date.today() + timedelta(days=30),
        dl_issued_date=None,
        dl_image_front="client-dl.jpg",
        driver_full_name=None,
        driver_phone=None,
        driver_id_number=None,
        driver_dl_number=None,
        driver_dl_expiry=None,
        driver_dl_issued_date=None,
        driver_id_image_front=None,
        driver_dl_image_front=None,
    )
    payload = VettingDrivingDetails(
        driving_arrangement="self_drive",
        dl_number="dl-123",
        dl_expiry=date.today() + timedelta(days=30),
    )

    _save_client_driving_details(client, payload)

    assert client.dl_image_front == "client-dl.jpg"


def test_changing_driving_details_clears_stale_evidence():
    client = SimpleNamespace(
        driving_arrangement="self_drive",
        dl_number="DL-123",
        dl_expiry=date.today() + timedelta(days=30),
        dl_issued_date=None,
        dl_image_front="client-dl.jpg",
        driver_full_name=None,
        driver_phone=None,
        driver_id_number=None,
        driver_dl_number=None,
        driver_dl_expiry=None,
        driver_dl_issued_date=None,
        driver_id_image_front=None,
        driver_dl_image_front=None,
    )
    payload = VettingDrivingDetails(
        driving_arrangement="self_drive",
        dl_number="DL-456",
        dl_expiry=date.today() + timedelta(days=30),
    )

    _save_client_driving_details(client, payload)

    assert client.dl_number == "DL-456"
    assert client.dl_image_front is None


def test_saving_same_personal_driver_preserves_uploaded_evidence():
    expiry = date.today() + timedelta(days=30)
    client = SimpleNamespace(
        driving_arrangement="own_driver",
        dl_number=None,
        dl_expiry=None,
        dl_issued_date=None,
        dl_image_front=None,
        driver_full_name="Brian Otieno",
        driver_phone="+254711111111",
        driver_id_number="87654321",
        driver_dl_number="DL-456",
        driver_dl_expiry=expiry,
        driver_dl_issued_date=None,
        driver_id_image_front="driver-id.jpg",
        driver_dl_image_front="driver-dl.jpg",
    )
    payload = VettingDrivingDetails(
        driving_arrangement="own_driver",
        driver_full_name="Brian Otieno",
        driver_phone="+254711111111",
        driver_id_number="87654321",
        driver_dl_number="dl-456",
        driver_dl_expiry=expiry,
    )

    _save_client_driving_details(client, payload)

    assert client.driver_id_image_front == "driver-id.jpg"
    assert client.driver_dl_image_front == "driver-dl.jpg"


@pytest.mark.parametrize(
    "driving_details",
    [
        {
            "driving_arrangement": "self_drive",
            "dl_number": "DL-123",
            "dl_expiry": date.today() + timedelta(days=30),
            "dl_issued_date": None,
            "dl_image_front": "client-dl.jpg",
        },
        {
            "driving_arrangement": "own_driver",
            "driver_full_name": "Brian Otieno",
            "driver_phone": "+254711111111",
            "driver_id_number": "87654321",
            "driver_dl_number": "DL-456",
            "driver_dl_expiry": date.today() + timedelta(days=30),
            "driver_dl_issued_date": None,
            "driver_id_image_front": "driver-id.jpg",
            "driver_dl_image_front": "driver-dl.jpg",
        },
    ],
)
def test_activation_requirements_do_not_include_id_back_or_licence_issue_date(driving_details):
    client = SimpleNamespace(
        verification_status="verified",
        id_image_front="client-id-front.jpg",
        id_image_back=None,
        selfie_with_id_image="selfie.jpg",
        driving_arrangement=driving_details["driving_arrangement"],
        dl_number=driving_details.get("dl_number"),
        dl_expiry=driving_details.get("dl_expiry"),
        dl_issued_date=driving_details.get("dl_issued_date"),
        dl_image_front=driving_details.get("dl_image_front"),
        driver_full_name=driving_details.get("driver_full_name"),
        driver_phone=driving_details.get("driver_phone"),
        driver_id_number=driving_details.get("driver_id_number"),
        driver_dl_number=driving_details.get("driver_dl_number"),
        driver_dl_expiry=driving_details.get("driver_dl_expiry"),
        driver_dl_issued_date=driving_details.get("driver_dl_issued_date"),
        driver_id_image_front=driving_details.get("driver_id_image_front"),
        driver_dl_image_front=driving_details.get("driver_dl_image_front"),
    )

    assert missing_client_verification_requirements(client) == {}


# ── Invite submit → agency dashboard ────────────────────────────────────────

class _FakeResult:
    def __init__(self, value):
        self.value = value

    def scalars(self):
        return self

    def unique(self):
        return self

    def first(self):
        return self.value

    def all(self):
        return [] if self.value is None else list(self.value)


class _FakeSession:
    def __init__(self, results=()):
        self.results = list(results)
        self.added = []
        self.commits = 0

    async def execute(self, _statement):
        return _FakeResult(self.results.pop(0) if self.results else None)

    def add(self, value):
        self.added.append(value)

    async def flush(self):
        return None

    async def commit(self):
        self.commits += 1

    async def refresh(self, _value):
        return None

    async def rollback(self):
        return None


async def _none(*_args, **_kwargs):
    return None


@pytest.mark.asyncio
async def test_invite_submission_clears_cached_client_list_so_agency_sees_client(monkeypatch):
    from datetime import datetime, timezone
    from fastapi import Request

    from app.models.client_invite import ClientInvite, ClientInviteStatus
    from app.routers import client_invites

    invite = ClientInvite(
        id=5,
        tenant_id=7,
        token="tok",
        status=ClientInviteStatus.pending,
        expires_at=datetime.now(timezone.utc) + timedelta(days=3),
        uploaded_files={},
    )
    # invite lookup, invite documents, release unused, hand over, quotation
    db = _FakeSession(results=[invite, None, None, None, None])
    cleared = []

    async def no_conflicts(*_args, **_kwargs):
        return []

    async def no_flags(*_args, **_kwargs):
        return False, None

    async def record_clear(tenant_id):
        cleared.append((tenant_id, db.commits))

    monkeypatch.setattr(client_invites, "set_public_rls_context", _none)
    monkeypatch.setattr(client_invites, "set_rls_context", _none)
    monkeypatch.setattr(client_invites, "collect_client_identity_conflicts", no_conflicts)
    monkeypatch.setattr(client_invites, "compute_risk_flags", no_flags)
    monkeypatch.setattr(client_invites, "invalidate_client_cache", record_clear)

    await client_invites.submit_invite.__wrapped__(
        request=Request({"type": "http", "method": "POST", "path": "/clients/invite/tok", "headers": []}),
        token="tok",
        payload=ClientIntakeCreate(**basic_client_payload(id_type="national_id")),
        db=db,
    )

    assert invite.status == ClientInviteStatus.accepted
    assert len(db.added) == 1
    # Cleared for the invite's agency, and only after the client was saved.
    assert cleared == [(7, 1)]


@pytest.mark.asyncio
async def test_invite_submission_ignores_portal_fields_from_the_public_form(monkeypatch):
    from datetime import datetime, timezone
    from fastapi import Request

    from app.models.client_invite import ClientInvite, ClientInviteStatus
    from app.routers import client_invites

    invite = ClientInvite(
        id=5, tenant_id=7, token="tok", status=ClientInviteStatus.pending,
        expires_at=datetime.now(timezone.utc) + timedelta(days=3), uploaded_files={},
    )
    db = _FakeSession(results=[invite, None, None, None, None])

    async def no_conflicts(*_args, **_kwargs):
        return []

    async def no_flags(*_args, **_kwargs):
        return False, None

    monkeypatch.setattr(client_invites, "set_public_rls_context", _none)
    monkeypatch.setattr(client_invites, "set_rls_context", _none)
    monkeypatch.setattr(client_invites, "collect_client_identity_conflicts", no_conflicts)
    monkeypatch.setattr(client_invites, "compute_risk_flags", no_flags)
    monkeypatch.setattr(client_invites, "invalidate_client_cache", _none)

    await client_invites.submit_invite.__wrapped__(
        request=Request({"type": "http", "method": "POST", "path": "/clients/invite/tok", "headers": []}),
        token="tok",
        payload=ClientIntakeCreate(**basic_client_payload(
            id_type="national_id", is_portal_user=True, password="sneaky-password",
        )),
        db=db,
    )

    client = db.added[0]
    assert not client.is_portal_user
    assert client.password_hash is None



# ── Rate limits are per visitor ─────────────────────────────────────────────

def _req(headers, client=("10.0.0.1", 1234)):
    from fastapi import Request
    return Request({
        "type": "http", "method": "GET", "path": "/",
        "headers": [(k.lower().encode(), v.encode()) for k, v in headers.items()],
        "client": client,
    })


def test_rate_limit_key_uses_cloudflare_visitor_address():
    from app.core.limiter import client_ip
    assert client_ip(_req({"CF-Connecting-IP": "41.90.1.2"})) == "41.90.1.2"


def test_rate_limit_key_ignores_headers_a_visitor_can_set_themselves():
    from app.core.limiter import client_ip
    spoofed = {"X-Forwarded-For": "1.2.3.4", "True-Client-IP": "5.6.7.8"}
    assert client_ip(_req(spoofed)) == "10.0.0.1"


def test_rate_limit_key_ignores_a_malformed_cloudflare_header():
    from app.core.limiter import client_ip
    assert client_ip(_req({"CF-Connecting-IP": "not-an-ip"})) == "10.0.0.1"
