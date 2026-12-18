from datetime import date, datetime

from pydantic import BaseModel, ConfigDict

from app.modules.students.schema import StudentSummary

from .constants import InvoiceStatus


class InvoiceBreakdownItem(BaseModel):
    label: str
    amount: int


class InvoiceRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    invoice_code: str
    student: StudentSummary
    semester: str
    amount: int
    breakdown: list[InvoiceBreakdownItem] | None = None
    due_date: date
    status: str
    paid_at: date | None
    paid_via: str | None
    source: str
    exempt_reason: str | None
    exempt_until: date | None
    escalated_at: datetime | None
    deleted_at: datetime | None = None
    deleted_by: str | None = None
    delete_reason: str | None = None
    created_at: datetime
    updated_at: datetime


class InvoiceStatusUpdate(BaseModel):
    status: InvoiceStatus


class InvoiceFilterOptions(BaseModel):
    semesters: list[str]
