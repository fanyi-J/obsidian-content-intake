from pathlib import Path
import json
import os
import subprocess
import sys
import tempfile

root = Path(__file__).resolve().parents[1]
runner = root / "obsidian-plugin" / "runtime" / "extract_content.py"
provider_cli = root / "obsidian-plugin" / "runtime" / "search_providers.py"

with tempfile.TemporaryDirectory() as tmp:
    tmp_path = Path(tmp)

    # 1. Standard bilingual article capture (schema v3, provider off)
    out_article = tmp_path / "article"
    subprocess.run(
        [
            sys.executable,
            str(runner),
            (root / "examples/article.html").as_uri(),
            "--output-dir",
            str(out_article),
            "--provider",
            "off",
            "--schema-version",
            "3",
        ],
        check=True,
        stdout=subprocess.DEVNULL,
    )
    p = json.loads((out_article / "extraction.json").read_text(encoding="utf-8"))
    assert p["schema_version"] == 3, p
    assert p["status"] == "completed", p
    md = p["body_markdown"]
    assert "Notes from a Balcony Garden" in md
    assert "This is one observation, not a controlled experiment." in md
    assert "Depth of each tray" in md
    assert "先把观察与解释分开" in md
    assert "Home · Account · Shop" not in md
    assert "Site footer" not in md
    assert "body_markdown" in p and "limitations" in p

    # 2. Short/thin page must fail cleanly with explicit limitation
    short_html = tmp_path / "short.html"
    short_html.write_text(
        "<html><head><title>Short</title></head><body><p>Too short.</p></body></html>",
        encoding="utf-8",
    )
    out_short = tmp_path / "short"
    short_run = subprocess.run(
        [
            sys.executable,
            str(runner),
            short_html.as_uri(),
            "--output-dir",
            str(out_short),
            "--provider",
            "off",
            "--schema-version",
            "3",
        ],
        capture_output=True,
        text=True,
    )
    assert short_run.returncode == 1, short_run
    short_payload = json.loads((out_short / "extraction.json").read_text(encoding="utf-8"))
    assert short_payload["status"] == "failed", short_payload
    assert short_payload["limitations"], short_payload

    # 3. Unconfigured provider doctor & extract must never crash or contact remote endpoints
    clean_env = {
        k: v
        for k, v in os.environ.items()
        if k
        not in {
            "ANYSEARCH_API_KEY",
            "ANYSEARCH_BASE_URL",
            "TAVILY_API_KEY",
            "CONTENT_INTAKE_PROVIDER_ENV",
        }
    }
    doc_run = subprocess.run(
        [sys.executable, str(provider_cli), "doctor"],
        capture_output=True,
        text=True,
        env=clean_env,
    )
    doc_payload = json.loads(doc_run.stdout)
    assert doc_payload["status"] == "not_configured", doc_payload

    ext_run = subprocess.run(
        [sys.executable, str(provider_cli), "extract", "https://example.com/test", "--provider", "auto"],
        capture_output=True,
        text=True,
        env=clean_env,
    )
    ext_payload = json.loads(ext_run.stdout)
    assert ext_payload["status"] == "failed", ext_payload
    assert any("not configured" in err.lower() for err in ext_payload["errors"]), ext_payload

print("PASS: schema v3 extraction, short-page guard, and offline unconfigured provider safety")
