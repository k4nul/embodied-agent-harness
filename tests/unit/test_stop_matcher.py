from __future__ import annotations

import pytest

from eah.voice import FastPathIntent, match_fast_path, match_stop_phrase, normalize_utterance


@pytest.mark.parametrize(
    "text",
    [
        "멈춰",
        "멈춰줘!",
        "정지",
        "지금 정지해.",
        "중지해 주세요",
        "스톱",
        "stop",
        "Please stop now!",
        "halt",
        "cancel motion",
    ],
)
def test_stop_commands_match_complete_utterances(text: str) -> None:
    assert match_stop_phrase(text) is FastPathIntent.STOP


@pytest.mark.parametrize(
    "text",
    [
        "비상 정지",
        "비상 정지해!",
        "긴급정지 해줘",
        "emergency stop",
        "E-STOP",
        "estop now",
    ],
)
def test_emergency_stop_commands_take_priority(text: str) -> None:
    assert match_stop_phrase(text) is FastPathIntent.EMERGENCY_STOP


@pytest.mark.parametrize(
    "text",
    [
        "정지 기능이 뭐야?",
        "멈추지 말고 계속해",
        "정지 버튼 상태를 알려줘",
        "비상 정지 버튼은 어디 있어?",
        "please do not stop",
        "unstoppable",
        "stop 기능 설명해줘",
        "",
    ],
)
def test_questions_negations_and_substrings_do_not_trigger(text: str) -> None:
    match = match_fast_path(text)
    assert match.intent is FastPathIntent.NONE


def test_normalization_handles_spacing_case_and_punctuation() -> None:
    fullwidth_estop = "  \uff25\uff0d\uff33\uff34\uff2f\uff30!!!  "
    assert normalize_utterance(fullwidth_estop) == "e-stop!!!"
    match = match_fast_path(fullwidth_estop)
    assert match.intent is FastPathIntent.EMERGENCY_STOP
    assert match.normalized_text == "e stop"


def test_command_normalization_preserves_signed_decimal_arguments() -> None:
    assert normalize_utterance("  서보를 -45.5도로 움직여  ") == "서보를 -45.5도로 움직여"
