from datetime import UTC, date, datetime
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.api.deps import get_clock
from app.db.session import get_session_factory
from app.modules.audit.model import AuditEvent
from app.modules.imports.apply import apply_rows
from app.modules.imports.validation import ValidRow
from app.modules.invoices.model import Invoice
from app.modules.messages.model import Message
from app.modules.roles.model import Role
from app.modules.students.model import Student
from app.modules.users.model import User

STUDENTS_URL = "/api/v1/students"
INVOICES_URL = "/api/v1/invoices"
AUDIT_URL = "/api/v1/audit-events"
DASHBOARD_URL = "/api/v1/dashboard/summary"
REPORTS_URL = "/api/v1/reports/billing"


async def make_student(
    nim: str,
    name: str,
    *,
    study_program: str = "Teknik Informatika",
    cohort: str = "2022",
    phone: str | None = "+6281234567890",
    phone_status: str = "valid",
) -> int:
    async with get_session_factory()() as db:
        student = Student(
            nim=nim,
            name=name,
            study_program=study_program,
            cohort=cohort,
            phone=phone,
            phone_status=phone_status,
        )
        db.add(student)
        await db.commit()
        return student.id


async def make_invoice(
    student_id: int,
    code: str,
    *,
    semester: str = "2025/2026 Ganjil",
    amount: int = 5_000_000,
    due_date: date = date(2026, 11, 15),
    status: str = "unpaid",
    paid_via: str | None = None,
    paid_at: date | None = None,
) -> int:
    async with get_session_factory()() as db:
        invoice = Invoice(
            invoice_code=code,
            student_id=student_id,
            semester=semester,
            amount=amount,
            due_date=due_date,
            status=status,
            paid_via=paid_via,
            paid_at=paid_at,
            source="siakad",
        )
        db.add(invoice)
        await db.commit()
        return invoice.id


async def audit_events(action: str) -> list[AuditEvent]:
    async with get_session_factory()() as db:
        result = await db.scalars(select(AuditEvent).where(AuditEvent.action == action))
        return list(result.all())


# --- students ---------------------------------------------------------------------------------


async def test_students_list_search_filter_and_pagination(
    client: httpx.AsyncClient, staf_headers: dict[str, str]
) -> None:
    await make_student("2201", "Budi Santoso")
    await make_student("2202", "Siti Aminah", study_program="Akuntansi", cohort="2023")
    await make_student("2203", "Budi Hartono", phone=None, phone_status="missing")

    everything = await client.get(STUDENTS_URL, headers=staf_headers)
    assert everything.status_code == 200
    assert everything.json()["total"] == 3

    by_name = await client.get(STUDENTS_URL, params={"search": "budi"}, headers=staf_headers)
    assert {row["nim"] for row in by_name.json()["items"]} == {"2201", "2203"}

    by_nim = await client.get(STUDENTS_URL, params={"search": "2202"}, headers=staf_headers)
    assert [row["name"] for row in by_nim.json()["items"]] == ["Siti Aminah"]

    by_program = await client.get(
        STUDENTS_URL, params={"study_program": "Akuntansi"}, headers=staf_headers
    )
    assert [row["nim"] for row in by_program.json()["items"]] == ["2202"]

    by_cohort = await client.get(STUDENTS_URL, params={"cohort": "2022"}, headers=staf_headers)
    assert {row["nim"] for row in by_cohort.json()["items"]} == {"2201", "2203"}

    by_status = await client.get(
        STUDENTS_URL, params={"phone_status": "missing"}, headers=staf_headers
    )
    assert [row["nim"] for row in by_status.json()["items"]] == ["2203"]

    page = await client.get(
        STUDENTS_URL,
        params={"page": 2, "page_size": 2, "sort_by": "nim", "sort_order": "asc"},
        headers=staf_headers,
    )
    body = page.json()
    assert body["total"] == 3
    assert body["page"] == 2
    assert body["page_size"] == 2
    assert [row["nim"] for row in body["items"]] == ["2203"]


async def test_students_search_escapes_like_wildcards(
    client: httpx.AsyncClient, staf_headers: dict[str, str]
) -> None:
    await make_student("2201", "Budi Santoso")

    response = await client.get(STUDENTS_URL, params={"search": "%"}, headers=staf_headers)

    assert response.json()["total"] == 0


async def test_students_rejects_unknown_sort_and_filter_values(
    client: httpx.AsyncClient, staf_headers: dict[str, str]
) -> None:
    bad_sort = await client.get(STUDENTS_URL, params={"sort_by": "phone"}, headers=staf_headers)
    assert bad_sort.status_code == 422

    bad_status = await client.get(
        STUDENTS_URL, params={"phone_status": "bogus"}, headers=staf_headers
    )
    assert bad_status.status_code == 422


async def test_get_student_and_not_found(
    client: httpx.AsyncClient, staf_headers: dict[str, str]
) -> None:
    student_id = await make_student("2201", "Budi Santoso")

    found = await client.get(f"{STUDENTS_URL}/{student_id}", headers=staf_headers)
    assert found.status_code == 200
    assert found.json()["nim"] == "2201"
    assert found.json()["phone"] == "+6281234567890"
    assert found.json()["phone_status"] == "valid"

    missing = await client.get(f"{STUDENTS_URL}/9999", headers=staf_headers)
    assert missing.status_code == 404


async def test_students_filter_options_lists_distinct_values_sorted(
    client: httpx.AsyncClient, staf_headers: dict[str, str]
) -> None:
    await make_student("2201", "Budi")
    await make_student("2202", "Siti", study_program="Akuntansi", cohort="2023")
    await make_student("2203", "Andi", study_program="Akuntansi", cohort="2022")
    await make_student("2204", "Tanpa Data", study_program="", cohort="")
    gone_id = await make_student("2205", "Dihapus", study_program="Hukum", cohort="2019")
    async with get_session_factory()() as db:
        gone = await db.get(Student, gone_id)
        assert gone is not None
        gone.deleted_at = datetime(2026, 10, 1, tzinfo=UTC)
        await db.commit()

    response = await client.get(f"{STUDENTS_URL}/filter-options", headers=staf_headers)

    assert response.status_code == 200
    # distinct, no blanks, soft-deleted rows ignored; programs A-Z, cohorts newest first
    assert response.json() == {
        "study_programs": ["Akuntansi", "Teknik Informatika"],
        "cohorts": ["2023", "2022"],
    }


async def test_students_filter_options_empty_without_students(
    client: httpx.AsyncClient, staf_headers: dict[str, str]
) -> None:
    response = await client.get(f"{STUDENTS_URL}/filter-options", headers=staf_headers)

    assert response.status_code == 200
    assert response.json() == {"study_programs": [], "cohorts": []}


async def test_patch_student_phone_valid_normalises_and_audits(
    client: httpx.AsyncClient, staf_headers: dict[str, str]
) -> None:
    student_id = await make_student("2201", "Budi", phone=None, phone_status="missing")

    response = await client.patch(
        f"{STUDENTS_URL}/{student_id}", json={"phone": "0857-1111-2222"}, headers=staf_headers
    )

    assert response.status_code == 200
    assert response.json()["phone"] == "+6285711112222"
    assert response.json()["phone_status"] == "valid"

    events = await audit_events("student.phone_changed")
    assert len(events) == 1
    assert events[0].actor == "staf@example.com"
    assert events[0].entity == "student"
    assert events[0].entity_id == str(student_id)
    serialised = str(events[0].detail)
    assert "2222" in serialised
    assert "6285711112222" not in serialised  # never the full number
    assert "085711112222" not in serialised


async def test_patch_student_phone_invalid_is_rejected_and_unchanged(
    client: httpx.AsyncClient, staf_headers: dict[str, str]
) -> None:
    student_id = await make_student("2201", "Budi")

    response = await client.patch(
        f"{STUDENTS_URL}/{student_id}", json={"phone": "12345"}, headers=staf_headers
    )

    assert response.status_code == 422
    assert "nomor" in response.json()["error"]["message"].lower()
    after = await client.get(f"{STUDENTS_URL}/{student_id}", headers=staf_headers)
    assert after.json()["phone"] == "+6281234567890"
    assert after.json()["phone_status"] == "valid"
    assert await audit_events("student.phone_changed") == []


@pytest.mark.parametrize("cleared", [None, "", "   "])
async def test_patch_student_phone_can_be_cleared(
    client: httpx.AsyncClient, staf_headers: dict[str, str], cleared: str | None
) -> None:
    student_id = await make_student("2201", "Budi")

    response = await client.patch(
        f"{STUDENTS_URL}/{student_id}", json={"phone": cleared}, headers=staf_headers
    )

    assert response.status_code == 200
    assert response.json()["phone"] is None
    assert response.json()["phone_status"] == "missing"
    assert len(await audit_events("student.phone_changed")) == 1


async def test_patch_student_phone_requires_phone_field_and_allows_shared_numbers(
    client: httpx.AsyncClient, staf_headers: dict[str, str]
) -> None:
    first = await make_student("2201", "Kakak")
    second = await make_student("2202", "Adik", phone=None, phone_status="missing")

    missing_field = await client.patch(f"{STUDENTS_URL}/{first}", json={}, headers=staf_headers)
    assert missing_field.status_code == 422

    shared = await client.patch(
        f"{STUDENTS_URL}/{second}", json={"phone": "+6281234567890"}, headers=staf_headers
    )
    assert shared.status_code == 200  # siblings may share a number


async def test_patch_student_same_phone_writes_no_audit(
    client: httpx.AsyncClient, staf_headers: dict[str, str]
) -> None:
    student_id = await make_student("2201", "Budi")

    response = await client.patch(
        f"{STUDENTS_URL}/{student_id}", json={"phone": "081234567890"}, headers=staf_headers
    )

    assert response.status_code == 200
    assert await audit_events("student.phone_changed") == []


async def test_patch_student_not_found(
    client: httpx.AsyncClient, staf_headers: dict[str, str]
) -> None:
    response = await client.patch(
        f"{STUDENTS_URL}/9999", json={"phone": "081234567890"}, headers=staf_headers
    )
    assert response.status_code == 404


# --- invoices ---------------------------------------------------------------------------------


async def test_invoices_list_embeds_student_and_filters(
    client: httpx.AsyncClient, staf_headers: dict[str, str]
) -> None:
    budi = await make_student("2201", "Budi Santoso")
    siti = await make_student("2202", "Siti Aminah")
    await make_invoice(budi, "INV-1", due_date=date(2026, 11, 1))
    await make_invoice(budi, "INV-2", due_date=date(2026, 12, 1), semester="2025/2026 Genap")
    await make_invoice(siti, "INV-3", due_date=date(2026, 11, 20), status="paid", paid_via="sipema")

    everything = await client.get(INVOICES_URL, headers=staf_headers)
    assert everything.status_code == 200
    body = everything.json()
    assert body["total"] == 3
    first = next(row for row in body["items"] if row["invoice_code"] == "INV-1")
    assert first["student"] == {"id": budi, "nim": "2201", "name": "Budi Santoso"}
    assert first["amount"] == 5_000_000
    assert first["due_date"] == "2026-11-01"
    assert first["status"] == "unpaid"

    # default sort is due_date, newest first
    assert [row["invoice_code"] for row in body["items"]] == ["INV-2", "INV-3", "INV-1"]

    by_status = await client.get(INVOICES_URL, params={"status": "paid"}, headers=staf_headers)
    assert [row["invoice_code"] for row in by_status.json()["items"]] == ["INV-3"]

    by_semester = await client.get(
        INVOICES_URL, params={"semester": "2025/2026 Genap"}, headers=staf_headers
    )
    assert [row["invoice_code"] for row in by_semester.json()["items"]] == ["INV-2"]

    by_range = await client.get(
        INVOICES_URL,
        params={"due_from": "2026-11-10", "due_to": "2026-12-01"},
        headers=staf_headers,
    )
    assert {row["invoice_code"] for row in by_range.json()["items"]} == {"INV-2", "INV-3"}

    by_student = await client.get(INVOICES_URL, params={"student_id": siti}, headers=staf_headers)
    assert [row["invoice_code"] for row in by_student.json()["items"]] == ["INV-3"]

    searched = await client.get(INVOICES_URL, params={"search": "inv-2"}, headers=staf_headers)
    assert [row["invoice_code"] for row in searched.json()["items"]] == ["INV-2"]

    by_student_name = await client.get(
        INVOICES_URL, params={"search": "aminah"}, headers=staf_headers
    )
    assert [row["invoice_code"] for row in by_student_name.json()["items"]] == ["INV-3"]


async def test_invoices_filter_options_lists_distinct_semesters_sorted(
    client: httpx.AsyncClient, staf_headers: dict[str, str]
) -> None:
    student = await make_student("2201", "Budi")
    await make_invoice(student, "INV-1", semester="2024/2025 Ganjil")
    await make_invoice(student, "INV-2", semester="2025/2026 Ganjil")
    await make_invoice(student, "INV-3", semester="2024/2025 Ganjil")

    response = await client.get(f"{INVOICES_URL}/filter-options", headers=staf_headers)
    assert response.status_code == 200
    assert response.json() == {
        "semesters": ["2025/2026 Ganjil", "2024/2025 Ganjil"],
    }


async def test_invoices_filter_options_empty_without_invoices(
    client: httpx.AsyncClient, staf_headers: dict[str, str]
) -> None:
    response = await client.get(f"{INVOICES_URL}/filter-options", headers=staf_headers)
    assert response.status_code == 200
    assert response.json() == {"semesters": []}


async def test_invoices_pagination_and_sort_whitelist(
    client: httpx.AsyncClient, staf_headers: dict[str, str]
) -> None:
    student_id = await make_student("2201", "Budi")
    for index in range(5):
        await make_invoice(student_id, f"INV-{index}", amount=1000 * (index + 1))

    page = await client.get(
        INVOICES_URL,
        params={"page": 2, "page_size": 2, "sort_by": "amount", "sort_order": "asc"},
        headers=staf_headers,
    )
    body = page.json()
    assert body["total"] == 5
    assert [row["amount"] for row in body["items"]] == [3000, 4000]

    bad = await client.get(INVOICES_URL, params={"sort_by": "source"}, headers=staf_headers)
    assert bad.status_code == 422
    bad_status = await client.get(INVOICES_URL, params={"status": "bogus"}, headers=staf_headers)
    assert bad_status.status_code == 422


def freeze_clock(app: FastAPI, instant: datetime) -> None:
    app.dependency_overrides[get_clock] = lambda: lambda: instant


@pytest.mark.parametrize(
    ("instant", "expected_paid_at"),
    [
        # 18:00 UTC is already the next day in Jakarta (UTC+7): the local date must win.
        (datetime(2026, 10, 31, 18, 0, tzinfo=UTC), "2026-11-01"),
        (datetime(2026, 10, 31, 16, 59, tzinfo=UTC), "2026-10-31"),
    ],
)
async def test_invoice_marked_paid_sets_paid_at_to_local_date(
    app: FastAPI,
    client: httpx.AsyncClient,
    staf_headers: dict[str, str],
    instant: datetime,
    expected_paid_at: str,
) -> None:
    student_id = await make_student("2201", "Budi")
    invoice_id = await make_invoice(student_id, "INV-1")
    freeze_clock(app, instant)

    response = await client.patch(
        f"{INVOICES_URL}/{invoice_id}/status", json={"status": "paid"}, headers=staf_headers
    )

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "paid"
    assert body["paid_via"] is None
    assert body["paid_at"] == expected_paid_at
    events = await audit_events("invoice.status_changed")
    assert len(events) == 1
    assert events[0].detail == {"from": "unpaid", "to": "paid"}


async def test_student_phone_update_uses_injected_clock(
    app: FastAPI, client: httpx.AsyncClient, staf_headers: dict[str, str]
) -> None:
    student_id = await make_student("2201", "Budi")
    instant = datetime(2026, 10, 31, 18, 0, tzinfo=UTC)
    freeze_clock(app, instant)

    response = await client.patch(
        f"{STUDENTS_URL}/{student_id}", json={"phone": "0857-1111-2222"}, headers=staf_headers
    )

    assert response.status_code == 200
    assert response.json()["updated_at"].startswith("2026-10-31T18:00:00")


async def test_same_status_patch_leaves_paid_at_untouched(
    client: httpx.AsyncClient, staf_headers: dict[str, str]
) -> None:
    student_id = await make_student("2201", "Budi")
    invoice_id = await make_invoice(
        student_id, "INV-1", status="paid", paid_via="siakad", paid_at=date(2026, 10, 1)
    )

    response = await client.patch(
        f"{INVOICES_URL}/{invoice_id}/status", json={"status": "paid"}, headers=staf_headers
    )

    assert response.status_code == 200
    assert response.json()["paid_at"] == "2026-10-01"
    assert response.json()["paid_via"] == "siakad"
    assert await audit_events("invoice.status_changed") == []


async def test_invoice_status_revert_is_audited(
    client: httpx.AsyncClient, staf_headers: dict[str, str]
) -> None:
    student_id = await make_student("2201", "Budi")
    invoice_id = await make_invoice(
        student_id, "INV-1", status="paid", paid_via="siakad", paid_at=date(2026, 10, 1)
    )

    response = await client.patch(
        f"{INVOICES_URL}/{invoice_id}/status", json={"status": "unpaid"}, headers=staf_headers
    )

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "unpaid"
    assert body["paid_at"] is None
    assert body["paid_via"] is None
    events = await audit_events("invoice.status_changed")
    assert len(events) == 1
    assert events[0].actor == "staf@example.com"
    assert events[0].entity == "invoice"
    assert events[0].entity_id == str(invoice_id)
    assert events[0].detail == {"from": "paid", "to": "unpaid"}


async def test_invoice_paid_keeps_existing_paid_via(
    client: httpx.AsyncClient, staf_headers: dict[str, str]
) -> None:
    student_id = await make_student("2201", "Budi")
    invoice_id = await make_invoice(student_id, "INV-1", paid_via="sipema")

    response = await client.patch(
        f"{INVOICES_URL}/{invoice_id}/status", json={"status": "paid"}, headers=staf_headers
    )

    assert response.json()["paid_via"] == "sipema"


async def test_invoice_same_status_is_noop_without_audit(
    client: httpx.AsyncClient, staf_headers: dict[str, str]
) -> None:
    student_id = await make_student("2201", "Budi")
    invoice_id = await make_invoice(student_id, "INV-1")

    response = await client.patch(
        f"{INVOICES_URL}/{invoice_id}/status", json={"status": "unpaid"}, headers=staf_headers
    )

    assert response.status_code == 200
    assert response.json()["status"] == "unpaid"
    assert await audit_events("invoice.status_changed") == []


async def test_invoice_status_rejects_unknown_value_and_missing_invoice(
    client: httpx.AsyncClient, staf_headers: dict[str, str]
) -> None:
    student_id = await make_student("2201", "Budi")
    invoice_id = await make_invoice(student_id, "INV-1")

    bad = await client.patch(
        f"{INVOICES_URL}/{invoice_id}/status", json={"status": "refunded"}, headers=staf_headers
    )
    assert bad.status_code == 422

    missing = await client.patch(
        f"{INVOICES_URL}/9999/status", json={"status": "paid"}, headers=staf_headers
    )
    assert missing.status_code == 404


async def test_invoice_code_is_unique_at_database_level() -> None:
    student_id = await make_student("2201", "Budi")
    await make_invoice(student_id, "INV-1")
    with pytest.raises(IntegrityError):
        await make_invoice(student_id, "INV-1")


# --- access control ---------------------------------------------------------------------------


READ_ENDPOINTS = [
    STUDENTS_URL,
    f"{STUDENTS_URL}/1",
    f"{STUDENTS_URL}/filter-options",
    INVOICES_URL,
    f"{INVOICES_URL}/filter-options",
]
WRITE_ENDPOINTS: list[tuple[str, dict[str, Any]]] = [
    (f"{STUDENTS_URL}/1", {"phone": "081234567890"}),
    (f"{INVOICES_URL}/1/status", {"status": "paid"}),
]


@pytest.mark.parametrize("url", READ_ENDPOINTS)
async def test_read_endpoints_require_authentication(client: httpx.AsyncClient, url: str) -> None:
    assert (await client.get(url)).status_code == 401


@pytest.mark.parametrize(("url", "body"), WRITE_ENDPOINTS)
async def test_write_endpoints_require_authentication(
    client: httpx.AsyncClient, url: str, body: dict[str, Any]
) -> None:
    assert (await client.patch(url, json=body)).status_code == 401


@pytest.mark.parametrize("url", READ_ENDPOINTS)
async def test_pimpinan_cannot_read_students_or_invoices(
    client: httpx.AsyncClient, pimpinan_headers: dict[str, str], url: str
) -> None:
    assert (await client.get(url, headers=pimpinan_headers)).status_code == 403


@pytest.mark.parametrize(("url", "body"), WRITE_ENDPOINTS)
async def test_pimpinan_cannot_write(
    client: httpx.AsyncClient, pimpinan_headers: dict[str, str], url: str, body: dict[str, Any]
) -> None:
    assert (await client.patch(url, json=body, headers=pimpinan_headers)).status_code == 403


async def test_admin_can_read_students_and_invoices(
    client: httpx.AsyncClient, admin_headers: dict[str, str]
) -> None:
    assert (await client.get(STUDENTS_URL, headers=admin_headers)).status_code == 200
    assert (await client.get(INVOICES_URL, headers=admin_headers)).status_code == 200


async def test_audit_log_lists_new_events(
    client: httpx.AsyncClient, admin_headers: dict[str, str]
) -> None:
    student_id = await make_student("2201", "Budi")
    invoice_id = await make_invoice(student_id, "INV-1")
    await client.patch(
        f"{INVOICES_URL}/{invoice_id}/status", json={"status": "paid"}, headers=admin_headers
    )

    response = await client.get(
        AUDIT_URL, params={"action": "invoice.status_changed"}, headers=admin_headers
    )

    assert response.json()["total"] == 1


# --- soft delete and restore ------------------------------------------------------------------


async def _make_message(
    student_id: int,
    invoice_id: int,
    *,
    status: str = "queued",
    provider_message_id: str | None = None,
) -> int:
    async with get_session_factory()() as db:
        msg = Message(
            student_id=student_id,
            invoice_id=invoice_id,
            kind="manual",
            scheduled_date=date(2026, 11, 1),
            body="Pengingat tagihan",
            status=status,
            provider_message_id=provider_message_id,
        )
        db.add(msg)
        await db.commit()
        return msg.id


async def _make_readonly_headers(client: httpx.AsyncClient) -> dict[str, str]:
    from app.core.permissions import INVOICES_READ
    from app.core.security import hash_password
    from app.modules.roles.model import Permission
    from tests.helpers import PASSWORD, auth_headers

    async with get_session_factory()() as db:
        perm = await db.scalar(select(Permission).where(Permission.code == INVOICES_READ))
        assert perm is not None
        role = Role(
            name="invoice_viewer",
            description="Viewer",
            is_system=False,
            permissions=[perm],
        )
        db.add(role)
        await db.flush()
        user = User(
            email="viewer@example.com",
            full_name="Viewer",
            password_hash=hash_password(PASSWORD),
            is_active=True,
            roles=[role],
        )
        db.add(user)
        await db.commit()
    return await auth_headers(client, "viewer@example.com")


async def test_invoice_soft_delete_hides_from_lists_dashboard_reports_and_audits(
    app: FastAPI, client: httpx.AsyncClient, staf_headers: dict[str, str]
) -> None:
    student_id = await make_student("2201", "Budi")
    deleted_id = await make_invoice(
        student_id, "INV-DEL", semester="2024/2025 Ganjil", amount=1_500_000, status="paid"
    )
    active_id = await make_invoice(
        student_id, "INV-KEEP", semester="2025/2026 Ganjil", amount=2_000_000, status="unpaid"
    )
    instant = datetime(2026, 11, 20, 10, 0, tzinfo=UTC)
    freeze_clock(app, instant)

    response = await client.delete(
        f"{INVOICES_URL}/{deleted_id}",
        params={"reason": "  Data trial dihapus di Civitas  "},
        headers=staf_headers,
    )
    assert response.status_code == 204

    # Hidden from active list & filter options
    active_list = await client.get(INVOICES_URL, headers=staf_headers)
    assert active_list.status_code == 200
    assert [row["id"] for row in active_list.json()["items"]] == [active_id]

    active_filters = await client.get(f"{INVOICES_URL}/filter-options", headers=staf_headers)
    assert active_filters.json() == {"semesters": ["2025/2026 Ganjil"]}

    # Excluded from dashboard and reports
    dashboard = await client.get(DASHBOARD_URL, headers=staf_headers)
    assert dashboard.status_code == 200
    assert dashboard.json()["invoices"]["total"] == 1
    assert dashboard.json()["invoices"]["total_amount"] == 2_000_000
    assert dashboard.json()["invoices"]["paid"] == 0

    report = await client.get(REPORTS_URL, params={"preset": "weekly"}, headers=staf_headers)
    assert report.status_code == 200
    assert report.json()["summary"]["invoices"]["total"] == 1
    assert report.json()["summary"]["invoices"]["total_amount"] == 2_000_000

    # Audit event written
    events = await audit_events("invoice.deleted")
    assert len(events) == 1
    assert events[0].actor == "staf@example.com"
    assert events[0].entity == "invoice"
    assert events[0].entity_id == str(deleted_id)
    assert events[0].detail == {
        "invoice_code": "INV-DEL",
        "status": "paid",
        "amount": 1_500_000,
        "reason": "Data trial dihapus di Civitas",
    }


async def test_invoice_soft_delete_without_reason_stores_null(
    client: httpx.AsyncClient, staf_headers: dict[str, str]
) -> None:
    student_id = await make_student("2201", "Budi")
    invoice_id = await make_invoice(student_id, "INV-1")

    response = await client.delete(
        f"{INVOICES_URL}/{invoice_id}", params={"reason": "   "}, headers=staf_headers
    )
    assert response.status_code == 204

    deleted_list = await client.get(INVOICES_URL, params={"deleted": "true"}, headers=staf_headers)
    assert deleted_list.status_code == 200
    item = deleted_list.json()["items"][0]
    assert item["id"] == invoice_id
    assert item["delete_reason"] is None
    assert item["deleted_by"] == "staf@example.com"
    assert item["deleted_at"] is not None


async def test_invoice_soft_delete_cancels_pending_messages_and_keeps_sent(
    app: FastAPI, client: httpx.AsyncClient, staf_headers: dict[str, str]
) -> None:
    student_id = await make_student("2201", "Budi")
    invoice_id = await make_invoice(student_id, "INV-1")
    queued_id = await _make_message(student_id, invoice_id, status="queued")
    unassigned_sending_id = await _make_message(
        student_id, invoice_id, status="sending", provider_message_id=None
    )
    sent_id = await _make_message(
        student_id, invoice_id, status="sent", provider_message_id="wa-msg-1"
    )
    freeze_clock(app, datetime(2026, 11, 20, 12, 0, tzinfo=UTC))

    response = await client.delete(f"{INVOICES_URL}/{invoice_id}", headers=staf_headers)
    assert response.status_code == 204

    async with get_session_factory()() as db:
        queued = await db.get(Message, queued_id)
        unassigned = await db.get(Message, unassigned_sending_id)
        sent = await db.get(Message, sent_id)
        assert queued is not None
        assert queued.status == "cancelled"
        assert queued.cancel_reason == "manual"
        assert queued.error == "Tagihan dihapus oleh staf."
        assert unassigned is not None
        assert unassigned.status == "cancelled"
        assert unassigned.cancel_reason == "manual"
        assert sent is not None
        assert sent.status == "sent"


async def test_deleted_invoices_list_filter_options_sort_and_restore(
    app: FastAPI, client: httpx.AsyncClient, staf_headers: dict[str, str]
) -> None:
    student_id = await make_student("2201", "Budi")
    first_id = await make_invoice(
        student_id, "INV-1", semester="2024/2025 Ganjil", amount=1_000_000
    )
    second_id = await make_invoice(
        student_id, "INV-2", semester="2025/2026 Ganjil", amount=2_000_000
    )
    third_id = await make_invoice(student_id, "INV-3", semester="2025/2026 Genap", amount=3_000_000)

    freeze_clock(app, datetime(2026, 11, 20, 9, 0, tzinfo=UTC))
    assert (
        await client.delete(
            f"{INVOICES_URL}/{first_id}", params={"reason": "Trial"}, headers=staf_headers
        )
    ).status_code == 204

    freeze_clock(app, datetime(2026, 11, 21, 9, 0, tzinfo=UTC))
    assert (
        await client.delete(
            f"{INVOICES_URL}/{second_id}", params={"reason": "Salah input"}, headers=staf_headers
        )
    ).status_code == 204

    deleted_list = await client.get(
        INVOICES_URL,
        params={"deleted": "true", "sort_by": "deleted_at", "sort_order": "asc"},
        headers=staf_headers,
    )
    assert deleted_list.status_code == 200
    body = deleted_list.json()
    assert body["total"] == 2
    assert [row["id"] for row in body["items"]] == [first_id, second_id]
    assert body["items"][0]["delete_reason"] == "Trial"
    assert body["items"][0]["deleted_by"] == "staf@example.com"
    assert body["items"][1]["delete_reason"] == "Salah input"

    deleted_filters = await client.get(
        f"{INVOICES_URL}/filter-options", params={"deleted": "true"}, headers=staf_headers
    )
    assert deleted_filters.status_code == 200
    assert deleted_filters.json() == {"semesters": ["2025/2026 Ganjil", "2024/2025 Ganjil"]}

    # Restore the first invoice
    freeze_clock(app, datetime(2026, 11, 22, 9, 0, tzinfo=UTC))
    restored = await client.post(f"{INVOICES_URL}/{first_id}/restore", headers=staf_headers)
    assert restored.status_code == 200
    restored_body = restored.json()
    assert restored_body["id"] == first_id
    assert restored_body["deleted_at"] is None
    assert restored_body["deleted_by"] is None
    assert restored_body["delete_reason"] is None

    # Appears in active list and dashboard again
    active_list = await client.get(INVOICES_URL, headers=staf_headers)
    assert {row["id"] for row in active_list.json()["items"]} == {first_id, third_id}
    assert active_list.json()["total"] == 2

    dashboard = await client.get(DASHBOARD_URL, headers=staf_headers)
    assert dashboard.json()["invoices"]["total"] == 2
    assert dashboard.json()["invoices"]["total_amount"] == 4_000_000

    # Audit event written
    events = await audit_events("invoice.restored")
    assert len(events) == 1
    assert events[0].actor == "staf@example.com"
    assert events[0].entity_id == str(first_id)
    assert events[0].detail == {
        "invoice_code": "INV-1",
        "status": "unpaid",
        "amount": 1_000_000,
        "previous_reason": "Trial",
    }


async def test_invoice_delete_and_restore_error_cases(
    client: httpx.AsyncClient, staf_headers: dict[str, str]
) -> None:
    student_id = await make_student("2201", "Budi")
    invoice_id = await make_invoice(student_id, "INV-1")

    # Missing invoice
    assert (await client.delete(f"{INVOICES_URL}/9999", headers=staf_headers)).status_code == 404
    assert (
        await client.post(f"{INVOICES_URL}/9999/restore", headers=staf_headers)
    ).status_code == 404

    # Restore active invoice -> 409
    assert (
        await client.post(f"{INVOICES_URL}/{invoice_id}/restore", headers=staf_headers)
    ).status_code == 409

    # Delete twice -> second is 404
    first_del = await client.delete(f"{INVOICES_URL}/{invoice_id}", headers=staf_headers)
    assert first_del.status_code == 204
    second_del = await client.delete(f"{INVOICES_URL}/{invoice_id}", headers=staf_headers)
    assert second_del.status_code == 404

    # Restore when student is soft-deleted -> 409
    async with get_session_factory()() as db:
        student = await db.get(Student, student_id)
        assert student is not None
        student.deleted_at = datetime(2026, 11, 20, tzinfo=UTC)
        student.deleted_by = "admin@example.com"
        await db.commit()

    blocked = await client.post(f"{INVOICES_URL}/{invoice_id}/restore", headers=staf_headers)
    assert blocked.status_code == 409


async def test_invoice_delete_and_restore_access_control(
    client: httpx.AsyncClient, pimpinan_headers: dict[str, str]
) -> None:
    readonly_headers = await _make_readonly_headers(client)

    assert (await client.delete(f"{INVOICES_URL}/1")).status_code == 401
    assert (await client.post(f"{INVOICES_URL}/1/restore")).status_code == 401

    assert (await client.delete(f"{INVOICES_URL}/1", headers=pimpinan_headers)).status_code == 403
    assert (
        await client.post(f"{INVOICES_URL}/1/restore", headers=pimpinan_headers)
    ).status_code == 403

    assert (await client.delete(f"{INVOICES_URL}/1", headers=readonly_headers)).status_code == 403
    assert (
        await client.post(f"{INVOICES_URL}/1/restore", headers=readonly_headers)
    ).status_code == 403


async def test_reimport_restores_soft_deleted_invoice_and_clears_delete_reason(
    client: httpx.AsyncClient, staf_headers: dict[str, str]
) -> None:
    student_id = await make_student("2201", "Budi")
    invoice_id = await make_invoice(student_id, "INV-1")
    assert (
        await client.delete(
            f"{INVOICES_URL}/{invoice_id}", params={"reason": "Dihapus"}, headers=staf_headers
        )
    ).status_code == 204

    now = datetime(2026, 11, 25, 10, 0, tzinfo=UTC)
    row = ValidRow(
        row_number=2,
        nim="2201",
        name="Budi",
        study_program="Teknik Informatika",
        cohort="2022",
        phone="+6281234567890",
        invoice_code="INV-1",
        semester="2025/2026 Ganjil",
        amount=5_000_000,
        due_date=date(2026, 11, 15),
        status="unpaid",
        paid_at=None,
        paid_via=None,
        phone_raw="081234567890",
    )
    async with get_session_factory()() as db:
        await apply_rows(
            db, [row], source="siakad", actor="staf@example.com", now=now, today=now.date()
        )
        await db.commit()
        restored = await db.get(Invoice, invoice_id)
        assert restored is not None
        assert restored.deleted_at is None
        assert restored.deleted_by is None
        assert restored.delete_reason is None
