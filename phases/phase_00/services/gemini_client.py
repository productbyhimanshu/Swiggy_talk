"""LLM client adapter — Emergent universal key (OpenAI-compatible proxy).

Routes Gemini calls through https://integrations.emergentagent.com/llm when
EMERGENT_LLM_KEY is set (no 20 req/day free-tier cap). Uses the direct
google-genai SDK with GEMINI_API_KEY when there is no Emergent key, or when
Emergent refuses or fails a call.

Exposes the same minimal surface the agents already use
(`generate_content` / `generate_content_async` with a generation_config dict
and a `.text` response attribute), so call sites and test mocks stay unchanged.
"""

from __future__ import annotations

import json
import time
from typing import Any

import httpx

from phases.phase_00.config import get_settings
from phases.phase_00.logging_setup import get_logger

log = get_logger(__name__)

EMERGENT_BASE_URL = "https://integrations.emergentagent.com/llm/v1/chat/completions"
# gemini-2.0-flash was retired upstream; 2.5-flash is the current equivalent.
# LiteLLM-prefixed name as listed by the proxy's /v1/models.
DEFAULT_MODEL = "gemini/gemini-2.5-flash"
DIRECT_MODEL = "gemini-2.5-flash-lite"
_TIMEOUT = 30.0

# After Emergent refuses the key (inactive, out of credit), go straight to
# Gemini for a while instead of paying for a failed call every time.
_REFUSED = {401, 402, 403}
_REFUSED_COOLDOWN = 600.0
_emergent_off_until = 0.0


class _Response:
    """Minimal response wrapper — callers only use `.text`."""

    __slots__ = ("text",)

    def __init__(self, text: str) -> None:
        self.text = text


def _build_payload(model: str, contents: Any, generation_config: dict | None) -> dict:
    """Map google-genai style (contents, generation_config) → OpenAI chat payload."""
    cfg = generation_config or {}

    # contents: str → one user message; list → [system, user, ...] (persona style)
    if isinstance(contents, str):
        messages = [{"role": "user", "content": contents}]
    else:
        parts = [str(c) for c in contents]
        messages = []
        if len(parts) > 1:
            messages.append({"role": "system", "content": parts[0]})
            parts = parts[1:]
        for p in parts:
            messages.append({"role": "user", "content": p})

    payload: dict = {"model": model, "messages": messages}

    if "temperature" in cfg:
        payload["temperature"] = cfg["temperature"]

    # JSON mode; response_schema can't be passed natively through the proxy,
    # so append it to the prompt — Pydantic still validates downstream.
    if cfg.get("response_mime_type") == "application/json":
        payload["response_format"] = {"type": "json_object"}
        schema = cfg.get("response_schema")
        if schema:
            messages[-1]["content"] += (
                "\nReturn ONLY valid JSON matching this schema:\n"
                + json.dumps(schema)
            )

    # Give JSON responses headroom — thinking models (gemini-2.5-*) burn
    # reasoning tokens inside max_tokens, so a small cap truncates the JSON.
    max_tokens = cfg.get("max_output_tokens")
    if max_tokens:
        payload["max_tokens"] = max(int(max_tokens), 4096)

    return payload


def _extract_text(data: dict) -> str:
    try:
        return data["choices"][0]["message"]["content"] or ""
    except (KeyError, IndexError, TypeError):
        raise RuntimeError(f"Unexpected proxy response: {str(data)[:200]}")


class GeminiModel:
    """Drop-in replacement for the old genai.GenerativeModel."""

    def __init__(self, api_key: str | None = None, model: str = DEFAULT_MODEL) -> None:
        settings = get_settings()
        self._emergent_key = settings.emergent_llm_key
        self._gemini_key = api_key or settings.gemini_api_key
        self._model = model
        self._client = None

    def _use_emergent(self) -> bool:
        return bool(self._emergent_key) and not (self._gemini_key and time.monotonic() < _emergent_off_until)

    def _switch_to_gemini(self, exc: Exception) -> None:
        """Note the failure, or re-raise it when there is no Gemini key to use."""
        global _emergent_off_until
        status = exc.response.status_code if isinstance(exc, httpx.HTTPStatusError) else None
        log.warning("emergent_llm_failed", status=status, error_type=type(exc).__name__,
                    using_gemini=bool(self._gemini_key))
        if not self._gemini_key:
            raise exc
        if status in _REFUSED:
            _emergent_off_until = time.monotonic() + _REFUSED_COOLDOWN

    def _request(self, contents: Any, generation_config: dict | None) -> dict:
        return {
            "headers": {"Authorization": f"Bearer {self._emergent_key}", "Content-Type": "application/json"},
            "json": _build_payload(self._model, contents, generation_config),
        }

    def _direct(self):
        # Keep a reference: a genai.Client closes its connection as soon as
        # it is garbage-collected, even in the middle of a call.
        if self._client is None:
            from google import genai
            self._client = genai.Client(api_key=self._gemini_key)
        return self._client

    def generate_content(self, contents: Any, generation_config: dict | None = None):
        if self._use_emergent():
            try:
                resp = httpx.post(EMERGENT_BASE_URL, timeout=_TIMEOUT, **self._request(contents, generation_config))
                resp.raise_for_status()
                return _Response(_extract_text(resp.json()))
            except httpx.HTTPError as exc:
                self._switch_to_gemini(exc)
        return self._direct().models.generate_content(
            model=DIRECT_MODEL, contents=contents, config=generation_config or None,
        )

    async def generate_content_async(self, contents: Any, generation_config: dict | None = None):
        if self._use_emergent():
            try:
                async with httpx.AsyncClient(timeout=_TIMEOUT) as client:
                    resp = await client.post(EMERGENT_BASE_URL, **self._request(contents, generation_config))
                resp.raise_for_status()
                return _Response(_extract_text(resp.json()))
            except httpx.HTTPError as exc:
                self._switch_to_gemini(exc)
        return await self._direct().aio.models.generate_content(
            model=DIRECT_MODEL, contents=contents, config=generation_config or None,
        )
