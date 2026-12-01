"""Model profiles, capability routing, and secret handling for content-intake."""

from __future__ import annotations

import json
import os
import re
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any


MODEL_CONFIG_VERSION = 1
DEFAULT_DISTRIBUTION = "content-intake"
DEFAULT_CAPABILITY_PROFILE = "full"
CAPABILITY_PROFILES = {
    "full": {
        "distribution": DEFAULT_DISTRIBUTION,
        "host_agent_capabilities": ["text", "vision", "structured_output", "translation"],
        "semantic_vision": True,
    },
    "windows-claude-xhs-ocr": {
        "distribution": "claude-windows",
        "host_agent_capabilities": ["final_review", "structured_output", "text", "translation"],
        "semantic_vision": False,
    },
}
MODEL_PRESETS = {
    "deepseek": {
        "runtime": "openai-compatible",
        "base_url": "https://api.deepseek.com",
        "api_key_env": "DEEPSEEK_API_KEY",
    },
    "glm": {
        "runtime": "openai-compatible",
        "base_url": "https://open.bigmodel.cn/api/paas/v4/",
        "api_key_env": "ZAI_API_KEY",
    },
    "custom": {"runtime": "openai-compatible", "base_url": "", "api_key_env": ""},
    "host-agent": {"runtime": "host-agent", "base_url": "", "api_key_env": ""},
    "capture-only": {"runtime": "capture-only", "base_url": "", "api_key_env": ""},
}

ROLE_CAPABILITIES = {
    "text_analysis": "text",
    "vision_analysis": "vision",
    "translation": "translation",
    "final_review": "text",
}


def capability_profile_name(config: dict[str, Any]) -> str:
    name = str(config.get("capability_profile") or DEFAULT_CAPABILITY_PROFILE)
    return name if name in CAPABILITY_PROFILES else DEFAULT_CAPABILITY_PROFILE


def capability_profile(config: dict[str, Any]) -> dict[str, Any]:
    return dict(CAPABILITY_PROFILES[capability_profile_name(config)])


def capability_profile_allows_semantic_vision(config: dict[str, Any]) -> bool:
    return bool(capability_profile(config).get("semantic_vision"))


def required_model_route_roles(config: dict[str, Any]) -> list[str]:
    roles = ["text_analysis", "translation", "final_review"]
    if capability_profile_allows_semantic_vision(config):
        roles.append("vision_analysis")
    return roles


def required_analysis_roles(payload: dict[str, Any], config: dict[str, Any]) -> set[str]:
    roles = {"text", "review"}
    if capability_profile_allows_semantic_vision(config) and (
        str(payload.get("content_type") or "") == "video" or int(payload.get("image_count") or 0) > 0
    ):
        roles.add("vision")
    return roles


def model_config_path(library: Path) -> Path:
    return library / "config" / "models.json"


def default_model_config(*, capability_profile: str = DEFAULT_CAPABILITY_PROFILE) -> dict[str, Any]:
    profile_name = capability_profile if capability_profile in CAPABILITY_PROFILES else DEFAULT_CAPABILITY_PROFILE
    profile = CAPABILITY_PROFILES[profile_name]
    routes = {
        "text_analysis": "host-agent",
        "translation": "host-agent",
        "final_review": "host-agent",
    }
    if profile["semantic_vision"]:
        routes["vision_analysis"] = "host-agent"
    return {
        "schema_version": MODEL_CONFIG_VERSION,
        "distribution": profile["distribution"],
        "capability_profile": profile_name,
        "profiles": {
            "host-agent": {
                "runtime": "host-agent",
                "preset": "host-agent",
                "base_url": "",
                "model": "current-agent",
                "capabilities": list(profile["host_agent_capabilities"]),
            }
        },
        "routes": routes,
        "remote_content_allowed": False,
    }


def load_model_config(library: Path) -> dict[str, Any]:
    path = model_config_path(library)
    if not path.exists():
        return default_model_config()
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except OSError:
        return {
            "schema_version": MODEL_CONFIG_VERSION,
            "profiles": {},
            "routes": {},
            "remote_content_allowed": False,
            "config_error": "unreadable",
        }
    except json.JSONDecodeError:
        return {
            "schema_version": MODEL_CONFIG_VERSION,
            "profiles": {},
            "routes": {},
            "remote_content_allowed": False,
            "config_error": "invalid_json",
        }
    if not isinstance(value, dict):
        return {
            "schema_version": MODEL_CONFIG_VERSION,
            "profiles": {},
            "routes": {},
            "remote_content_allowed": False,
            "config_error": "invalid_shape",
        }
    value.setdefault("schema_version", MODEL_CONFIG_VERSION)
    value.setdefault("profiles", {})
    value.setdefault("routes", {})
    value.setdefault("remote_content_allowed", False)
    value.setdefault("distribution", DEFAULT_DISTRIBUTION)
    value.setdefault("capability_profile", DEFAULT_CAPABILITY_PROFILE)
    if capability_profile_name(value) == "windows-claude-xhs-ocr":
        value["capability_profile"] = "windows-claude-xhs-ocr"
        value["distribution"] = CAPABILITY_PROFILES["windows-claude-xhs-ocr"]["distribution"]
        value["routes"].pop("vision_analysis", None)
        host_agent = value["profiles"].get("host-agent")
        if isinstance(host_agent, dict) and str(host_agent.get("runtime") or "") == "host-agent":
            host_agent["capabilities"] = list(CAPABILITY_PROFILES["windows-claude-xhs-ocr"]["host_agent_capabilities"])
    return value


def write_model_config(library: Path, config: dict[str, Any]) -> Path:
    path = model_config_path(library)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(config, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return path


def configure_model_profile(
    library: Path,
    *,
    name: str,
    preset: str,
    model: str,
    secret_source: str,
    capabilities: list[str],
    base_url: str = "",
    routes: list[str] | None = None,
    max_input_chars: int = 60000,
) -> dict[str, Any]:
    if preset not in MODEL_PRESETS:
        raise ValueError(f"Unknown model preset: {preset}")
    if not name.strip():
        raise ValueError("Model profile name is required")
    template = MODEL_PRESETS[preset]
    profile: dict[str, Any] = {
        "runtime": template["runtime"],
        "preset": preset,
        "base_url": base_url or template["base_url"],
        "model": model,
        "capabilities": sorted(set(capabilities)),
        "max_input_chars": max(256, int(max_input_chars)),
    }
    if secret_source.startswith("env:"):
        profile["api_key_env"] = secret_source.split(":", 1)[1].strip()
    elif secret_source.startswith("file:"):
        profile["api_key_file"] = secret_source.split(":", 1)[1].strip()
    elif secret_source not in {"none", "prompt"}:
        raise ValueError("secret_source must be env:NAME, file:PATH, prompt, or none")
    elif template.get("api_key_env") and secret_source == "prompt":
        profile["api_key_file"] = f".secrets/providers/{name}.key"
    elif template.get("api_key_env"):
        profile["api_key_env"] = str(template["api_key_env"])

    config = load_model_config(library)
    config.pop("config_error", None)
    config["profiles"][name] = profile
    for role in routes or []:
        if role not in ROLE_CAPABILITIES:
            raise ValueError(f"Unknown model role: {role}")
        config["routes"][role] = name
    write_model_config(library, config)
    return profile


def resolve_model_routes(config: dict[str, Any]) -> dict[str, Any]:
    profiles = config.get("profiles") or {}
    routes = config.get("routes") or {}
    resolved: dict[str, str] = {}
    missing: list[str] = []
    for role in required_model_route_roles(config):
        required = ROLE_CAPABILITIES[role]
        profile_name = routes.get(role)
        if not profile_name:
            missing.append(role)
            continue
        profile = profiles.get(profile_name)
        capabilities = set((profile or {}).get("capabilities") or [])
        allowed = required in capabilities or (role == "translation" and "text" in capabilities)
        if profile and (not required or allowed):
            resolved[role] = str(profile_name)
        else:
            missing.append(str(role))
    return {"resolved": resolved, "missing_capabilities": sorted(missing)}


def resolve_model_api_key(library: Path, profile: dict[str, Any]) -> str:
    env_name = str(profile.get("api_key_env") or "")
    if env_name:
        return os.environ.get(env_name, "")
    file_name = str(profile.get("api_key_file") or "")
    if not file_name:
        return ""
    path = Path(file_name).expanduser()
    if not path.is_absolute():
        path = library / path
    if not path.exists():
        return ""
    return path.read_text(encoding="utf-8").strip()


def redact_model_secrets(text: str, secrets: list[str] | None = None) -> str:
    result = text
    for secret in secrets or []:
        if secret:
            result = result.replace(secret, "[REDACTED]")
    return result


def parse_structured_model_content(content: Any) -> dict[str, Any]:
    if isinstance(content, dict):
        return {"status": "completed", "output": content}
    text = str(content or "").strip()
    fenced = re.fullmatch(r"```(?:json)?\s*(.*?)\s*```", text, flags=re.S | re.I)
    if fenced:
        text = fenced.group(1).strip()
    try:
        value = json.loads(text)
    except json.JSONDecodeError as exc:
        return {"status": "failed", "error_code": "invalid_model_json", "error": f"Model output is not valid JSON: {exc.msg}"}
    if not isinstance(value, dict):
        return {"status": "failed", "error_code": "invalid_model_json", "error": "Model JSON output must be an object"}
    return {"status": "completed", "output": value}


def _chat_completions_url(profile: dict[str, Any]) -> str:
    explicit = str(profile.get("chat_completions_url") or "").strip()
    if explicit:
        return explicit
    base_url = str(profile.get("base_url") or "").strip().rstrip("/")
    if not base_url:
        raise ValueError("Model profile base_url is required")
    return base_url + "/chat/completions"


def _model_http_error(code: int) -> str:
    if code in {401, 403}:
        return "authentication_failed"
    if code == 429:
        return "rate_limited"
    if code == 402:
        return "billing_required"
    if code == 413:
        return "context_too_large"
    if code >= 500:
        return "provider_unavailable"
    return "model_http_error"


def call_openai_compatible(
    profile: dict[str, Any],
    api_key: str,
    messages: list[dict[str, Any]],
    *,
    timeout: float = 90.0,
) -> dict[str, Any]:
    started = time.monotonic()
    try:
        endpoint = _chat_completions_url(profile)
    except ValueError as exc:
        return {"status": "failed", "error_code": "invalid_model_config", "error": str(exc)}
    payload: dict[str, Any] = {
        "model": str(profile.get("model") or ""),
        "messages": messages,
        "temperature": float(profile.get("temperature", 0.1)),
    }
    if "structured_output" in set(profile.get("capabilities") or []):
        payload["response_format"] = {"type": "json_object"}
    request = urllib.request.Request(
        endpoint,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "User-Agent": "content-intake/1",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read().decode("utf-8", errors="replace")
        outer = json.loads(raw)
        if not isinstance(outer, dict):
            raise TypeError("Provider response must be a JSON object")
        choices = outer.get("choices")
        if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
            raise TypeError("Provider response choices must be a non-empty list of objects")
        message = choices[0].get("message")
        if not isinstance(message, dict) or "content" not in message:
            raise TypeError("Provider response message content is missing")
        content = message.get("content")
        parsed = parse_structured_model_content(content)
        if parsed.get("status") != "completed":
            return {**parsed, "latency_ms": int((time.monotonic() - started) * 1000)}
        return {
            "status": "completed",
            "output": parsed["output"],
            "model": outer.get("model") or profile.get("model") or "",
            "usage": outer.get("usage") or {},
            "latency_ms": int((time.monotonic() - started) * 1000),
            "response_id": outer.get("id") or "",
        }
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace") if exc.fp else str(exc)
        lowered = raw.lower()
        error_code = _model_http_error(exc.code)
        if exc.code == 400 and any(token in lowered for token in ("vision", "image input", "image_url", "multimodal")):
            error_code = "capability_unsupported"
        elif exc.code == 400 and any(token in lowered for token in ("context length", "maximum context", "too many tokens")):
            error_code = "context_too_large"
        return {
            "status": "failed",
            "error_code": error_code,
            "error": redact_model_secrets(raw or str(exc), [api_key]),
            "http_status": exc.code,
            "latency_ms": int((time.monotonic() - started) * 1000),
        }
    except urllib.error.URLError as exc:
        return {
            "status": "failed",
            "error_code": "model_network_error",
            "error": redact_model_secrets(str(exc.reason), [api_key]),
            "latency_ms": int((time.monotonic() - started) * 1000),
        }
    except (TimeoutError, json.JSONDecodeError, OSError, TypeError, AttributeError, IndexError, KeyError) as exc:
        code = "model_timeout" if isinstance(exc, TimeoutError) else "invalid_provider_response"
        return {
            "status": "failed",
            "error_code": code,
            "error": redact_model_secrets(str(exc), [api_key]),
            "latency_ms": int((time.monotonic() - started) * 1000),
        }
