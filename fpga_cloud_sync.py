"""Download admin-published examples from the GitHub repository.

The desktop app calls sync_cloud_examples() when the Examples window opens.
Failures are silent: built-in examples and previously downloaded files still work.
"""
from __future__ import annotations

import json
import os
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent
EXAMPLES_DIR = ROOT / "examples"
CACHE_FILE = EXAMPLES_DIR / ".cloud_cache.json"
INDEX_URL = os.environ.get(
    "FPGA_EXAMPLES_INDEX_URL",
    "https://raw.githubusercontent.com/USER/fpga-studio-examples/main/index.json",
)
TIMEOUT = 8


def _get(url: str) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": "FPGA-Studio"})
    with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
        return resp.read()


def sync_cloud_examples() -> list[dict]:
    """Return cloud examples that are available locally (downloading new ones)."""
    EXAMPLES_DIR.mkdir(parents=True, exist_ok=True)
    try:
        index = json.loads(_get(INDEX_URL).decode("utf-8"))
    except Exception:
        index = None
    if not index:
        try:
            index = json.loads(CACHE_FILE.read_text(encoding="utf-8"))
        except Exception:
            return []
    base = INDEX_URL.rsplit("/", 1)[0]
    result: list[dict] = []
    changed = False
    for entry in index.get("examples", []):
        if entry.get("hidden"):
            continue
        filename = entry.get("filename") or ""
        if not filename or "/" in filename or "\\" in filename or ".." in filename:
            continue
        target = EXAMPLES_DIR / filename
        if not target.is_file() and entry.get("sha256"):
            try:
                data = _get(f"{base}/examples/{filename}")
                target.write_bytes(data)
                changed = True
            except Exception:
                continue
        if not target.is_file():
            continue
        result.append({
            "filename": filename,
            "title": entry.get("title") or filename,
            "summary": entry.get("summary") or "",
            "guide": entry.get("guide") or "",
            "cloud_id": entry.get("id"),
        })
    try:
        if changed or index:
            CACHE_FILE.write_text(json.dumps(index, ensure_ascii=False), encoding="utf-8")
    except Exception:
        pass
    return result
