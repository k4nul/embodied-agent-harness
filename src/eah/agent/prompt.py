"""Versioned agent prompt loading and digesting."""

from __future__ import annotations

import hashlib
from pathlib import Path

from pydantic import BaseModel, ConfigDict

DEFAULT_PROMPT_PATH = Path(__file__).resolve().parents[3] / "prompts" / "agent_v1.md"


class AgentPrompt(BaseModel):
    """Immutable prompt content and the identifier stored in audit records."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    version: str
    sha256: str
    content: str

    @property
    def audit_version(self) -> str:
        return f"{self.version}:sha256:{self.sha256}"


def load_agent_prompt(path: Path = DEFAULT_PROMPT_PATH) -> AgentPrompt:
    """Load a trusted local prompt file and calculate its SHA-256 digest."""

    raw_content = path.read_bytes()
    content = raw_content.decode("utf-8").strip()
    if not content:
        raise ValueError(f"agent prompt is empty: {path}")
    digest = hashlib.sha256(raw_content).hexdigest()
    return AgentPrompt(version=path.stem, sha256=digest, content=content)
