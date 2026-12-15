"""Local LLM configuration persistence for single-user deployments."""

from __future__ import annotations

import ipaddress
import logging
import os
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx
from dotenv import dotenv_values, set_key, unset_key

from config import settings
from libs.exceptions import PermissionDeniedError
from services.browser.public_http import PublicHTTPTransport
from services.llm import router as llm_router

# Fixed mask. Never echo a prefix or suffix of a provider key.
_CONFIGURED_KEY_MASK = "********"
_LOCAL_OLLAMA_NAMES = {"localhost", "host.docker.internal"}

LLM_ENV_FIELDS = {
    "llm_provider": "LLM_PROVIDER",
    "llm_model": "LLM_MODEL",
    "llm_required": "LLM_REQUIRED",
    "openai_api_key": "OPENAI_API_KEY",
    "anthropic_api_key": "ANTHROPIC_API_KEY",
    "deepseek_api_key": "DEEPSEEK_API_KEY",
    "openrouter_api_key": "OPENROUTER_API_KEY",
    "gemini_api_key": "GEMINI_API_KEY",
    "groq_api_key": "GROQ_API_KEY",
}

PROVIDER_KEY_FIELDS = {
    "openai": "openai_api_key",
    "anthropic": "anthropic_api_key",
    "deepseek": "deepseek_api_key",
    "openrouter": "openrouter_api_key",
    "gemini": "gemini_api_key",
    "groq": "groq_api_key",
}

LOCAL_PROVIDERS = ("ollama", "lmstudio", "textgenwebui")

LOCAL_BASE_URL_ENV: dict[str, str] = {
    "ollama": "OLLAMA_BASE_URL",
    "vllm": "VLLM_BASE_URL",
    "lmstudio": "LMSTUDIO_BASE_URL",
}

LOCAL_BASE_URL_FIELD: dict[str, str] = {
    "ollama": "ollama_base_url",
    "vllm": "vllm_base_url",
    "lmstudio": "lmstudio_base_url",
}

OPENAI_COMPAT_BASE_URLS = {
    "deepseek": "https://api.deepseek.com/v1",
    "openrouter": "https://openrouter.ai/api/v1",
    "gemini": "https://generativelanguage.googleapis.com/v1beta/openai/",
    "groq": "https://api.groq.com/openai/v1",
}


def _env_path() -> Path:
    configured = os.environ.get("LOCAL_ENV_FILE")
    if configured:
        return Path(configured).expanduser().resolve()
    return Path(__file__).resolve().parents[2] / ".env"


def _mask_secret(secret: str) -> str | None:
    """Return a constant mask when a key is set.

    The previous mask kept the first and last four characters. That is still
    key material, so callers only learn whether a key is configured.
    """
    if not secret:
        return None
    return _CONFIGURED_KEY_MASK


def ensure_single_user_runtime_config() -> None:
    """Shared provider keys live in the process environment and ``.env``.

    Single-user mode is the local owner configuring their own machine. There
    is no admin role, so a multi-user deployment must not let any logged-in
    account read or rewrite those values.
    """
    if settings.deployment_mode == "single_user":
        return
    raise PermissionDeniedError(
        "LLM runtime configuration is only available in single-user mode"
    )


def _reject_single_line(value: str, field: str) -> str:
    if any(char in value for char in ("\n", "\r", "\x00")):
        from libs.exceptions import ValidationError

        raise ValidationError(f"{field} must be a single line")
    return value


def _allow_private_ollama_host(hostname: str) -> bool:
    """Local and docker hostnames may resolve to loopback or private IPs.

    Public names stay on the default transport, which rejects those answers.
    Link-local and metadata addresses are never allowed, including literals.
    """
    host = hostname.lower().rstrip(".")
    if host in _LOCAL_OLLAMA_NAMES or host.endswith(".localhost"):
        return True
    if "." not in host or host.endswith(".local"):
        return True
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return False
    return (address.is_loopback or address.is_private) and not (
        address.is_link_local
        or address.is_reserved
        or address.is_multicast
        or address.is_unspecified
    )


def _normalize_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in {"1", "true", "yes", "on"}


def _apply_runtime_setting(field: str, value: Any) -> None:
    setattr(settings, field, value)
    env_name = LLM_ENV_FIELDS[field]
    if isinstance(value, bool):
        os.environ[env_name] = "true" if value else "false"
    elif value:
        os.environ[env_name] = str(value)
    else:
        os.environ.pop(env_name, None)


def _refresh_llm_registry() -> None:
    llm_router._registry = None


def _get_provider_secret(provider: str) -> str:
    field = PROVIDER_KEY_FIELDS.get(provider)
    if not field:
        return ""
    return str(getattr(settings, field, "") or "")


def get_llm_runtime_config() -> dict[str, Any]:
    ensure_single_user_runtime_config()
    env_values = dotenv_values(_env_path())
    providers = []
    for provider in (*PROVIDER_KEY_FIELDS.keys(), *LOCAL_PROVIDERS):
        field = PROVIDER_KEY_FIELDS.get(provider)
        raw = (
            str(
                env_values.get(LLM_ENV_FIELDS[field], "")
                or getattr(settings, field)
                or ""
            )
            if field
            else ""
        )
        providers.append(
            {
                "provider": provider,
                "has_key": bool(raw),
                "masked_key": _mask_secret(raw),
                "requires_key": provider in PROVIDER_KEY_FIELDS,
            }
        )

    return {
        "provider": settings.llm_provider,
        "model": settings.llm_model,
        "llm_required": settings.llm_required,
        "providers": providers,
    }


def update_llm_runtime_config(payload: dict[str, Any]) -> dict[str, Any]:
    ensure_single_user_runtime_config()
    env_path = _env_path()

    updates: dict[str, Any] = {}
    if "provider" in payload:
        updates["llm_provider"] = _reject_single_line(
            str(payload["provider"]).strip().lower(), "provider"
        )
    if "model" in payload:
        updates["llm_model"] = _reject_single_line(
            str(payload["model"]).strip(), "model"
        )
    if "llm_required" in payload:
        updates["llm_required"] = _normalize_bool(payload["llm_required"])

    base_url_update: tuple[str, str, str] | None = None
    if "base_url" in payload:
        target_provider = updates.get("llm_provider", settings.llm_provider)
        env_key = LOCAL_BASE_URL_ENV.get(target_provider)
        attr_field = LOCAL_BASE_URL_FIELD.get(target_provider)
        if env_key and attr_field:
            base_url = _reject_single_line(
                str(payload["base_url"]).strip().rstrip("/"), "base_url"
            )
            base_url_update = (env_key, attr_field, base_url)

    provider_keys = payload.get("provider_keys") or {}
    for provider, secret in provider_keys.items():
        field = PROVIDER_KEY_FIELDS.get(provider)
        if not field:
            continue
        updates[field] = _reject_single_line(str(secret).strip(), field)

    env_path.touch(exist_ok=True)
    if base_url_update is not None:
        env_key, attr_field, base_url = base_url_update
        # quote_mode=always so a value cannot break out into another .env line.
        set_key(env_path, env_key, base_url, quote_mode="always")
        setattr(settings, attr_field, base_url)
        os.environ[env_key] = base_url

    for field, value in updates.items():
        env_name = LLM_ENV_FIELDS[field]
        if value == "":
            unset_key(env_path, env_name, quote_mode="always")
        else:
            serialized = (
                "true" if value is True else "false" if value is False else str(value)
            )
            set_key(env_path, env_name, serialized, quote_mode="always")
        _apply_runtime_setting(field, value)

    _refresh_llm_registry()
    return get_llm_runtime_config()


async def test_llm_connection(
    provider: str,
    model: str | None = None,
    api_key: str | None = None,
) -> dict[str, Any]:
    ensure_single_user_runtime_config()
    provider = _reject_single_line(provider.strip().lower(), "provider")
    if api_key is not None:
        api_key = _reject_single_line(api_key, "api_key")
    secret = (api_key or "").strip() or _get_provider_secret(provider)
    if provider not in PROVIDER_KEY_FIELDS and provider not in LOCAL_PROVIDERS:
        raise ValueError(f"Unsupported provider: {provider}")
    if provider in PROVIDER_KEY_FIELDS and not secret:
        raise ValueError(f"No API key configured for {provider}")

    selected_model = (model or "").strip() or llm_router._default_model_for_provider(
        provider, settings.llm_model
    )

    if provider == "anthropic":
        client = llm_router.AnthropicClient(secret, selected_model)
    elif provider == "ollama":
        client = llm_router.OpenAIClient(
            "ollama",
            selected_model,
            base_url=f"{settings.ollama_base_url}/v1",
            name="ollama",
        )
    elif provider == "lmstudio":
        client = llm_router.OpenAIClient(
            "lm-studio",
            selected_model,
            base_url=settings.lmstudio_base_url,
            name="lmstudio",
        )
    elif provider == "textgenwebui":
        client = llm_router.OpenAIClient(
            "none",
            selected_model,
            base_url=settings.textgenwebui_base_url,
            name="textgenwebui",
        )
    else:
        client = llm_router.OpenAIClient(
            secret,
            selected_model,
            base_url=OPENAI_COMPAT_BASE_URLS.get(provider),
            name=provider,
        )

    response, usage = await client.extract(
        "Return exactly the word OK.",
        "Connection test. Reply with OK only.",
    )
    return {
        "provider": provider,
        "model": selected_model,
        "ok": "OK" in response.upper(),
        "response_preview": response[:80],
        "usage": usage,
    }


logger = logging.getLogger(__name__)


async def get_ollama_models(base_url: str | None = None) -> list[dict[str, Any]]:
    """Fetch available models from a running Ollama instance.

    Outside single-user mode the client-supplied base URL is ignored. The
    request uses the pinned public transport, does not follow redirects, and
    does not honor HTTP(S)_PROXY.
    """
    if settings.deployment_mode != "single_user":
        base_url = None
    url = _reject_single_line(
        (base_url or settings.ollama_base_url).strip().rstrip("/"), "base_url"
    )
    parsed = urlparse(url)
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.hostname
        or parsed.username
        or parsed.password
    ):
        raise ValueError("Invalid Ollama base URL")
    transport = PublicHTTPTransport(
        allow_private=_allow_private_ollama_host(parsed.hostname)
    )
    async with httpx.AsyncClient(
        timeout=10,
        transport=transport,
        trust_env=False,
        follow_redirects=False,
    ) as client:
        resp = await client.get(f"{url}/api/tags")
        if resp.is_redirect:
            raise ValueError("Ollama redirect blocked")
        resp.raise_for_status()
        data = resp.json()
    models = data.get("models", [])
    return [
        {
            "name": m.get("name", ""),
            "size": m.get("size", 0),
            "modified_at": m.get("modified_at", ""),
        }
        for m in models
    ]
