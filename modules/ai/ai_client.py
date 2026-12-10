"""Single-turn client for OpenAI-compatible chat completions."""

import json

import requests

DEFAULT_BASE_URL = "https://api.orcarouter.ai/v1"
DEFAULT_MODELS = {
    "cheap": "anthropic/claude-haiku-4.5",
    "mid": "anthropic/claude-sonnet-4.5",
}


class AIError(RuntimeError):
    """Raised when the model call fails or returns something unusable."""


def chat(
    prompt: str,
    config: dict,
    *,
    model: str | None = None,
    tier: str = "cheap",
    max_tokens: int = 4000,
    temperature: float = 0.2,
    json_object: bool = False,
    timeout: int = 120,
    usage: dict | None = None,
) -> str:
    """
    Send a single-turn prompt to the configured endpoint and return the reply text.

    Pass a dict as `usage` to have token counts written into it, so callers can
    report what a run actually cost.
    """
    if tier not in DEFAULT_MODELS:
        raise AIError(f"Invalid model tier: {tier}")
    llm = config.get("llm", {})
    legacy = config.get("openrouter", {})
    base_url = llm.get("base_url") or DEFAULT_BASE_URL
    api_key = (llm.get("api_key") or "").strip()
    default_model = DEFAULT_MODELS[tier]
    if not llm.get("base_url") and not api_key and legacy:
        base_url = "https://openrouter.ai/api/v1"
        api_key = (legacy.get("api_key") or "").strip()
        default_model = legacy.get("model") or "deepseek/deepseek-chat"
    if not api_key:
        raise AIError("Set llm.api_key or LLM_API_KEY")

    body = {
        "model": model or llm.get("models", {}).get(tier) or default_model,
        "messages": [{"role": "user", "content": prompt}],
        "max_tokens": max_tokens,
        "temperature": temperature,
    }
    if json_object:
        body["response_format"] = {"type": "json_object"}

    if usage is not None:
        # Even a failed request has a model, though billing data may be unavailable.
        usage.update(_usage({}, body["model"]))
    try:
        resp = requests.post(
            base_url.rstrip("/") + "/chat/completions",
            headers={
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
            },
            json=body,
            timeout=timeout,
        )
    except requests.RequestException as exc:
        raise AIError(f"LLM request failed: {exc}") from exc

    if resp.status_code != 200:
        raise AIError(f"LLM returned {resp.status_code}: {resp.text[:400]}")

    try:
        payload = resp.json()
    except ValueError as exc:
        raise AIError("LLM returned an invalid response") from exc
    if not isinstance(payload, dict):
        raise AIError("LLM returned an invalid response")
    if usage is not None:
        try:
            usage.update(_usage(payload, body["model"]))
        except (AttributeError, TypeError) as exc:
            raise AIError("LLM returned an invalid usage block") from exc
    try:
        text = _extract(payload)
    except (AttributeError, TypeError) as exc:
        raise AIError("LLM returned an invalid response") from exc
    if not isinstance(text, str):
        raise AIError("LLM returned non-text content")
    return text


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

    `cost` is only present when the provider returns it.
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
        err = payload.get("error")
        raise AIError(f"LLM returned no choices: {err or payload}")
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
    from unittest.mock import Mock, patch

    reply = Mock(status_code=200)
    reply.json.return_value = {"choices": [{"message": {"content": "ok"}}]}
    with patch.object(requests, "post", return_value=reply) as post:
        assert chat("x", {"llm": {"api_key": "default"}}) == "ok"
        assert post.call_args.args[0] == DEFAULT_BASE_URL + "/chat/completions"
        assert post.call_args.kwargs["json"]["model"] == DEFAULT_MODELS["cheap"]
        chat("x", {"llm": {"base_url": "https://example.invalid/v1/", "api_key": "new",
                           "models": {"mid": "custom/model"}}}, tier="mid")
        assert post.call_args.args[0] == "https://example.invalid/v1/chat/completions"
        assert post.call_args.kwargs["headers"]["Authorization"] == "Bearer new"
        assert post.call_args.kwargs["json"]["model"] == "custom/model"
        chat("x", {"openrouter": {"api_key": "old", "model": "legacy/model"}}, tier="mid")
        assert post.call_args.args[0] == "https://openrouter.ai/api/v1/chat/completions"
        assert post.call_args.kwargs["headers"]["Authorization"] == "Bearer old"
        assert post.call_args.kwargs["json"]["model"] == "legacy/model"
    print("ai_client OK")
