#!/usr/bin/env python3
"""Small AnySearch/Tavily adapter used by content extraction.

Credentials are resolved from the process environment or a user-owned env
file. They are never printed or copied into a Skill/plugin package.
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen


PROVIDER_FIELDS = {
    "ANYSEARCH_API_KEY",
    "ANYSEARCH_BASE_URL",
    "ANYSEARCH_CLI_PATH",
    "TAVILY_API_KEY",
    "SEARCH_PRIMARY",
}


class ProviderError(RuntimeError):
    pass


def default_env_candidates() -> list[Path]:
    candidates: list[Path] = []
    configured = os.environ.get("CONTENT_INTAKE_PROVIDER_ENV", "").strip()
    if configured:
        candidates.append(Path(configured).expanduser())
    return candidates


def parse_env_file(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    try:
        if not path.is_file():
            return values
        raw_lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return values
    for raw_line in raw_lines:
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        if key not in PROVIDER_FIELDS:
            continue
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
            value = value[1:-1]
        values[key] = value
    return values


def load_provider_config(env_file: str = "") -> tuple[dict[str, str], str]:
    values: dict[str, str] = {}
    source = "environment"
    candidates = [Path(env_file).expanduser()] if env_file else default_env_candidates()
    for candidate in candidates:
        file_values = parse_env_file(candidate)
        if file_values:
            values.update(file_values)
            source = str(candidate)
            break
    for field in PROVIDER_FIELDS:
        if os.environ.get(field):
            values[field] = os.environ[field]
            source = "environment"
    return values, source


def redact_error(value: str, secrets: list[str]) -> str:
    redacted = value
    for secret in secrets:
        if secret:
            redacted = redacted.replace(secret, "[redacted]")
    return redacted[:600]


def request_json(url: str, payload: dict[str, Any], headers: dict[str, str], secrets: list[str]) -> Any:
    request = Request(
        url,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json", **headers},
        method="POST",
    )
    try:
        with urlopen(request, timeout=90) as response:
            return json.loads(response.read().decode("utf-8", errors="replace"))
    except HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")
        raise ProviderError(f"HTTP {exc.code}: {redact_error(detail, secrets)}") from exc
    except (URLError, TimeoutError, json.JSONDecodeError) as exc:
        raise ProviderError(redact_error(str(exc), secrets)) from exc


def flatten_results(payload: Any) -> list[dict[str, Any]]:
    if isinstance(payload, list):
        return [item for item in payload if isinstance(item, dict)]
    if not isinstance(payload, dict):
        return []
    for key in ("results", "data", "items", "documents"):
        value = payload.get(key)
        if isinstance(value, list):
            return [item for item in value if isinstance(item, dict)]
        if isinstance(value, dict):
            nested = flatten_results(value)
            if nested:
                return nested
    return [payload] if any(key in payload for key in ("url", "content", "raw_content", "text")) else []


def normalized_item(item: dict[str, Any], fallback_url: str = "") -> dict[str, Any]:
    return {
        "url": str(item.get("url") or item.get("link") or fallback_url),
        "title": str(item.get("title") or ""),
        "content": str(item.get("raw_content") or item.get("content") or item.get("text") or item.get("snippet") or ""),
        "published_at": str(item.get("published_date") or item.get("published_at") or item.get("date") or ""),
    }


def anysearch_mcp(tool: str, arguments: dict[str, Any], config: dict[str, str]) -> str:
    raw_base = config.get("ANYSEARCH_BASE_URL", "").strip().rstrip("/")
    api_key = config.get("ANYSEARCH_API_KEY", "").strip()
    if not api_key and not raw_base:
        raise ProviderError("AnySearch is not configured: set ANYSEARCH_API_KEY or ANYSEARCH_BASE_URL.")
    configured_base = raw_base or "https://api.anysearch.com"
    endpoint = configured_base if configured_base.endswith("/mcp") else f"{configured_base}/mcp"
    headers = {"X-Anysearch-Client": "content-intake/0.2.0"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    payload = request_json(
        endpoint,
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": tool, "arguments": arguments},
        },
        headers,
        [api_key],
    )
    if isinstance(payload, dict) and payload.get("error"):
        error = payload.get("error") or {}
        message = error.get("message") if isinstance(error, dict) else str(error)
        raise ProviderError(f"AnySearch API error: {message}")
    result = payload.get("result") if isinstance(payload, dict) else None
    content = result.get("content") if isinstance(result, dict) else None
    if isinstance(content, list):
        for item in content:
            if isinstance(item, dict) and item.get("type") == "text":
                return str(item.get("text") or "")
    if result:
        return json.dumps(result, ensure_ascii=False)
    raise ProviderError("AnySearch returned no text content.")


def parse_anysearch_search_text(value: str) -> list[dict[str, Any]]:
    stripped = value.strip()
    if not stripped:
        return []
    try:
        payload = json.loads(stripped)
    except json.JSONDecodeError:
        return [{"title": "AnySearch results", "content": stripped, "url": ""}]
    return flatten_results(payload)


def parse_anysearch_extract_text(value: str, fallback_url: str) -> list[dict[str, Any]]:
    """Unwrap structured MCP extraction output without embedding its JSON envelope."""
    stripped = value.strip()
    if not stripped:
        return []
    try:
        payload = json.loads(stripped)
    except json.JSONDecodeError:
        return [{"url": fallback_url, "title": "", "content": stripped, "published_at": ""}]
    normalized = [normalized_item(item, fallback_url) for item in flatten_results(payload)]
    return [item for item in normalized if item.get("content")]


def anysearch_extract(urls: list[str], config: dict[str, str]) -> list[dict[str, Any]]:
    output: list[dict[str, Any]] = []
    for url in urls[:10]:
        text = anysearch_mcp("extract", {"url": url}, config)
        output.extend(parse_anysearch_extract_text(text, url))
    return output


def anysearch_search(query: str, config: dict[str, str], max_results: int) -> list[dict[str, Any]]:
    text = anysearch_mcp("search", {"query": query, "max_results": min(max_results, 10)}, config)
    return [normalized_item(item) for item in parse_anysearch_search_text(text)][:max_results]


def tavily_extract(urls: list[str], config: dict[str, str]) -> list[dict[str, Any]]:
    api_key = config.get("TAVILY_API_KEY", "")
    if not api_key:
        raise ProviderError("Tavily is not configured: TAVILY_API_KEY is missing.")
    payload = request_json(
        "https://api.tavily.com/extract",
        {"api_key": api_key, "urls": urls[:10]},
        {},
        [api_key],
    )
    return [normalized_item(item) for item in flatten_results(payload)]


def tavily_search(query: str, config: dict[str, str], max_results: int) -> list[dict[str, Any]]:
    api_key = config.get("TAVILY_API_KEY", "")
    if not api_key:
        raise ProviderError("Tavily is not configured: TAVILY_API_KEY is missing.")
    payload = request_json(
        "https://api.tavily.com/search",
        {
            "api_key": api_key,
            "query": query,
            "search_depth": "advanced",
            "max_results": max_results,
            "include_answer": False,
            "include_raw_content": True,
        },
        {},
        [api_key],
    )
    return [normalized_item(item) for item in flatten_results(payload)][:max_results]


def provider_order(mode: str, config: dict[str, str]) -> list[str]:
    if mode in {"anysearch", "tavily"}:
        return [mode]
    primary = config.get("SEARCH_PRIMARY", "anysearch").strip().lower()
    return ["tavily", "anysearch"] if primary == "tavily" else ["anysearch", "tavily"]


def extract_urls(urls: list[str], mode: str = "auto", env_file: str = "") -> dict[str, Any]:
    config, config_source = load_provider_config(env_file)
    errors: list[str] = []
    if mode == "off":
        return {"status": "skipped", "provider": "none", "results": [], "errors": []}
    for provider in provider_order(mode, config):
        try:
            results = anysearch_extract(urls, config) if provider == "anysearch" else tavily_extract(urls, config)
            if results and any(item.get("content") for item in results):
                return {
                    "status": "completed",
                    "provider": provider,
                    "config_source": config_source,
                    "results": results,
                    "errors": errors,
                }
            errors.append(f"{provider}: no extracted content")
        except ProviderError as exc:
            errors.append(f"{provider}: {exc}")
    return {"status": "failed", "provider": "none", "config_source": config_source, "results": [], "errors": errors}


def search(query: str, mode: str = "auto", env_file: str = "", max_results: int = 6) -> dict[str, Any]:
    config, config_source = load_provider_config(env_file)
    errors: list[str] = []
    for provider in provider_order(mode, config):
        try:
            results = anysearch_search(query, config, max_results) if provider == "anysearch" else tavily_search(query, config, max_results)
            if results:
                return {
                    "status": "completed",
                    "provider": provider,
                    "config_source": config_source,
                    "results": results,
                    "errors": errors,
                }
            errors.append(f"{provider}: no results")
        except ProviderError as exc:
            errors.append(f"{provider}: {exc}")
    return {"status": "failed", "provider": "none", "config_source": config_source, "results": [], "errors": errors}


def doctor(env_file: str = "") -> dict[str, Any]:
    config, source = load_provider_config(env_file)
    return {
        "status": "configured" if config.get("ANYSEARCH_BASE_URL") or config.get("TAVILY_API_KEY") else "not_configured",
        "config_source": source,
        "providers": {
            "anysearch": {
                "api_key": "configured" if config.get("ANYSEARCH_API_KEY") else "missing",
                "base_url": "configured" if config.get("ANYSEARCH_BASE_URL") else "missing",
            },
            "tavily": {"api_key": "configured" if config.get("TAVILY_API_KEY") else "missing"},
        },
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Search and extract with AnySearch/Tavily without exposing credentials.")
    parser.add_argument("--env-file", default="", help="Optional provider env file. Keys are never printed.")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("doctor", help="Report provider readiness without making a network request.")
    extract = sub.add_parser("extract", help="Extract one or more URLs.")
    extract.add_argument("urls", nargs="+")
    extract.add_argument("--provider", choices=["auto", "anysearch", "tavily", "off"], default="auto")
    search_parser = sub.add_parser("search", help="Search with the configured providers.")
    search_parser.add_argument("query")
    search_parser.add_argument("--provider", choices=["auto", "anysearch", "tavily"], default="auto")
    search_parser.add_argument("--max-results", type=int, default=6)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.command == "doctor":
        result = doctor(args.env_file)
    elif args.command == "extract":
        result = extract_urls(args.urls, args.provider, args.env_file)
    else:
        result = search(args.query, args.provider, args.env_file, args.max_results)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result.get("status") not in {"failed", "not_configured"} else 1


if __name__ == "__main__":
    raise SystemExit(main())
