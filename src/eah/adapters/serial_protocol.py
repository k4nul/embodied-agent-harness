"""Versioned newline-delimited JSON protocol shared with the reference firmware."""

from __future__ import annotations

import hmac
import json
import re
import zlib
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import cast

from eah.adapters.base import AdapterError, AdapterErrorCode, JSONMapping, JSONValue

PROTOCOL_VERSION = 1
DEFAULT_MAX_FRAME_BYTES = 16_384
_CRC_PATTERN = re.compile(r"^[0-9a-f]{8}$")
_FRAME_TYPES = frozenset({"command", "response", "telemetry", "heartbeat", "error"})


class SerialProtocolError(AdapterError):
    """Malformed, oversized, or unauthenticated serial frame."""

    def __init__(self, message: str) -> None:
        super().__init__(AdapterErrorCode.SERIAL_PROTOCOL_ERROR, message)


@dataclass(frozen=True, slots=True)
class FrameIssue:
    """Bounded diagnostic emitted when a frame is discarded."""

    reason: str
    preview: str = ""


def canonical_json(frame: Mapping[str, JSONValue]) -> bytes:
    """Encode a frame without ``crc32`` using the protocol canonical form."""

    payload = {key: value for key, value in frame.items() if key != "crc32"}
    try:
        text = json.dumps(
            payload,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        )
    except (TypeError, ValueError) as exc:
        raise SerialProtocolError("frame contains a non-JSON value") from exc
    return text.encode("utf-8")


def calculate_crc32(frame: Mapping[str, JSONValue]) -> str:
    """Return an eight-character lowercase CRC32 over canonical JSON."""

    return f"{zlib.crc32(canonical_json(frame)) & 0xFFFFFFFF:08x}"


def add_crc32(frame: Mapping[str, JSONValue]) -> dict[str, JSONValue]:
    """Copy a frame and attach its canonical CRC32."""

    result = dict(frame)
    result.pop("crc32", None)
    result["crc32"] = calculate_crc32(result)
    return result


def encode_frame(
    frame: Mapping[str, JSONValue], *, max_frame_bytes: int = DEFAULT_MAX_FRAME_BYTES
) -> bytes:
    """Validate, checksum, and encode one JSONL frame."""

    with_crc = add_crc32(frame)
    _validate_frame_shape(with_crc)
    encoded = (
        json.dumps(
            with_crc,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        ).encode("utf-8")
        + b"\n"
    )
    if len(encoded) > max_frame_bytes:
        raise SerialProtocolError("encoded frame exceeds maximum size")
    return encoded


def decode_frame(
    line: bytes, *, max_frame_bytes: int = DEFAULT_MAX_FRAME_BYTES
) -> dict[str, JSONValue]:
    """Decode and authenticate one complete JSONL frame."""

    if len(line) > max_frame_bytes:
        raise SerialProtocolError("frame exceeds maximum size")
    raw = line.rstrip(b"\r\n")
    if not raw:
        raise SerialProtocolError("empty frame")
    try:
        decoded = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise SerialProtocolError("frame is not valid UTF-8") from exc
    try:
        value = json.loads(decoded, parse_constant=_reject_json_constant)
    except (json.JSONDecodeError, ValueError) as exc:
        raise SerialProtocolError("frame is not valid strict JSON") from exc
    if not isinstance(value, dict) or not all(isinstance(key, str) for key in value):
        raise SerialProtocolError("frame must be a JSON object")
    frame = cast(dict[str, JSONValue], value)
    _validate_frame_shape(frame)
    supplied_crc = frame.get("crc32")
    if not isinstance(supplied_crc, str) or not _CRC_PATTERN.fullmatch(supplied_crc):
        raise SerialProtocolError("frame crc32 must be eight lowercase hexadecimal digits")
    expected_crc = calculate_crc32(frame)
    if not hmac.compare_digest(supplied_crc, expected_crc):
        raise SerialProtocolError("frame CRC32 mismatch")
    return frame


def _reject_json_constant(value: str) -> None:
    raise ValueError(f"non-finite JSON number: {value}")


def _validate_frame_shape(frame: JSONMapping) -> None:
    version = frame.get("v")
    if version != PROTOCOL_VERSION:
        raise SerialProtocolError("unsupported protocol version")
    frame_type = frame.get("type")
    if not isinstance(frame_type, str) or frame_type not in _FRAME_TYPES:
        raise SerialProtocolError("unknown frame type")
    if frame_type in {"command", "response"}:
        sequence = frame.get("seq")
        request_id = frame.get("request_id")
        if isinstance(sequence, bool) or not isinstance(sequence, int) or sequence < 0:
            raise SerialProtocolError("command/response sequence must be a non-negative integer")
        if not isinstance(request_id, str) or not request_id or len(request_id) > 128:
            raise SerialProtocolError("command/response request_id is invalid")
    if frame_type == "command":
        operation = frame.get("operation")
        arguments = frame.get("args")
        if not isinstance(operation, str) or not operation or len(operation) > 128:
            raise SerialProtocolError("command operation is invalid")
        if not isinstance(arguments, Mapping):
            raise SerialProtocolError("command args must be an object")
    if frame_type == "response" and not isinstance(frame.get("ok"), bool):
        raise SerialProtocolError("response ok must be a boolean")
    if frame_type == "telemetry":
        revision = frame.get("state_revision")
        if isinstance(revision, bool) or not isinstance(revision, int) or revision < 0:
            raise SerialProtocolError("telemetry state_revision must be non-negative")
        if not isinstance(frame.get("state"), Mapping):
            raise SerialProtocolError("telemetry state must be an object")


class JsonlFrameParser:
    """Incrementally parse partial reads while bounding memory and discarding bad lines."""

    def __init__(
        self,
        *,
        max_frame_bytes: int = DEFAULT_MAX_FRAME_BYTES,
        issue_callback: Callable[[FrameIssue], None] | None = None,
    ) -> None:
        if max_frame_bytes < 128:
            raise ValueError("max_frame_bytes is unreasonably small")
        self._maximum = max_frame_bytes
        self._buffer = bytearray()
        self._discard_until_newline = False
        self._issue_callback = issue_callback
        self.issues: list[FrameIssue] = []

    def feed(self, data: bytes) -> list[dict[str, JSONValue]]:
        """Consume arbitrary bytes and return every valid complete frame."""

        frames: list[dict[str, JSONValue]] = []
        offset = 0
        if self._discard_until_newline:
            newline = data.find(b"\n")
            if newline < 0:
                return frames
            self._discard_until_newline = False
            offset = newline + 1
        self._buffer.extend(data[offset:])
        while True:
            newline = self._buffer.find(b"\n")
            if newline < 0:
                if len(self._buffer) > self._maximum:
                    self._record_issue("unterminated frame exceeds maximum size", self._buffer)
                    self._buffer.clear()
                    self._discard_until_newline = True
                break
            line = bytes(self._buffer[: newline + 1])
            del self._buffer[: newline + 1]
            try:
                frames.append(decode_frame(line, max_frame_bytes=self._maximum))
            except SerialProtocolError as exc:
                self._record_issue(str(exc), line)
        return frames

    def _record_issue(self, reason: str, raw: bytes | bytearray) -> None:
        preview = bytes(raw[:80]).decode("utf-8", errors="replace")
        issue = FrameIssue(reason, preview)
        self.issues.append(issue)
        if self._issue_callback is not None:
            self._issue_callback(issue)
