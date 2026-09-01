from __future__ import annotations

import json

import pytest

from eah.adapters.serial_protocol import (
    JsonlFrameParser,
    SerialProtocolError,
    add_crc32,
    calculate_crc32,
    canonical_json,
    decode_frame,
    encode_frame,
)


def _command() -> dict[str, object]:
    return {
        "v": 1,
        "type": "command",
        "seq": 42,
        "request_id": "request-42",
        "operation": "set_servo_angle",
        "args": {"angle_deg": 45},
    }


def test_canonical_json_and_crc_are_stable() -> None:
    left = _command()
    right = dict(reversed(list(left.items())))
    assert canonical_json(left) == canonical_json(right)
    assert calculate_crc32(left) == calculate_crc32(right)
    assert len(calculate_crc32(left)) == 8
    assert calculate_crc32(add_crc32(left)) == calculate_crc32(left)


def test_encode_decode_valid_frame() -> None:
    decoded = decode_frame(encode_frame(_command()))
    assert decoded["operation"] == "set_servo_angle"
    assert decoded["crc32"] == calculate_crc32(decoded)


def test_invalid_crc_and_nonfinite_number_are_rejected() -> None:
    frame = add_crc32(_command())
    frame["crc32"] = "00000000"
    with pytest.raises(SerialProtocolError, match="mismatch"):
        decode_frame(json.dumps(frame).encode())
    with pytest.raises(SerialProtocolError, match="strict JSON"):
        decode_frame(
            b'{"v":1,"type":"telemetry","state_revision":1,"state":{"x":NaN},"crc32":"00000000"}'
        )


def test_partial_duplicate_and_invalid_frames() -> None:
    parser = JsonlFrameParser(max_frame_bytes=512)
    encoded = encode_frame(_command())
    assert parser.feed(encoded[:10]) == []
    assert len(parser.feed(encoded[10:])) == 1
    assert len(parser.feed(encoded + encoded)) == 2
    assert parser.feed(b"not json\n") == []
    assert parser.issues[-1].reason == "frame is not valid strict JSON"


def test_oversize_frame_is_discarded_and_parser_recovers() -> None:
    parser = JsonlFrameParser(max_frame_bytes=256)
    assert parser.feed(b"x" * 300) == []
    assert parser.issues
    assert parser.feed(b"remainder\n" + encode_frame(_command()))


def test_frame_shape_validation() -> None:
    with pytest.raises(SerialProtocolError, match="version"):
        encode_frame({**_command(), "v": 2})
    with pytest.raises(SerialProtocolError, match="args"):
        encode_frame({**_command(), "args": "unsafe"})
    with pytest.raises(SerialProtocolError, match="maximum"):
        encode_frame(_command(), max_frame_bytes=16)
