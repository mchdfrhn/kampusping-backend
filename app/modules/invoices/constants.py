from enum import StrEnum


class InvoiceStatus(StrEnum):
    UNPAID = "unpaid"
    PAID = "paid"


class InvoiceSource(StrEnum):
    """Where an invoice row came from; also the channel a payment was made through."""

    SIAKAD = "siakad"
    SIPEMA = "sipema"


AUDIT_INVOICE_STATUS_CHANGED = "invoice.status_changed"
AUDIT_INVOICE_DELETED = "invoice.deleted"
AUDIT_INVOICE_RESTORED = "invoice.restored"
AUDIT_ENTITY_INVOICE = "invoice"
MSG_INVOICE_DELETED_CANCEL_ERROR = "Tagihan dihapus oleh staf."
INVOICE_DELETE_REASON_MAX = 500
