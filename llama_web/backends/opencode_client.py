"""opencode.ai remote OpenAI-compatible backend.

opencode.ai is an externally managed hosted gateway:
models are discovered from the opencode.ai model-list endpoint and chat
completions are proxied straight to the OpenAI-compatible inference endpoint
with the configured API key. Model ids are namespaced with ``opencode/`` inside
llama_web so they cannot collide with models reported by another backend, and they
match the provider id OpenCode itself uses in opencode.jsonc
(``opencode/<model>``), so the agentic framework picks them up from the same
generated config without a special case.
"""

import copy
import uuid
import requests
import threading
import time

from llama_web.models import model_test_profiles

from llama_web.storage import settings_store


class OpenCodeError(RuntimeError):
    pass


_DEFAULT_ROOT_URL = "https://opencode.ai/inference"
_DEFAULT_BASE_URL = _DEFAULT_ROOT_URL + "/openai"
_PREFIX = "opencode/"
_USER_AGENT = "llama_web-local-webui/1.0 (OpenCode Console client)"

# Both billing surfaces are discoverable with one key; the catalog shows models
# from each, plus models advertised by both. The saved plan is the preferred
# route for models that exist on both surfaces.
_PLANS = ("payg", "go")
_PLAN_LABELS = {"payg": "pay-as-you-go", "go": "Go plan"}


def plan() -> str:
    """Preferred billing surface: 'payg' (per-credit pay-as-you-go Console,
    base …/inference/openai) or 'go' (OpenCode Go subscription, base
    …/inference/go/openai). Used when a model exists on both surfaces."""
    value = (settings_store.get("opencode_api_plan") or "payg").strip().lower()
    return "go" if value == "go" else "payg"


def _override_url() -> str:
    return (settings_store.get("opencode_api_base_url") or "").rstrip("/")


def _root_url_for(plan_name: str) -> str:
    """The …/inference root for one billing surface. An admin's explicit
    base-URL override wins and is honored as-is (advanced use only); otherwise
    the plan chooses the product path."""
    override = _override_url()
    if override:
        return override
    if plan_name == "go":
        return _DEFAULT_ROOT_URL + "/go/openai"
    return _DEFAULT_ROOT_URL + "/openai"


def _root_url() -> str:
    """Root for the preferred plan (kept for callers without a model context)."""
    return _root_url_for(plan())


def base_url() -> str:
    return _root_url_for(plan())


def base_url_for(plan_name: str) -> str:
    """OpenAI-compatible base for a specific billing surface."""
    return _root_url_for(plan_name)


def _models_url_for(plan_name: str) -> str:
    """Model-list endpoint for one billing surface: …/inference/v1/models for
    pay-as-you-go, …/inference/go/v1/models for the Go plan."""
    override = _override_url()
    if override:
        base = override
        marker = "/inference"
        position = base.find(marker)
        root = base if position < 0 else base[:position + len(marker)]
        return root + "/v1/models"
    root = _DEFAULT_ROOT_URL
    return root + ("/go/v1/models" if plan_name == "go" else "/v1/models")


def _models_url() -> str:
    """Model-list endpoint for the preferred plan (kept for callers/tests)."""
    return _models_url_for(plan())


def _model_plans() -> dict[str, tuple[str, ...]]:
    """Plan availability discovered with the current catalog, keyed by
    namespaced model id. Empty when no catalog has been loaded."""
    return _models_cache.get("plans", {}) if _models_cache.get("models") else {}


def _plan_for_model(model: str) -> str:
    """Which billing surface serves a model: the preferred plan when the model
    is on both, otherwise the only surface that advertised it."""
    key = f"{_PREFIX}{_served_id(model)}"
    plans = _model_plans().get(key, ())
    preferred = plan()
    if preferred in plans:
        return preferred
    return plans[0] if plans else preferred


def base_url_for_model(model: str) -> str:
    """OpenAI-compatible base to use for a specific model id."""
    return base_url_for(_plan_for_model(model))


def _v1_url_for(plan_name: str) -> str:
    return base_url_for(plan_name).rstrip("/") + "/v1"


def _v1_url() -> str:
    return _v1_url_for(plan())


def _any_configured_key() -> str:
    """A key for read-only catalog discovery when no specific user is in context."""
    from llama_web.storage import user_credentials, users_store
    legacy = settings_store.get("opencode_api_key")
    if legacy:
        return legacy
    try:
        for row in users_store.list_users(page=1, per_page=100)["users"]:
            value = user_credentials.get(row["id"], user_credentials.OPENCODE_KEY)
            if value:
                return value
    except Exception:
        pass
    return ""


def api_key(user_id: str | None = None) -> str:
    """A specific user's encrypted key for requests, or any configured key for
    shared catalog discovery. Chat traffic never silently borrows another user's key."""
    from llama_web.storage import user_credentials
    if user_id:
        return user_credentials.get(user_id, user_credentials.OPENCODE_KEY) or ""
    return _any_configured_key()


def set_api_key(user_id: str, value: str | None) -> None:
    from llama_web.storage import user_credentials
    user_credentials.set(user_id, user_credentials.OPENCODE_KEY, value)


def _headers(user_id: str | None = None) -> dict[str, str]:
    key = api_key(user_id)
    headers = {"User-Agent": _USER_AGENT}
    if key:
        headers["Authorization"] = f"Bearer {key}"
    return headers


def _served_id(model: str) -> str:
    return model[len(_PREFIX):] if model.startswith(_PREFIX) else model


def owns_model(model: str) -> bool:
    return isinstance(model, str) and model.startswith(_PREFIX)


def _context_chain(item: dict):
    """opencode.ai model entries carry a limit block ({context, output}); fall back to
    the flat keys OpenAI-compatible deployments return."""
    if not isinstance(item, dict):
        return None, None
    limit = item.get("limit") if isinstance(item.get("limit"), dict) else {}
    context = next((item.get(key) for key in ("context_limit", "context_length", "max_model_len")
                    if isinstance(item.get(key), int) and item.get(key) > 0), None)
    if context is None:
        context = limit.get("context")
    output = limit.get("output") if isinstance(limit.get("output"), int) else None
    return context, output


_MODELS_CACHE_SECONDS = 60.0
_models_cache: dict = {'loaded_at': 0.0, 'models': [], 'plans': {}}
_models_cache_lock = threading.Lock()


def _plan_label(plans: set[str], model_id: str) -> str:
    if str(model_id).endswith("-free"):
        return "free"
    if len(plans) > 1:
        return "both plans"
    return _PLAN_LABELS[next(iter(plans))]


def list_models(user_id: str | None = None) -> list[dict]:
    """Chat models served by opencode.ai — requires an API key. Both billing
    surfaces are discovered (pay-as-you-go and OpenCode Go) and merged by model
    id; the catalog labels each model with the plan(s) that serve it. Without a
    key there is nothing to reach, so return an empty list (an unconfigured
    backend is normal, not an error); with a key, an upstream failure raises so
    the UI can show the cause. Results are cached for a minute: listing is
    called on every help/config snapshot build and must not turn into
    per-request upstream traffic."""
    if not api_key(user_id):
        return []
    with _models_cache_lock:
        cached, at = _models_cache['models'], _models_cache['loaded_at']
        if cached and time.monotonic() - at < _MODELS_CACHE_SECONDS:
            return copy.deepcopy(cached)
    catalogs: dict[str, list] = {}
    first_error: Exception | None = None
    for plan_name in _PLANS:
        try:
            response = requests.get(_models_url_for(plan_name), headers=_headers(user_id), timeout=15)
            if response.status_code >= 400:
                raise OpenCodeError(_http_error(response))
            items = response.json().get("data", [])
            if not isinstance(items, list):
                raise ValueError("invalid model list")
            catalogs[plan_name] = items
        except (requests.RequestException, ValueError, AttributeError, OpenCodeError) as exc:
            if first_error is None:
                first_error = exc
    if not catalogs:
        if cached:
            # Stale-list failure-safety: an upstream hiccup must not wipe known
            # models from every panel that consults this inventory.
            return copy.deepcopy(cached)
        if isinstance(first_error, requests.RequestException):
            raise OpenCodeError(
                f"Could not reach opencode.ai at {_models_url_for(_PLANS[0])}: {first_error}"
            ) from first_error
        if isinstance(first_error, OpenCodeError):
            raise first_error
        raise OpenCodeError("opencode.ai returned an invalid model list.")
    models: list[dict] = []
    plans_by_id: dict[str, set[str]] = {}
    index: dict[str, int] = {}
    for plan_name in _PLANS:
        for item in catalogs.get(plan_name, []):
            if not isinstance(item, dict):
                continue
            model_id = item.get("id")
            if not model_id or model_id.startswith("jev"):
                # Jev models are structured evaluators, not chat models.
                continue
            key = f"{_PREFIX}{model_id}"
            if key in index:
                # A model on both surfaces keeps one catalog entry, labeled as
                # available on both; its metadata comes from the first catalog.
                plans = plans_by_id.setdefault(key, {plan_name})
                plans.add(plan_name)
                models[index[key]]["quantization"] = (
                    "remote opencode.ai (" + _plan_label(plans, model_id) + ")")
                continue
            name = item.get("name") or item.get("display_name")
            context, output = _context_chain(item)
            plans = {plan_name}
            plans_by_id[key] = plans
            index[key] = len(models)
            models.append({
                "id": key,
                "publisher": "opencode.ai",
                "type": "llm",
                "state": "loaded",
                "quantization": "remote opencode.ai (" + _plan_label(plans, model_id) + ")",
                "plans": sorted(plans),
                "externally_managed": True,
                "deletable": False,
                "max_context_length": context,
                "configured_context_length": context,
                "output_tokens_limit": output,
                "name": name if isinstance(name, str) else model_id,
            })
    with _models_cache_lock:
        _models_cache.update(
            loaded_at=time.monotonic(), models=models,
            plans={key: tuple(sorted(value)) for key, value in plans_by_id.items()},
        )
    return models


def verify_model(model: str, user_id: str | None = None) -> None:
    if not owns_model(model):
        raise OpenCodeError(f"Not an opencode.ai model id: {model}")
    if not api_key(user_id):
        raise OpenCodeError(
            "No opencode.ai API key is configured for this account. "
            "Set it in Settings before selecting an opencode.ai model.")
    if model not in {item["id"] for item in list_models()}:
        raise OpenCodeError(
            f"{model} is not currently served by opencode.ai. "
            "Check the model id against https://opencode.ai/models first.")


def chat_stream(
    messages: list[dict],
    model: str,
    temperature: float = 0.7,
    max_tokens: int | None = None,
    tools: list[dict] | None = None,
    session_id: str | None = None,
    parallel_tool_calls: bool | None = None,
    user_id: str | None = None,
    reasoning_effort: str | None = None,
):
    payload = {
        "model": _served_id(model),
        "messages": messages,
        "temperature": temperature,
        "stream": True,
        "stream_options": {"include_usage": True},
    }
    if max_tokens:
        payload["max_tokens"] = max_tokens
    if reasoning_effort:
        payload["reasoning_effort"] = reasoning_effort
    if tools:
        payload["tools"] = tools
        payload["tool_choice"] = "auto"
        if parallel_tool_calls is not None:
            payload["parallel_tool_calls"] = parallel_tool_calls

    headers = _headers(user_id)
    # The Go surface requires a stable per-conversation routing header; without it
    # requests fail with HTTP 400 "missing x-opencode-session and cannot be routed".
    headers['x-opencode-session'] = (session_id or uuid.uuid4().hex)[:120]
    try:
        with requests.post(
            f"{_v1_url_for(_plan_for_model(model))}/chat/completions",
            json=model_test_profiles.apply(payload, "opencode"),
            headers=headers,
            stream=True,
            # opencode.ai is a cloud gateway far beyond the LAN; a slow first token
            # from a distant provider must survive long enough to stream at all.
            timeout=(15, 1800),
        ) as response:
            if response.status_code >= 400:
                raise OpenCodeError(_http_error(response))
            for line in response.iter_lines(chunk_size=1):
                if line:
                    yield line.decode("utf-8", errors="replace")
    except requests.RequestException as exc:
        raise OpenCodeError(f"opencode.ai chat request failed: {exc}") from exc


def _http_error(response) -> str:
    detail = ""
    try:
        body = response.json()
        error = body.get("error")
        detail = error.get("message", "") if isinstance(error, dict) else str(error or "")
    except (ValueError, AttributeError):
        detail = (response.text or "").strip()
    suffix = f": {detail}" if detail else ""
    if response.status_code in (401, 403):
        return (f"opencode.ai rejected the request with HTTP {response.status_code} "
                f"(check the API key in Settings){suffix}")
    if response.status_code == 402:
        return ("This opencode.ai account has no credit available (HTTP 402). If you are "
                "subscribed to OpenCode Go, set the account plan to OpenCode Go in "
                "Settings (Go traffic uses a dedicated endpoint); otherwise add credits "
                "at https://opencode.ai/console or pick a free opencode.ai model "
                "(the ids ending in -free).")
    return f"opencode.ai request failed with HTTP {response.status_code}{suffix}"
