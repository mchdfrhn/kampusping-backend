from datetime import date
from typing import Annotated

from fastapi import APIRouter, Depends, Query, status

from app.api.deps import ClockDep, DbSession, require_permissions
from app.core.permissions import INVOICES_READ, INVOICES_UPDATE
from app.modules.users.model import User
from app.shared.pagination import ListQuery, Page

from .constants import INVOICE_DELETE_REASON_MAX, InvoiceStatus
from .schema import (
    InvoiceFilterOptions,
    InvoiceRead,
    InvoiceStatusUpdate,
)
from .service import InvoiceService

router = APIRouter(prefix="/invoices", tags=["Invoices"])

CanRead = Annotated[User, Depends(require_permissions(INVOICES_READ))]
CanUpdate = Annotated[User, Depends(require_permissions(INVOICES_UPDATE))]


@router.get("", response_model=Page[InvoiceRead], summary="List invoices")
async def list_invoices(
    db: DbSession,
    _: CanRead,
    params: ListQuery,
    status: InvoiceStatus | None = None,
    semester: Annotated[str | None, Query(max_length=50)] = None,
    due_from: date | None = None,
    due_to: date | None = None,
    student_id: Annotated[int | None, Query(ge=1)] = None,
    deleted: bool = False,
) -> Page[InvoiceRead]:
    rows, total = await InvoiceService(db).list(
        params,
        status=status,
        semester=semester,
        due_from=due_from,
        due_to=due_to,
        student_id=student_id,
        deleted=deleted,
    )
    return Page(
        items=[InvoiceRead.model_validate(row) for row in rows],
        total=total,
        page=params.page,
        page_size=params.page_size,
    )


@router.get(
    "/filter-options",
    response_model=InvoiceFilterOptions,
    summary="Semesters available as list filters",
)
async def get_invoice_filter_options(
    db: DbSession, _: CanRead, deleted: bool = False
) -> InvoiceFilterOptions:
    return await InvoiceService(db).filter_options(deleted=deleted)


@router.patch(
    "/{invoice_id}/status", response_model=InvoiceRead, summary="Mark an invoice paid or unpaid"
)
async def update_invoice_status(
    invoice_id: int, payload: InvoiceStatusUpdate, db: DbSession, actor: CanUpdate, clock: ClockDep
) -> InvoiceRead:
    invoice = await InvoiceService(db, clock).set_status(invoice_id, payload.status, actor)
    return InvoiceRead.model_validate(invoice)


@router.delete(
    "/{invoice_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Soft-delete an invoice",
)
async def delete_invoice(
    invoice_id: int,
    db: DbSession,
    actor: CanUpdate,
    clock: ClockDep,
    reason: Annotated[str | None, Query(max_length=INVOICE_DELETE_REASON_MAX)] = None,
) -> None:
    await InvoiceService(db, clock).delete(invoice_id, actor, reason=reason)


@router.post(
    "/{invoice_id}/restore",
    response_model=InvoiceRead,
    summary="Restore a soft-deleted invoice",
)
async def restore_invoice(
    invoice_id: int, db: DbSession, actor: CanUpdate, clock: ClockDep
) -> InvoiceRead:
    invoice = await InvoiceService(db, clock).restore(invoice_id, actor)
    return InvoiceRead.model_validate(invoice)
