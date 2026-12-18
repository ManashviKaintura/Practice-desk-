"""Optional LLM answer synthesis behind a small interface.

The LLM only ever sees retrieved passages. Its output is validated: it must cite passage numbers that were
actually supplied, and a quoted-evidence check rejects claims that are not grounded. On any failure the caller
falls back to the extractive answerer, so the system works with no API key.
"""
from __future__ import annotations

import json
from typing import Protocol

from .config import get_settings
from .logging_setup import get_logger

log = get_logger("pd.llm")

SYSTEM = """You answer questions for an accounting practice using ONLY the numbered passages provided.
Rules:
- If the passages do not establish the answer, set found=false. Never use outside knowledge.
- Never invent GSTINs, amounts, dates, deadlines, invoice numbers or company roles.
- Seller, buyer, manufacturer and GST registrant are different roles; use only what a passage states.
- If passages from different documents disagree, set conflict=true and report each document's value separately.
- Every claim must cite passage numbers. Keep the answer to 1-3 sentences."""

SCHEMA = {
    "type": "object",
    "properties": {
        "found": {"type": "boolean"},
        "conflict": {"type": "boolean"},
        "answer": {"type": "string"},
        "claims": {"type": "array", "items": {"type": "object", "properties": {
            "text": {"type": "string"}, "passages": {"type": "array", "items": {"type": "integer"}}},
            "required": ["text", "passages"], "additionalProperties": False}},
    },
    "required": ["found", "conflict", "answer", "claims"],
    "additionalProperties": False,
}


class LLMUnavailable(RuntimeError):
    pass


class LLMProvider(Protocol):
    name: str

    def synthesize(self, question: str, passages: list[str]) -> dict: ...


class AnthropicProvider:
    name = "anthropic"

    def __init__(self):
        s = get_settings()
        if not s.anthropic_api_key:
            raise LLMUnavailable("ANTHROPIC_API_KEY is not set")
        import anthropic
        self._anthropic = anthropic
        self.client = anthropic.Anthropic(api_key=s.anthropic_api_key, timeout=45.0, max_retries=1)
        self.model = s.llm_model

    def synthesize(self, question: str, passages: list[str]) -> dict:
        numbered = "\n\n".join(f"[{i + 1}] {p}" for i, p in enumerate(passages))
        try:
            resp = self.client.messages.create(
                model=self.model, max_tokens=2000, system=SYSTEM,
                output_config={"effort": "low", "format": {"type": "json_schema", "schema": SCHEMA}},
                messages=[{"role": "user", "content": f"Passages:\n{numbered}\n\nQuestion: {question}"}])
        except self._anthropic.APIError as e:
            raise LLMUnavailable(f"LLM request failed ({type(e).__name__})")
        if resp.stop_reason == "refusal":
            raise LLMUnavailable("LLM declined to answer")
        text = next((b.text for b in resp.content if b.type == "text"), "")
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            raise LLMUnavailable("LLM returned malformed JSON")


_provider: LLMProvider | None = None
_provider_loaded = False


def get_provider() -> LLMProvider | None:
    global _provider, _provider_loaded
    if not _provider_loaded:
        _provider_loaded = True
        if get_settings().llm_provider == "anthropic":
            try:
                _provider = AnthropicProvider()
            except Exception as e:
                log.warning(f"LLM disabled: {e}")
    return _provider


def set_provider(p: LLMProvider | None) -> None:
    global _provider, _provider_loaded
    _provider, _provider_loaded = p, True
