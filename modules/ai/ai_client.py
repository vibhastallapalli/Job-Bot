"""
OpenRouter chat client.

Deliberately not the Anthropic SDK: resume tailoring runs on every queued job,
so it goes to a cheap model through OpenRouter's OpenAI-compatible REST API.
The Anthropic path (modules/ai/ai_form_filler.py) is separate and stays on the
official SDK.

Only `requests` is used, which the project already depends on.

    from modules.ai.ai_client import chat_json
    data = chat_json(prompt, config)
"""

import json

import requests

_URL = "https://openrouter.ai/api/v1/chat/completions"

# Swap in config.json -> openrouter.model; OpenRouter slugs change over time,
# so verify this one is still served before trusting a failure.
DEFAULT_MODEL = "deepseek/deepseek-chat"


class AIError(RuntimeError):
    """Raised when the model call fails or returns something unusable."""


def chat(
    prompt: str,
    config: dict,
    *,
    model: str | None = None,
    max_tokens: int = 4000,
    temperature: float = 0.2,
    json_object: bool = False,
    timeout: int = 120,
    usage: dict | None = None,
) -> str:
    """
    Send a single-turn prompt to OpenRouter and return the reply text.

    Pass a dict as `usage` to have token counts written into it, so callers can
    report what a run actually cost.
    """
    orc = config.get("openrouter", {})
    api_key = (orc.get("api_key") or "").strip()
    if not api_key:
        raise AIError("openrouter.api_key is not set in config.json")

    body = {
        "model": model or orc.get("model") or DEFAULT_MODEL,
        "messages": [{"role": "user", "content": prompt}],
        "max_tokens": max_tokens,
        "temperature": temperature,
    }
    if json_object:
        body["response_format"] = {"type": "json_object"}

    try:
        resp = requests.post(
            _URL,
            headers={
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
            },
            json=body,
            timeout=timeout,
        )
    except requests.RequestException as exc:
        raise AIError(f"OpenRouter request failed: {exc}") from exc

    if resp.status_code != 200:
        raise AIError(f"OpenRouter returned {resp.status_code}: {resp.text[:400]}")

    payload = resp.json()
    if usage is not None:
        usage.update(_usage(payload, body["model"]))
    return _extract(payload)


def chat_json(prompt: str, config: dict, **kwargs) -> dict:
    """Same as chat(), but parse the reply as JSON."""
    kwargs.setdefault("json_object", True)
    text = chat(prompt, config, **kwargs)
    try:
        return _loads_loose(text)
    except json.JSONDecodeError as exc:
        raise AIError(f"Model did not return valid JSON: {text[:400]}") from exc


def _usage(payload: dict, model: str) -> dict:
    """
    Pull token counts out of the response.

    `cost` is only present if the provider returned one — OpenRouter's activity
    page is the authoritative number, so this is never computed from a guessed
    price table.
    """
    u = payload.get("usage") or {}
    out = {
        "model": payload.get("model") or model,
        "prompt_tokens": u.get("prompt_tokens", 0),
        "completion_tokens": u.get("completion_tokens", 0),
        "total_tokens": u.get("total_tokens", 0),
    }
    if "cost" in u:
        out["cost"] = u["cost"]
    return out


def _extract(payload: dict) -> str:
    """Pull the message text out of an OpenAI-shaped response."""
    choices = payload.get("choices") or []
    if not choices:
        # OpenRouter reports upstream provider failures in a top-level `error`.
        err = payload.get("error")
        raise AIError(f"OpenRouter returned no choices: {err or payload}")
    return (choices[0].get("message") or {}).get("content") or ""


def _loads_loose(text: str) -> dict:
    """Parse JSON that may be wrapped in a ```json fence."""
    s = text.strip()
    if s.startswith("```"):
        s = s.split("\n", 1)[1] if "\n" in s else s[3:]
        if s.rstrip().endswith("```"):
            s = s.rstrip()[:-3]
    return json.loads(s)


if __name__ == "__main__":
    # Offline self-check: response parsing, the shapes that actually bite.
    assert _extract({"choices": [{"message": {"content": "hi"}}]}) == "hi"
    assert _loads_loose('{"a": 1}') == {"a": 1}
    assert _loads_loose('```json\n{"a": 1}\n```') == {"a": 1}
    assert _loads_loose('```\n{"a": 1}\n```') == {"a": 1}
    for bad in ({"choices": []}, {"error": {"message": "upstream down"}}):
        try:
            _extract(bad)
            raise SystemExit("should have raised on empty choices")
        except AIError:
            pass
    try:
        chat("x", {})
        raise SystemExit("should have raised on missing key")
    except AIError as e:
        assert "api_key" in str(e)
    print("ai_client OK")
