"""The single LLM gateway. Every agent that wants a language model goes through `extract_json()`, so the
whole desk uses ONE API key, one model setting, one timeout and one error policy.

Providers (LLM_PROVIDER):
  anthropic – Claude via the official `anthropic` SDK (production). Structured outputs
              (`output_config.format`), server-side refusal fallback, streaming for long statements.
  xai       – Grok via xAI's REST Responses API. Structured outputs (`text.format`, strict), `store: false`.
  groq      – open models (default openai/gpt-oss-120b) on Groq's OpenAI-compatible Chat Completions API,
              strict `response_format: json_schema`. Free tier available – used for testing.
  xai and groq use the standard library only, no extra dependency.
The gateway never retries forever and never raises into the pipeline with an unexpected type: callers
get `LLMUnavailable` (not configured) or `LLMError` (configured but failed).

Callers must pass text that has ALREADY been masked by `core.privacy` – the gateway sends exactly what it gets.
"""
from __future__ import annotations

import json
import threading
import time
import urllib.error
import urllib.request

import config


class LLMError(Exception):
    """The LLM was asked but did not return a usable answer."""


class LLMUnavailable(LLMError):
    """No LLM is configured (or its credentials are missing) – work continues without it."""


_FALLBACK_BETA = "server-side-fallback-2026-07-01"
_USER_AGENT = "msme-underwriting-desk/1.0"
_client = None
_client_lock = threading.Lock()


PROVIDERS = ("anthropic", "xai", "groq")


def enabled() -> bool:
    return config.LLM["provider"] in PROVIDERS


def describe() -> dict:
    return {"enabled": enabled(), "provider": config.LLM["provider"],
            "model": config.LLM["model"] if enabled() else None}


def _get_client():
    global _client
    with _client_lock:
        if _client is None:
            try:
                import anthropic
            except ImportError as e:
                raise LLMUnavailable("the 'anthropic' package is not installed (pip install anthropic)") from e
            kwargs = {"timeout": config.LLM["timeout"], "max_retries": 2}
            if config.LLM["api_key"]:
                kwargs["api_key"] = config.LLM["api_key"]
            try:
                _client = anthropic.Anthropic(**kwargs)
            except anthropic.AnthropicError as e:
                raise LLMUnavailable(f"Anthropic client could not be created: {e}") from e
        return _client


def extract_json(system: str, user: str, schema: dict) -> dict:
    """One structured-output request. Returns {"data", "model", "usage", "request_id"}."""
    if not enabled():
        raise LLMUnavailable(f"LLM fallback is switched off (LLM_PROVIDER={config.LLM['provider'] or 'none'})")
    if config.LLM["provider"] == "xai":
        return _xai_extract(system, user, schema)
    if config.LLM["provider"] == "groq":
        return _groq_extract(system, user, schema)
    return _anthropic_extract(system, user, schema)


def _parse_answer(text: str | None) -> dict:
    if not text:
        raise LLMError("the model returned no answer")
    try:
        data = json.loads(text)
    except ValueError as e:
        raise LLMError("the model's answer was not valid JSON") from e
    if not isinstance(data, dict):
        raise LLMError("the model's answer had an unexpected shape")
    return data


# ------------------------------------------------------------------------------------------- shared REST helper
def _post_json(url: str, key: str, body: bytes, name: str) -> dict:
    """POST JSON with bearer auth; 1 try + 2 retries (1 s, 2 s) on rate limits, 5xx and network errors."""
    for attempt in range(3):
        req = urllib.request.Request(url, data=body, method="POST", headers={
            "Authorization": f"Bearer {key}", "Content-Type": "application/json", "Accept": "application/json",
            "User-Agent": _USER_AGENT})                       # Python's default UA is blocked by some API gateways (Cloudflare 1010)
        try:
            with urllib.request.urlopen(req, timeout=config.LLM["timeout"]) as r:
                return json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            if e.code in (401, 403):
                raise LLMUnavailable(f"{name} API key missing, invalid or without access to this model") from e
            if e.code == 404:
                raise LLMError(f"{name} model '{config.LLM['model']}' or endpoint not found") from e
            if e.code == 413:
                raise LLMError(f"document too large for {name}'s current request limit (free tiers cap tokens per minute)") from e
            if e.code in (408, 429) or e.code >= 500:
                if attempt < 2:
                    time.sleep(_retry_delay(e, attempt))
                    continue
                raise LLMError(f"rate limited by {name}" if e.code == 429 else f"{name} API error {e.code}") from e
            raise LLMError(f"{name} API error {e.code}: {_error_text(e)}") from e
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            if attempt < 2:
                time.sleep(2 ** attempt)
                continue
            raise LLMError(f"could not reach {name} (network error or timeout)") from e
        except ValueError as e:
            raise LLMError(f"{name} returned an unreadable response") from e
    raise LLMError(f"{name} request failed")  # pragma: no cover


def _retry_delay(e: urllib.error.HTTPError, attempt: int) -> float:
    """Honour the provider's retry-after header (rate-limit windows are often a minute), capped at 30 s."""
    try:
        return min(30.0, max(1.0, float(e.headers.get("retry-after"))))
    except (TypeError, ValueError):
        return float(2 ** attempt)


def _error_text(e: urllib.error.HTTPError) -> str:
    """The provider's own error message (never contains our document), trimmed."""
    try:
        err = json.loads(e.read().decode("utf-8")).get("error")
        return str(err.get("message") if isinstance(err, dict) else err)[:200]
    except Exception:
        return "no details"


# ------------------------------------------------------------------------------------------- Groq
def _groq_extract(system: str, user: str, schema: dict) -> dict:
    key = config.LLM["groq_api_key"]
    if not key:
        raise LLMUnavailable("GROQ_API_KEY is not set")
    body = json.dumps({
        "model": config.LLM["model"],
        "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
        "response_format": {"type": "json_schema",
                            "json_schema": {"name": "document_extraction", "strict": True, "schema": schema}},
        "max_completion_tokens": config.LLM["groq_max_output_tokens"],
        **({"reasoning_effort": config.LLM["groq_reasoning_effort"]}
           if config.LLM["groq_reasoning_effort"] and config.LLM["model"].startswith("openai/gpt-oss") else {}),
    }).encode()
    resp = _post_json(config.LLM["groq_base_url"] + "/chat/completions", key, body, "Groq")
    choices = resp.get("choices") or []
    if not choices:
        raise LLMError("Groq returned no answer")
    choice = choices[0]
    msg = choice.get("message") or {}
    if msg.get("refusal"):
        raise LLMError("the model declined to process this document")
    if choice.get("finish_reason") == "length":
        raise LLMError("the document produced more output than allowed; it was not truncated, it goes to a human")
    data = _parse_answer(msg.get("content"))
    u = resp.get("usage") or {}
    return {"data": data, "model": resp.get("model") or config.LLM["model"],
            "usage": {"input_tokens": u.get("prompt_tokens"), "output_tokens": u.get("completion_tokens")},
            "request_id": resp.get("id")}


# ------------------------------------------------------------------------------------------- xAI (Grok)
def _xai_extract(system: str, user: str, schema: dict) -> dict:
    key = config.LLM["xai_api_key"]
    if not key:
        raise LLMUnavailable("XAI_API_KEY is not set")
    body = json.dumps({
        "model": config.LLM["model"],
        "input": [{"role": "system", "content": system}, {"role": "user", "content": user}],
        "text": {"format": {"type": "json_schema", "name": "document_extraction", "schema": schema, "strict": True}},
        "store": False,                                   # do not keep the request on xAI's side for later retrieval
        "max_output_tokens": config.LLM["max_output_tokens"],
    }).encode()
    resp = _post_json(config.LLM["xai_base_url"] + "/responses", key, body, "xAI")

    if resp.get("error"):
        raise LLMError("xAI reported an error generating the answer")
    if resp.get("status") != "completed":
        raise LLMError(f"xAI answer not completed (status {resp.get('status')}); the document goes to a human")
    text = None
    for item in resp.get("output") or []:
        if item.get("type") == "message":
            for c in item.get("content") or []:
                if c.get("type") == "output_text":
                    text = c.get("text")
                elif c.get("type") == "refusal":
                    raise LLMError("the model declined to process this document")
    data = _parse_answer(text)
    u = resp.get("usage") or {}
    return {"data": data, "model": resp.get("model") or config.LLM["model"],
            "usage": {"input_tokens": u.get("input_tokens"), "output_tokens": u.get("output_tokens")},
            "request_id": resp.get("id")}


# ------------------------------------------------------------------------------------------- Anthropic (Claude)
def _anthropic_extract(system: str, user: str, schema: dict) -> dict:
    import anthropic

    client = _get_client()
    output_config: dict = {"format": {"type": "json_schema", "schema": schema}}
    if config.LLM["effort"]:
        output_config["effort"] = config.LLM["effort"]
    try:
        with client.beta.messages.stream(
            model=config.LLM["model"],
            max_tokens=config.LLM["max_output_tokens"],
            system=system,
            messages=[{"role": "user", "content": user}],
            output_config=output_config,
            betas=[_FALLBACK_BETA],
            fallbacks="default",
        ) as stream:
            msg = stream.get_final_message()
    except anthropic.AuthenticationError as e:
        raise LLMUnavailable("Anthropic API key missing or invalid") from e
    except anthropic.PermissionDeniedError as e:
        raise LLMUnavailable("Anthropic API key lacks permission for this model") from e
    except anthropic.NotFoundError as e:
        raise LLMError(f"model '{config.LLM['model']}' not found") from e
    except anthropic.RateLimitError as e:
        raise LLMError("rate limited by the LLM provider") from e
    except anthropic.APIStatusError as e:
        raise LLMError(f"LLM API error {e.status_code}") from e
    except anthropic.APIConnectionError as e:          # includes timeouts
        raise LLMError("could not reach the LLM provider (network error or timeout)") from e
    except anthropic.AnthropicError as e:              # e.g. no credentials could be resolved
        raise LLMUnavailable(f"LLM not usable: {e}") from e

    if msg.stop_reason == "refusal":
        raise LLMError("the model declined to process this document")
    if msg.stop_reason == "max_tokens":
        raise LLMError("the document produced more output than allowed; it was not truncated, it goes to a human")
    data = _parse_answer(next((b.text for b in msg.content if getattr(b, "type", None) == "text"), None))
    usage = {"input_tokens": getattr(msg.usage, "input_tokens", None), "output_tokens": getattr(msg.usage, "output_tokens", None)}
    return {"data": data, "model": msg.model, "usage": usage, "request_id": getattr(msg, "_request_id", None)}
