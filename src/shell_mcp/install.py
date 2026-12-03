"""`shell-mcp install`: register this server in Claude Desktop's config."""

from __future__ import annotations

import json
import os
import shutil
import sys
from pathlib import Path

PROJECT_DIR = Path(__file__).resolve().parents[2]


def config_path() -> Path:
    if os.name == "nt":
        base = os.environ.get("APPDATA") or str(Path.home() / "AppData" / "Roaming")
    elif sys.platform == "darwin":
        base = str(Path.home() / "Library" / "Application Support")
    else:
        base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base) / "Claude" / "claude_desktop_config.json"


def install(path: Path | None = None) -> str:
    path = path or config_path()
    if not (PROJECT_DIR / "pyproject.toml").is_file():
        raise SystemExit("Run install from a checkout: uv --directory <repo> run shell-mcp install")
    config: dict = {}
    if path.exists() and (text := path.read_text(encoding="utf-8-sig")).strip():
        try:
            config = json.loads(text)
        except json.JSONDecodeError as e:
            raise SystemExit(f"{path} is not valid JSON ({e}); nothing was changed.")
        if not isinstance(config, dict) or not isinstance(config.get("mcpServers", {}), dict):
            raise SystemExit(f"{path} has an unexpected structure; nothing was changed.")
        shutil.copy2(path, path.with_name(path.name + ".bak"))

    # Merge, so a customised "env" on an existing entry survives.
    entry = config.setdefault("mcpServers", {}).setdefault("shell", {})
    entry["command"] = shutil.which("uv") or "uv"
    entry["args"] = ["--directory", str(PROJECT_DIR), "run", "shell-mcp"]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(config, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return f"Added 'shell' to {path}\nRestart Claude Desktop to load it."
