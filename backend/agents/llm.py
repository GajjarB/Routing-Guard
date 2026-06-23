"""OpenRouter LLM client (shared).

Replaces the previous local Ollama integration. Talks to OpenRouter's
OpenAI-compatible Chat Completions API using a free model by default
(``nvidia/nemotron-3-ultra-550b-a55b:free``).

The API key is read from the environment (``OPENROUTER_API_KEY``) so it never
lives in the repo. When no key is configured — or ``OPENROUTER_DISABLED`` is
set — the LLM is considered disabled and callers fall back to deterministic
behaviour (Create Rule) or raise a clear, actionable error (Ask Anything).

Note: OpenRouter is a cloud service. Questions and the data schema/sample rows
sent for summarisation leave the machine. This is a deliberate change from the
earlier offline Ollama setup.
"""

from __future__ import annotations

import os
import time
from typing import Any

_DEFAULT_MODEL = "openai/gpt-oss-120b:free"

OPENROUTER_BASE = os.environ.get("OPENROUTER_BASE_URL", "https://openrouter.ai/api/v1").rstrip("/")
OPENROUTER_TIMEOUT = float(os.environ.get("OPENROUTER_TIMEOUT", "60"))
# Free models can hiccup (429 / 5xx / empty completion). Retry a couple of times
# with a short backoff before surfacing an error to the user.
OPENROUTER_RETRIES = int(os.environ.get("OPENROUTER_RETRIES", "2"))

# Optional ranking headers OpenRouter uses to attribute traffic. Harmless if unset.
OPENROUTER_REFERER = os.environ.get("OPENROUTER_REFERER", "http://localhost:5173")
OPENROUTER_TITLE = os.environ.get("OPENROUTER_TITLE", "Routing Guard")

# Active model is mutable at runtime. Initialised to None so that the first
# get_model() call reads the current env (after load_dotenv has run), not a
# stale module-import-time snapshot.
_RUNTIME: dict[str, str | None] = {"model": None}


class LLMError(RuntimeError):
    """Raised when the OpenRouter model cannot serve a request."""


def get_model() -> str:
    if _RUNTIME["model"] is None:
        # First call after startup: read env (load_dotenv has already run in main.py).
        _RUNTIME["model"] = os.environ.get("OPENROUTER_MODEL", _DEFAULT_MODEL)
    return _RUNTIME["model"]


def set_model(name: str) -> str:
    cleaned = (name or "").strip()
    if not cleaned:
        raise ValueError("Model name is empty.")
    _RUNTIME["model"] = cleaned
    return cleaned


def api_key() -> str | None:
    """Read the OpenRouter key at call time (so .env / tests can toggle it)."""
    key = os.environ.get("OPENROUTER_API_KEY", "").strip()
    return key or None


def llm_disabled() -> bool:
    if os.environ.get("OPENROUTER_DISABLED", "").strip().lower() in {"1", "true", "yes"}:
        return True
    return api_key() is None


def chat(system: str, user: str, *, as_json: bool = False) -> str:
    """Single-turn chat completion. Returns the assistant text content."""
    if llm_disabled():
        raise LLMError(
            "OpenRouter is not configured. Set OPENROUTER_API_KEY in your .env "
            "(get a free key at https://openrouter.ai/keys), then try again."
        )
    import httpx

    headers = {
        "Authorization": f"Bearer {api_key()}",
        "Content-Type": "application/json",
        "HTTP-Referer": OPENROUTER_REFERER,
        "X-Title": OPENROUTER_TITLE,
    }
    payload: dict[str, Any] = {
        "model": get_model(),
        "temperature": 0,
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ],
    }
    if as_json:
        payload["response_format"] = {"type": "json_object"}

    last_error: str = "unknown error"
    for attempt in range(OPENROUTER_RETRIES + 1):
        try:
            response = httpx.post(
                f"{OPENROUTER_BASE}/chat/completions",
                headers=headers,
                json=payload,
                timeout=OPENROUTER_TIMEOUT,
            )
            # 401/403 are not transient — fail fast with a clear message.
            if response.status_code in (401, 403):
                raise LLMError(
                    "OpenRouter rejected the API key (HTTP "
                    f"{response.status_code}). Check OPENROUTER_API_KEY in your .env."
                )
            # 429 = rate limited. Honour Retry-After when present, else back off.
            if response.status_code == 429:
                retry_after = response.headers.get("Retry-After")
                wait = float(retry_after) if (retry_after or "").strip().isdigit() else 2.0 * (attempt + 1)
                last_error = "rate limited (HTTP 429)"
                if attempt < OPENROUTER_RETRIES:
                    time.sleep(min(wait, 10.0))
                    continue
                raise LLMError(
                    f"OpenRouter rate-limited model '{get_model()}' (HTTP 429). Free models "
                    "share a small quota (~20 req/min, ~50 req/day). Wait a minute, or switch "
                    "to a less-busy free model in the Model field (Browse free models)."
                )
            response.raise_for_status()
            data = response.json()
            choices = data.get("choices") or []
            message = choices[0].get("message", {}) if choices else {}
            content = (message.get("content") or "").strip()
            if content:
                return content
            # Reasoning models occasionally stream the whole answer into
            # `reasoning` and leave `content` empty. Use it rather than failing.
            reasoning = (message.get("reasoning") or "").strip()
            if reasoning:
                return reasoning
            last_error = f"empty completion ({data.get('error') or 'no choices'})"
        except LLMError:
            raise
        except Exception as exc:  # noqa: BLE001 - network/HTTP/parse errors are retryable
            last_error = str(exc)
        if attempt < OPENROUTER_RETRIES:
            time.sleep(0.8 * (attempt + 1))

    raise LLMError(
        f"OpenRouter request failed after {OPENROUTER_RETRIES + 1} attempts "
        f"({last_error}). Check OPENROUTER_API_KEY, the model id '{get_model()}', "
        "and your network connection."
    )


def chat_stream(system: str, user: str):
    """Yield assistant text deltas as they arrive (Server-Sent token streaming).

    Used for the answer phase so the user sees text appear immediately instead of
    waiting for the whole completion. Single attempt (streaming is not safely
    retryable); callers fall back to a deterministic summary if nothing streams.
    """
    if llm_disabled():
        raise LLMError(
            "OpenRouter is not configured. Set OPENROUTER_API_KEY in your .env "
            "(get a free key at https://openrouter.ai/keys), then try again."
        )
    import json as _json

    import httpx

    headers = {
        "Authorization": f"Bearer {api_key()}",
        "Content-Type": "application/json",
        "HTTP-Referer": OPENROUTER_REFERER,
        "X-Title": OPENROUTER_TITLE,
    }
    payload: dict[str, Any] = {
        "model": get_model(),
        "temperature": 0,
        "stream": True,
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ],
    }
    try:
        with httpx.stream(
            "POST",
            f"{OPENROUTER_BASE}/chat/completions",
            headers=headers,
            json=payload,
            timeout=OPENROUTER_TIMEOUT,
        ) as response:
            if response.status_code in (401, 403):
                raise LLMError(
                    f"OpenRouter rejected the API key (HTTP {response.status_code})."
                )
            if response.status_code == 429:
                raise LLMError(
                    f"OpenRouter rate-limited model '{get_model()}' (HTTP 429). "
                    "Wait a minute or switch to a less-busy free model."
                )
            response.raise_for_status()
            for line in response.iter_lines():
                if not line:
                    continue
                if line.startswith("data:"):
                    line = line[5:].strip()
                if not line or line == "[DONE]":
                    if line == "[DONE]":
                        break
                    continue
                try:
                    chunk = _json.loads(line)
                except ValueError:
                    continue
                choices = chunk.get("choices") or []
                if not choices:
                    continue
                delta = choices[0].get("delta") or {}
                piece = delta.get("content") or ""
                if piece:
                    yield piece
    except LLMError:
        raise
    except Exception as exc:  # noqa: BLE001 - surface as a clean LLM error
        raise LLMError(f"OpenRouter streaming failed: {exc}") from exc


def status() -> dict[str, Any]:
    """Report whether OpenRouter is configured (for the UI badge)."""
    if llm_disabled():
        reason = (
            "OPENROUTER_DISABLED is set"
            if os.environ.get("OPENROUTER_DISABLED", "").strip()
            else "OPENROUTER_API_KEY is not set"
        )
        return {"available": False, "reason": reason, "model": get_model(), "provider": "openrouter"}
    return {
        "available": True,
        "model": get_model(),
        "provider": "openrouter",
        "base_url": OPENROUTER_BASE,
    }
