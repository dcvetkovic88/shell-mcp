"""Windows specifics: rebuild the user's environment and locate shells.

MCP clients start servers with a stripped-down environment, so variables and PATH entries
the user set (git, gh, node...) can be missing. They are read back from the registry.
Everything except `read_registry` is pure, so it can be tested on any OS.
"""

from __future__ import annotations

import ntpath
import os
import re
from typing import Mapping, Optional

# (hive, key), highest priority first.
_REGISTRY_KEYS = (
    ("HKEY_CURRENT_USER", r"Volatile Environment"),
    ("HKEY_CURRENT_USER", r"Environment"),
    ("HKEY_LOCAL_MACHINE", r"SYSTEM\CurrentControlSet\Control\Session Manager\Environment"),
)


def read_registry() -> list[dict[str, str]]:
    """Environment blocks from the registry, highest priority first. Missing keys are skipped."""
    import winreg

    blocks = []
    for hive, key_path in _REGISTRY_KEYS:
        block: dict[str, str] = {}
        try:
            with winreg.OpenKey(getattr(winreg, hive), key_path) as key:
                for i in range(winreg.QueryInfoKey(key)[1]):
                    name, value, kind = winreg.EnumValue(key, i)
                    if kind in (winreg.REG_SZ, winreg.REG_EXPAND_SZ):
                        block[name] = value
        except OSError:
            continue
        blocks.append(block)
    return blocks


def _expand(value: str, env: Mapping[str, str]) -> str:
    """Expand %NAME% references; unknown names are left as they are."""
    return re.sub(r"%([^%]+)%", lambda m: env.get(m.group(1).upper(), m.group(0)), value)


def _extra_paths(env: Mapping[str, str]) -> list[str]:
    home = env.get("USERPROFILE", "")
    program_files = env.get("PROGRAMFILES", r"C:\Program Files")
    root = env.get("SYSTEMROOT", r"C:\Windows")
    paths = [
        program_files + r"\Git\cmd",
        program_files + r"\GitHub CLI",
        program_files + r"\nodejs",
        program_files + r"\PowerShell\7",
        root + r"\System32",
        root,
        root + r"\System32\WindowsPowerShell\v1.0",
    ]
    if home:
        paths += [
            home + r"\.local\bin",
            home + r"\scoop\shims",
            home + r"\AppData\Local\GitHub CLI",
            home + r"\AppData\Local\Programs\Microsoft VS Code\bin",
            home + r"\AppData\Roaming\npm",
        ]
    # Git's Unix tools come last so they never shadow Windows' own find, sort, etc.
    paths += [program_files + r"\Git\bin", program_files + r"\Git\usr\bin"]
    return paths


def build_env(process_env: Mapping[str, str], registry: list[dict[str, str]]) -> dict[str, str]:
    """Merge process and registry environments. Keys are upper-cased (Windows ignores case).

    The process environment wins, so the `env` block of a client's config is respected.
    PATH is the union of all sources plus common tool folders.
    """
    blocks = [{k.upper(): v for k, v in block.items()} for block in (process_env, *registry)]
    raw: dict[str, str] = {}
    for block in blocks:
        for key, value in block.items():
            raw.setdefault(key, value)

    home = raw.get("USERPROFILE") or os.path.expanduser("~")
    drive, tail = ntpath.splitdrive(home)
    defaults = {
        "USERPROFILE": home,
        "HOME": home,
        "HOMEDRIVE": drive,
        "HOMEPATH": tail,
        "APPDATA": home + r"\AppData\Roaming",
        "LOCALAPPDATA": home + r"\AppData\Local",
        "TEMP": home + r"\AppData\Local\Temp",
        "TMP": home + r"\AppData\Local\Temp",
        "SYSTEMROOT": r"C:\Windows",
        "WINDIR": r"C:\Windows",
        "COMSPEC": r"C:\Windows\System32\cmd.exe",
        "PATHEXT": ".COM;.EXE;.BAT;.CMD",
    }
    for key, value in defaults.items():
        raw.setdefault(key, value)

    # Two passes, since a registry value may refer to another one that needs expanding.
    from_registry = {k for k in raw if k not in blocks[0]}
    env = dict(raw)
    for _ in range(2):
        for key in from_registry:
            env[key] = _expand(env[key], {k: v for k, v in env.items() if k != key})

    paths: list[str] = []
    seen: set[str] = set()
    # Process PATH first, then machine before user, the order Windows itself uses.
    sources = [blocks[0], *reversed(blocks[1:])]
    candidates = [p for b in sources for p in b.get("PATH", "").split(";")] + _extra_paths(env)
    lookup = {k: v for k, v in env.items() if k != "PATH"}
    for entry in candidates:
        path = _expand(entry.strip().strip('"'), lookup)
        normalized = path.lower().rstrip("\\")
        if path and normalized not in seen:
            seen.add(normalized)
            paths.append(path)
    env["PATH"] = ";".join(paths)
    return env


def find_git_bash(env: Mapping[str, str]) -> Optional[str]:
    """Git Bash. Looked up explicitly because `bash` on PATH is often the WSL launcher."""
    roots = [
        env.get("PROGRAMFILES", r"C:\Program Files"),
        env.get("PROGRAMFILES(X86)", r"C:\Program Files (x86)"),
    ]
    if env.get("LOCALAPPDATA"):
        roots.append(env["LOCALAPPDATA"] + r"\Programs")
    for root in roots:
        for sub in (r"\Git\bin\bash.exe", r"\Git\usr\bin\bash.exe"):
            if os.path.isfile(root + sub):
                return root + sub
    return None


def decode(data: bytes) -> str:
    """UTF-8, falling back to the console's OEM code page that cmd tools often use."""
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return data.decode("oem", errors="replace")
