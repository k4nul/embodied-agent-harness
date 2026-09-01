"""Tamper-evident audit chain API."""

from .chain import (
    GENESIS_HASH,
    AuditLog,
    audit_hash_payload,
    compute_event_hash,
)
from .models import AuditEvent, AuditVerificationResult

__all__ = [
    "GENESIS_HASH",
    "AuditEvent",
    "AuditLog",
    "AuditVerificationResult",
    "audit_hash_payload",
    "compute_event_hash",
]
