"""The converter is local: no hosted-provider SDKs and no API-key configuration."""

from __future__ import annotations

import ast
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PROVIDERS = ("openai", "anthropic", "google", "googleapiclient", "vertexai", "azure", "boto3", "botocore", "mistralai",
             "cohere", "litellm", "langchain", "cloudconvert", "mineru", "magic_pdf", "requests", "httpx", "aiohttp")
KEY_RE = re.compile(r"api[_-]?key|secret[_-]?key|access[_-]?token|bearer\s|sk-[A-Za-z0-9]{20}", re.I)


def sources():
    return [*ROOT.glob("*.py"), *(p for d in ("pdf_to_epub", "tests", "scripts") for p in (ROOT / d).rglob("*.py"))]


def test_no_hosted_provider_imports():
    for path in sources():
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            names = []
            if isinstance(node, ast.Import):
                names = [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom):
                names = [node.module or ""]
            elif isinstance(node, ast.Call) and node.args and isinstance(node.args[0], ast.Constant):
                func = getattr(node.func, "attr", getattr(node.func, "id", ""))
                if func in ("import_module", "__import__", "importorskip"):
                    names = [str(node.args[0].value)]
            for name in names:
                assert name.split(".")[0].lower() not in PROVIDERS, f"{path.name} imports {name}"


def test_no_api_key_configuration():
    files = [p for p in sources() if p.name != Path(__file__).name]
    files += [ROOT / n for n in ("pyproject.toml", "requirements.txt", "Cargo.toml")]
    files += [*(ROOT / "src").glob("*.rs"), *(ROOT / ".github" / "workflows").glob("*.yml")]
    for path in files:
        assert not KEY_RE.search(path.read_text(encoding="utf-8")), f"credential-shaped setting in {path.name}"
    for path in (ROOT / ".github" / "workflows").glob("*.yml"):
        assert "secrets." not in path.read_text(encoding="utf-8")
    deps = (ROOT / "pyproject.toml").read_text(encoding="utf-8").lower()
    for name in PROVIDERS:
        assert f'"{name}' not in deps


def test_only_epubcheck_download_uses_the_network():
    for path in (ROOT / "pdf_to_epub").glob("*.py"):
        if path.name != "epubcheck.py":
            assert not re.search(r"^\s*(?:import|from)\s+(?:urllib\.request|http\.client|socket)", path.read_text(encoding="utf-8"), re.M)
