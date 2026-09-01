from __future__ import annotations

from uuid import uuid4

import pytest

from eah.adapters.base import AdapterErrorCode, ExecutionContext, ExecutionResult


def test_execution_context_requires_positive_timeout() -> None:
    with pytest.raises(ValueError, match="positive"):
        ExecutionContext(uuid4(), timeout_ms=0)


def test_execution_result_enforces_error_invariant() -> None:
    with pytest.raises(ValueError, match="cannot contain"):
        ExecutionResult(True, error_code=AdapterErrorCode.EXECUTION_FAILED)
    with pytest.raises(ValueError, match="require"):
        ExecutionResult(False)
