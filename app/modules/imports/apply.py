"""Apply: upsert students and invoices from validated rows. The caller owns the transaction."""

from collections.abc import Collection
from datetime import date, datetime

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.constants import VALIDATION_ERROR
from app.core.exceptions import AppException
from app.modules.invoices.constants import InvoiceStatus
from app.modules.invoices.model import Invoice
from app.modules.messages.constants import CancelReason
from app.modules.messages.log_repository import cancel_pending_messages_for_invoices
from app.modules.students.constants import PhoneStatus
from app.modules.students.model import Student

from .changes import ChangeRecorder
from .constants import ImportKind
from .existing import (
    belongs_to_other_student,
    invoice_owner_nims,
    invoices_by_code,
    is_sticky_skip,
    open_invoices_by_id,
    students_by_nim,
    unpaid_invoices_for_students,
)
from .validation import ValidRow


def _set(target: object, field: str, value: object) -> bool:
    """Assign when different; report whether anything changed."""
    if getattr(target, field) == value:
        return False
    setattr(target, field, value)
    return True


def _touch(target: Student | Invoice, actor: str, now: datetime) -> None:
    target.updated_by = actor
    target.updated_at = now


def _restore(target: Student | Invoice) -> bool:
    if target.deleted_at is None:
        return False
    target.deleted_at = None
    target.deleted_by = None
    if isinstance(target, Invoice):
        target.delete_reason = None
    return True


def _apply_phone(student: Student, row: ValidRow) -> bool:
    """Phone rules: a usable number wins; an unusable one never replaces a valid number."""
    if row.phone:
        changed = _set(student, "phone", row.phone)
        return _set(student, "phone_status", PhoneStatus.VALID.value) or changed
    if row.phone_raw:  # something was typed but it is not a usable number
        has_valid = bool(student.phone) and student.phone_status == PhoneStatus.VALID.value
        return False if has_valid else _set(student, "phone_status", PhoneStatus.INVALID.value)
    # No number in the file: a student already flagged invalid stays flagged (the bad number is
    # still the last thing we know); everyone else without a number is simply missing.
    if student.phone is None and student.phone_status != PhoneStatus.INVALID.value:
        return _set(student, "phone_status", PhoneStatus.MISSING.value)
    return False


def _upsert_student(
    student: Student | None, row: ValidRow, actor: str, now: datetime
) -> tuple[Student, bool]:
    """Create or update from one row; returns the student and whether it is new.

    ``opted_out_at`` / ``opted_out_reason`` are never touched: only staff change consent.
    """
    if student is None:
        if not row.name:  # preview rejects this; only a changed database can get here
            raise AppException(
                f"Nama wajib diisi untuk mahasiswa baru (NIM {row.nim}).",
                status_code=422,
                code=VALIDATION_ERROR,
            )
        student = Student(
            nim=row.nim,
            name=row.name,
            study_program=row.study_program,
            cohort=row.cohort,
            phone=None,
            phone_status=PhoneStatus.MISSING.value,
            created_by=actor,
            created_at=now,
            updated_by=actor,
            updated_at=now,
        )
        _apply_phone(student, row)
        return student, True

    changed = _restore(student)
    for field in ("name", "study_program", "cohort"):
        if value := getattr(row, field):  # an empty cell never blanks a stored value
            changed = _set(student, field, value) or changed
    changed = _apply_phone(student, row) or changed
    if changed:
        _touch(student, actor, now)
    return student, False


def _mark_paid(invoice: Invoice, row: ValidRow, source: str, today: date) -> None:
    invoice.status = InvoiceStatus.PAID.value
    invoice.paid_at = row.paid_at or today
    invoice.paid_via = row.paid_via or source


def _mark_paid_by_absence(
    invoice: Invoice, source: str, today: date, actor: str, now: datetime
) -> None:
    invoice.status = InvoiceStatus.PAID.value
    invoice.paid_at = today
    invoice.paid_via = source
    _touch(invoice, actor, now)


async def apply_rows(
    db: AsyncSession,
    rows: list[ValidRow],
    *,
    source: str,
    actor: str,
    now: datetime,
    today: date,
    recorder: ChangeRecorder | None = None,
    kind: ImportKind = ImportKind.STANDARD,
    paid_by_absence_ids: Collection[int] = (),
) -> dict[str, int]:
    """Upsert students by NIM, then invoices by code; returns the actual counts.

    ``kind`` is the batch kind: for a rekap there is no supersede rule and an existing invoice keeps
    its due date. ``paid_by_absence_ids`` are invoices staff approved as paid because they vanished
    from the file; only those still active and unpaid are marked, and each is logged for rollback.

    An invoice that is already paid keeps its status, ``paid_at`` and ``paid_via``; an unpaid row
    against it only updates the other fields and counts as skipped. When an existing student
    receives a new invoice code in the file, any previous unpaid invoices of that student that are
    absent from the file are automatically marked paid (and their queued messages cancelled).
    Invoices of students not receiving a new invoice are untouched. A ``recorder`` logs what was
    created or changed so the import can be rolled back.
    """
    invoices = await invoices_by_code(db, [row.invoice_code for row in rows])
    # Preview already rejects these rows; check again because the database may have changed since.
    # A skipped row is counted nowhere and touches neither its student nor the invoice.
    owners = await invoice_owner_nims(db, invoices)
    rows = [row for row in rows if not belongs_to_other_student(row, owners)]
    students = await students_by_nim(db, [row.nim for row in rows])

    imported_codes = {row.invoice_code for row in rows}
    # An invoice restored from the soft-deleted state (e.g. after a rollback) starts over like a
    # new one, so it supersedes the student's older unpaid invoices exactly as the first import did.
    # A rekap lists arrears only, so a new invoice never settles the student's older ones.
    students_with_new_invoice = [
        students[row.nim].id
        for row in rows
        if kind != ImportKind.REKAP
        and row.nim in students
        and (row.invoice_code not in invoices or invoices[row.invoice_code].deleted_at is not None)
    ]
    superseded_invoices = await unpaid_invoices_for_students(
        db,
        students_with_new_invoice,
        exclude_codes=imported_codes,
    )

    in_file_ids = {invoice.id for invoice in invoices.values()}
    absent_invoices = [
        invoice
        for invoice in await open_invoices_by_id(db, list(paid_by_absence_ids))
        if invoice.id not in in_file_ids
    ]

    if recorder is not None:  # existing rows are snapshotted before anything mutates them
        for existing in (
            *students.values(),
            *invoices.values(),
            *superseded_invoices,
            *absent_invoices,
        ):
            recorder.snapshot(existing)

    new_nims: set[str] = set()
    updated_nims: set[str] = set()
    for row in rows:
        student, is_new = _upsert_student(students.get(row.nim), row, actor, now)
        if row.nim not in students:
            db.add(student)
            students[row.nim] = student
            if recorder is not None:
                recorder.created(student)
        if is_new:
            new_nims.add(row.nim)
        elif row.nim not in new_nims:
            updated_nims.add(row.nim)
    await db.flush()  # new students need their ids for the invoices

    counts = {
        "invoices_new": 0,
        "invoices_updated": 0,
        "invoices_unchanged": 0,
        "invoices_skipped": 0,
        "invoices_paid_by_absence": 0,
    }
    paid_invoice_ids: list[int] = []
    restored_invoice_ids: list[int] = []
    for row in rows:
        invoice = invoices.get(row.invoice_code)
        if invoice is None:
            invoice = Invoice(
                invoice_code=row.invoice_code,
                student_id=students[row.nim].id,
                semester=row.semester,
                amount=row.amount,
                breakdown=row.breakdown,
                due_date=row.due_date,
                status=InvoiceStatus.UNPAID.value,
                source=source,
                created_by=actor,
                created_at=now,
                updated_by=actor,
                updated_at=now,
            )
            if row.status == InvoiceStatus.PAID.value:
                _mark_paid(invoice, row, source, today)
            db.add(invoice)
            invoices[row.invoice_code] = invoice
            if recorder is not None:
                recorder.created(invoice)
            counts["invoices_new"] += 1
            continue

        # A restored invoice is treated as new: the file decides paid or unpaid again (paid is
        # sticky only for an invoice that stayed active).
        restoring = invoice.deleted_at is not None
        skipped = not restoring and is_sticky_skip(invoice, row)
        changed = _restore(invoice)
        if restoring:
            restored_invoice_ids.append(invoice.id)
            changed = _set(invoice, "status", InvoiceStatus.UNPAID.value) or changed
            changed = _set(invoice, "paid_at", None) or changed
            changed = _set(invoice, "paid_via", None) or changed
        changed = _set(invoice, "amount", row.amount) or changed
        changed = _set(invoice, "breakdown", row.breakdown) or changed
        if kind != ImportKind.REKAP or restoring:  # a rekap has no real due date: keep the first
            changed = _set(invoice, "due_date", row.due_date) or changed
        changed = _set(invoice, "semester", row.semester) or changed
        changed = _set(invoice, "source", source) or changed
        if row.status == InvoiceStatus.PAID.value and invoice.status != InvoiceStatus.PAID.value:
            _mark_paid(invoice, row, source, today)
            changed = True
            paid_invoice_ids.append(invoice.id)
        if changed:
            _touch(invoice, actor, now)
        if skipped:
            counts["invoices_skipped"] += 1
        elif changed:
            counts["invoices_updated"] += 1
        else:
            counts["invoices_unchanged"] += 1

    for old_invoice in superseded_invoices:
        old_invoice.status = InvoiceStatus.PAID.value
        old_invoice.paid_at = today
        old_invoice.paid_via = source
        _touch(old_invoice, actor, now)
        counts["invoices_updated"] += 1
        paid_invoice_ids.append(old_invoice.id)

    for absent_invoice in absent_invoices:
        _mark_paid_by_absence(absent_invoice, source, today, actor, now)
        counts["invoices_paid_by_absence"] += 1
        paid_invoice_ids.append(absent_invoice.id)

    await db.flush()
    if paid_invoice_ids:
        await cancel_pending_messages_for_invoices(
            db, paid_invoice_ids, reason=CancelReason.PAID, actor=actor, now=now
        )
    restored_unpaid_ids = [
        inv_id for inv_id in restored_invoice_ids if inv_id not in paid_invoice_ids
    ]
    if restored_unpaid_ids:
        await cancel_pending_messages_for_invoices(
            db,
            restored_unpaid_ids,
            reason=CancelReason.MANUAL,
            error="Tagihan diimpor ulang",
            actor=actor,
            now=now,
        )

    return {
        "students_new": len(new_nims),
        "students_updated": len(updated_nims),
        **counts,
    }
