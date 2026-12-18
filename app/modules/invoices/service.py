from collections.abc import Sequence
from datetime import date

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.constants import CONFLICT, NOT_FOUND
from app.core.exceptions import AppException
from app.modules.audit.service import record_audit
from app.modules.messages.constants import CancelReason
from app.modules.messages.log_repository import cancel_pending_messages_for_invoices
from app.modules.users.model import User
from app.shared.clock import Clock, local_today
from app.shared.pagination import ListParams
from app.shared.utils import utc_now

from .constants import (
    AUDIT_ENTITY_INVOICE,
    AUDIT_INVOICE_DELETED,
    AUDIT_INVOICE_RESTORED,
    AUDIT_INVOICE_STATUS_CHANGED,
    MSG_INVOICE_DELETED_CANCEL_ERROR,
    InvoiceStatus,
)
from .model import Invoice
from .repository import InvoiceRepository
from .schema import InvoiceFilterOptions


class InvoiceService:
    def __init__(self, db: AsyncSession, clock: Clock = utc_now) -> None:
        self.db = db
        self.clock = clock
        self.invoices = InvoiceRepository(db)

    async def list(
        self,
        params: ListParams,
        *,
        status: InvoiceStatus | None = None,
        semester: str | None = None,
        due_from: date | None = None,
        due_to: date | None = None,
        student_id: int | None = None,
        deleted: bool = False,
    ) -> tuple[Sequence[Invoice], int]:
        return await self.invoices.search(
            params,
            status=status,
            semester=semester,
            due_from=due_from,
            due_to=due_to,
            student_id=student_id,
            deleted=deleted,
        )

    async def filter_options(self, *, deleted: bool = False) -> InvoiceFilterOptions:
        return InvoiceFilterOptions(
            semesters=await self.invoices.distinct_semesters(deleted=deleted)
        )

    async def get(self, invoice_id: int) -> Invoice:
        invoice = await self.invoices.get(invoice_id)
        if invoice is None:
            raise AppException("Tagihan tidak ditemukan.", status_code=404, code=NOT_FOUND)
        return invoice

    async def set_status(self, invoice_id: int, new_status: InvoiceStatus, actor: User) -> Invoice:
        """Manual paid/unpaid correction. Re-sending the current status changes nothing."""
        invoice = await self.get(invoice_id)
        old_status = invoice.status
        if old_status == new_status.value:
            return invoice

        now = self.clock()
        invoice.status = new_status.value
        if new_status is InvoiceStatus.PAID:
            invoice.paid_at = local_today(now, settings.app_timezone)  # paid_via stays as is
        else:
            invoice.paid_at = None
            invoice.paid_via = None
        invoice.updated_by = actor.email
        invoice.updated_at = now

        await record_audit(
            self.db,
            actor=actor.email,
            action=AUDIT_INVOICE_STATUS_CHANGED,
            entity=AUDIT_ENTITY_INVOICE,
            entity_id=invoice.id,
            detail={"from": old_status, "to": new_status.value},
        )
        await self.db.commit()
        return invoice

    async def delete(self, invoice_id: int, actor: User, *, reason: str | None = None) -> None:
        """Soft-delete an active invoice and cancel any pending reminders for it."""
        invoice = await self.get(invoice_id)
        now = self.clock()
        cleaned_reason = (reason or "").strip() or None

        invoice.deleted_at = now
        invoice.deleted_by = actor.email
        invoice.delete_reason = cleaned_reason
        invoice.updated_by = actor.email
        invoice.updated_at = now

        await cancel_pending_messages_for_invoices(
            self.db,
            [invoice.id],
            reason=CancelReason.MANUAL,
            error=MSG_INVOICE_DELETED_CANCEL_ERROR,
            actor=actor.email,
            now=now,
        )
        await record_audit(
            self.db,
            actor=actor.email,
            action=AUDIT_INVOICE_DELETED,
            entity=AUDIT_ENTITY_INVOICE,
            entity_id=invoice.id,
            detail={
                "invoice_code": invoice.invoice_code,
                "status": invoice.status,
                "amount": invoice.amount,
                "reason": cleaned_reason,
            },
        )
        await self.db.commit()

    async def restore(self, invoice_id: int, actor: User) -> Invoice:
        """Restore a soft-deleted invoice so it appears in lists and reports again."""
        invoice = await self.invoices.get_any(invoice_id)
        if invoice is None:
            raise AppException("Tagihan tidak ditemukan.", status_code=404, code=NOT_FOUND)
        if invoice.deleted_at is None:
            raise AppException(
                "Tagihan tidak dalam status terhapus.", status_code=409, code=CONFLICT
            )
        if invoice.student is None or invoice.student.deleted_at is not None:
            raise AppException(
                "Data mahasiswa pemilik tagihan sudah terhapus sehingga tagihan tidak dapat "
                "dipulihkan.",
                status_code=409,
                code=CONFLICT,
            )

        now = self.clock()
        previous_reason = invoice.delete_reason
        invoice.deleted_at = None
        invoice.deleted_by = None
        invoice.delete_reason = None
        invoice.updated_by = actor.email
        invoice.updated_at = now

        await record_audit(
            self.db,
            actor=actor.email,
            action=AUDIT_INVOICE_RESTORED,
            entity=AUDIT_ENTITY_INVOICE,
            entity_id=invoice.id,
            detail={
                "invoice_code": invoice.invoice_code,
                "status": invoice.status,
                "amount": invoice.amount,
                "previous_reason": previous_reason,
            },
        )
        await self.db.commit()
        return invoice
