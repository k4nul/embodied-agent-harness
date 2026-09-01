"""Security regression helpers for audit hash-chain tests.

The executable tests live under tests/unit/test_audit.py so the default pytest
discovery pattern runs them; this module documents the dedicated security area.
"""

from eah.audit import AuditLog, AuditVerificationResult

__all__ = ["AuditLog", "AuditVerificationResult"]
