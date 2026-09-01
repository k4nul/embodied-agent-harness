"""Deterministic device and local-process adapters.

Only trusted local configuration may construct :class:`BoundOperation` instances.
Natural-language and model output must be validated by the registry and policy layers
before it reaches an adapter.
"""

from eah.adapters.base import (
    AdapterError,
    AdapterErrorCode,
    BoundOperation,
    CancellationResult,
    DeviceAdapter,
    DeviceSnapshot,
    ExecutionContext,
    ExecutionResult,
    ProgressCallback,
    ProgressEvent,
    StopResult,
    VerificationResult,
    VerificationSpec,
    VerificationType,
)

__all__ = [
    "AdapterError",
    "AdapterErrorCode",
    "BoundOperation",
    "CancellationResult",
    "DeviceAdapter",
    "DeviceSnapshot",
    "ExecutionContext",
    "ExecutionResult",
    "ProgressCallback",
    "ProgressEvent",
    "StopResult",
    "VerificationResult",
    "VerificationSpec",
    "VerificationType",
]
