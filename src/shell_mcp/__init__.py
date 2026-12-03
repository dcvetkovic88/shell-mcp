"""shell-mcp: a local MCP server that runs shell commands for an LLM.

Runs over stdio, so it only ever executes on the machine that launched it.

Configuration (environment variables, all optional):
  SHELL_MCP_CWD          Default working directory (default: the user's home dir)
  SHELL_MCP_TIMEOUT      Default timeout in seconds (default: 60)
  SHELL_MCP_MAX_TIMEOUT  Upper limit a caller may request (default: 1200)
  SHELL_MCP_MAX_OUTPUT   Max characters kept per stream (default: 50000)
  SHELL_MCP_DENY         Comma-separated substrings; commands containing any are refused
"""

from __future__ import annotations

import asyncio
import os
import platform
import re
import shutil
import signal
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, Optional

from mcp.server.mcpserver import MCPServer

from . import windows

IS_WINDOWS = os.name == "nt"

DEFAULT_CWD = os.path.expanduser(os.environ.get("SHELL_MCP_CWD", "~"))
DEFAULT_TIMEOUT = float(os.environ.get("SHELL_MCP_TIMEOUT", "60"))
MAX_TIMEOUT = float(os.environ.get("SHELL_MCP_MAX_TIMEOUT", "1200"))
MAX_OUTPUT = int(os.environ.get("SHELL_MCP_MAX_OUTPUT", "50000"))
DENY = [s.strip() for s in os.environ.get("SHELL_MCP_DENY", "").split(",") if s.strip()]

ShellName = Literal["default", "bash", "zsh", "sh", "fish", "cmd", "powershell", "pwsh"]

# Tools reported by check_tools.
TOOLS = ["git", "gh", "node", "npm", "python", "python3", "uv", "docker", "code", "pwsh"]

# Values of variables with names like these are hidden when listing the whole environment.
_SECRET_NAME = re.compile(r"TOKEN|SECRET|PASS|(?<=.)PWD$|KEY|CREDENTIAL|AUTH|COOKIE|DSN|_URL$|_URI$|CONN", re.I)

mcp = MCPServer("shell")

# Working directory remembered between calls (like a terminal's `cd`).
_state = {"cwd": DEFAULT_CWD}


def _base_env() -> dict[str, str]:
    """Environment commands start with. On Windows, also what the registry defines (re-read
    on every call, so newly installed tools are found without a restart)."""
    if IS_WINDOWS:
        return windows.build_env(os.environ, windows.read_registry())
    return dict(os.environ)


def _merge_env(extra: Optional[dict[str, str]]) -> dict[str, str]:
    env = _base_env()
    for key, value in (extra or {}).items():
        env[key.upper() if IS_WINDOWS else key] = value
    return env


def _default_shell() -> str:
    if IS_WINDOWS:
        return "cmd"
    return os.path.basename(os.environ.get("SHELL", "")) or ("zsh" if sys.platform == "darwin" else "bash")


def _find_shell(shell: str, env: dict[str, str]) -> Optional[str]:
    """Path of the executable for `shell`, or None if it is not installed."""
    path = env.get("PATH")
    if shell == "cmd":
        return env.get("COMSPEC", "cmd.exe") if IS_WINDOWS else None
    if shell in ("powershell", "pwsh"):
        order = ("powershell", "pwsh") if shell == "powershell" and IS_WINDOWS else ("pwsh", "powershell")
        return next((exe for name in order if (exe := shutil.which(name, path=path))), None)
    if shell == "bash" and IS_WINDOWS and (git_bash := windows.find_git_bash(env)):
        return git_bash
    return shutil.which(shell, path=path)


def _shell_argv(shell: str, command: str, env: dict[str, str]) -> list[str]:
    """Build the argv that runs `command` in `shell` (not used for cmd, see _spawn)."""
    exe = _find_shell(shell, env)
    if not exe:
        raise ValueError(f"Shell '{shell}' is not installed or not found on PATH")
    if shell in ("powershell", "pwsh"):
        return [exe, "-NoProfile", "-NonInteractive", "-Command", command]
    # -l loads the login profile so PATH matches the user's terminal (brew, nvm, pyenv...).
    login = ["-l"] if shell in ("bash", "zsh", "sh") else []
    return [exe, *login, "-c", command]


def _available_shells() -> list[str]:
    env = _base_env()
    names = ["cmd", "powershell", "pwsh", "bash", "zsh", "sh", "fish"]
    if not IS_WINDOWS:
        names.remove("powershell")
    found = [n for n in names if _find_shell(n, env)]
    if "pwsh" in found and not shutil.which("pwsh", path=env.get("PATH")):
        found.remove("pwsh")  # only Windows PowerShell is there, as a fallback
    return found


def _decode(data: bytes) -> str:
    return windows.decode(data) if IS_WINDOWS else data.decode(errors="replace")


def _truncate(text: str) -> str:
    if len(text) <= MAX_OUTPUT:
        return text
    half = MAX_OUTPUT // 2
    dropped = len(text) - MAX_OUTPUT
    return f"{text[:half]}\n\n... [{dropped} characters truncated] ...\n\n{text[-half:]}"


def _kill_tree(proc: asyncio.subprocess.Process) -> None:
    try:
        if IS_WINDOWS:
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)], capture_output=True)
        else:
            os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError, OSError):
        pass


@dataclass
class _Result:
    exit_code: Optional[int]
    stdout: str
    stderr: str
    duration: float
    timed_out: bool


async def _spawn(
    shell: str, command: str, workdir: str, env: dict[str, str], has_stdin: bool
) -> asyncio.subprocess.Process:
    kwargs: dict = {
        "cwd": workdir,
        "env": env,
        "stdin": asyncio.subprocess.PIPE if has_stdin else asyncio.subprocess.DEVNULL,
        "stdout": asyncio.subprocess.PIPE,
        "stderr": asyncio.subprocess.PIPE,
    }
    if IS_WINDOWS:
        kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW
    else:
        kwargs["start_new_session"] = True  # own process group so timeouts kill children too

    if shell == "cmd":
        if not IS_WINDOWS:
            raise ValueError("cmd is only available on Windows")
        # cmd needs the command line verbatim; argv quoting would turn " into \".
        return await asyncio.create_subprocess_shell(command, **kwargs)
    if IS_WINDOWS and shell == "bash":
        env.setdefault("CHERE_INVOKING", "1")  # keep login bash in cwd instead of $HOME
    return await asyncio.create_subprocess_exec(*_shell_argv(shell, command, env), **kwargs)


async def _execute(
    shell: str,
    command: str,
    workdir: str,
    limit: float,
    env: dict[str, str],
    stdin: Optional[str] = None,
) -> _Result:
    started = time.monotonic()
    proc = await _spawn(shell, command, workdir, env, stdin is not None)
    out, err = bytearray(), bytearray()

    async def drain(stream: asyncio.StreamReader, buffer: bytearray) -> None:
        while chunk := await stream.read(65536):
            buffer.extend(chunk)

    async def feed() -> None:
        if stdin is None:
            return
        try:
            proc.stdin.write(stdin.encode())
            await proc.stdin.drain()
        except (BrokenPipeError, ConnectionResetError):
            pass  # the command did not read its input
        finally:
            proc.stdin.close()

    # Output goes to buffers so whatever was printed before a timeout is still returned.
    work = asyncio.gather(drain(proc.stdout, out), drain(proc.stderr, err), feed(), proc.wait())
    timed_out = False
    try:
        done, _ = await asyncio.wait([work], timeout=limit)
        if not done:
            timed_out = True
            _kill_tree(proc)
            # Bounded: a detached child may survive and keep the pipes open.
            await asyncio.wait([work], timeout=5)
    except asyncio.CancelledError:
        _kill_tree(proc)
        raise
    finally:
        if not work.done():
            work.cancel()
    if work.done() and not work.cancelled():
        work.result()  # surface unexpected errors
    return _Result(
        proc.returncode, _decode(bytes(out)), _decode(bytes(err)), time.monotonic() - started, timed_out
    )


def _resolve_cwd(cwd: Optional[str]) -> str:
    base = _state["cwd"]
    if not cwd:
        return base
    path = Path(os.path.expanduser(cwd))
    if not path.is_absolute():
        path = Path(base) / path
    return str(path.resolve())


@mcp.tool()
async def run_command(
    command: str,
    shell: ShellName = "default",
    cwd: Optional[str] = None,
    timeout: Optional[float] = None,
    env: Optional[dict[str, str]] = None,
    stdin: Optional[str] = None,
) -> str:
    """Run a command in a local shell and return its exit code, stdout and stderr.

    Args:
        command: The command line to run, e.g. "ls -la" or "dir". Pipes, &&, redirects work.
        shell: Which shell runs it. "default" is the user's login shell on macOS/Linux
            and cmd on Windows. Also: bash (Git Bash on Windows), zsh, sh, fish,
            cmd (Windows only), powershell, pwsh.
        cwd: Working directory. Relative paths resolve against the current directory
            (see get_cwd). Defaults to the current directory.
        timeout: Seconds before the command and its children are killed (default 60, max 1200
            unless the server is configured otherwise). Raise it for builds and installs.
        env: Extra environment variables merged over the server's environment.
        stdin: Text to feed to the command's standard input. Commands cannot be interactive.
    """
    for bad in DENY:
        if bad in command:
            return f"Refused: command contains the blocked pattern '{bad}' (SHELL_MCP_DENY)."

    workdir = _resolve_cwd(cwd)
    if not os.path.isdir(workdir):
        return f"Error: working directory does not exist: {workdir}"

    limit = min(timeout or DEFAULT_TIMEOUT, MAX_TIMEOUT)
    name = _default_shell() if shell == "default" else shell
    try:
        result = await _execute(name, command, workdir, limit, _merge_env(env), stdin)
    except (ValueError, OSError) as e:
        return f"Error: could not run the command: {e}"

    stdout, stderr = _truncate(result.stdout), _truncate(result.stderr)
    header = f"exit_code: {result.exit_code}"
    if result.timed_out:
        header += f" (killed after {limit:g}s timeout)"
    parts = [header, f"cwd: {workdir}", f"duration: {result.duration:.2f}s"]
    parts.append("--- stdout ---\n" + (stdout if stdout else "(empty)"))
    if stderr:
        parts.append("--- stderr ---\n" + stderr)
    return "\n".join(parts)


@mcp.tool()
def change_directory(path: str) -> str:
    """Change the working directory used by later run_command calls (like `cd`).

    Args:
        path: Absolute path, ~ path, or a path relative to the current directory.
    """
    target = _resolve_cwd(path)
    if not os.path.isdir(target):
        return f"Error: not a directory: {target}"
    _state["cwd"] = target
    return f"cwd: {target}"


@mcp.tool()
def get_cwd() -> str:
    """Return the current working directory used by run_command."""
    return _state["cwd"]


@mcp.tool()
def system_info() -> str:
    """Describe the machine: OS, architecture, user, default shell, available shells and cwd."""
    return "\n".join(
        [
            f"os: {platform.system()} {platform.release()} ({platform.platform()})",
            f"arch: {platform.machine()}",
            f"user: {os.environ.get('USER') or os.environ.get('USERNAME', '?')}",
            f"default_shell: {_default_shell()}",
            f"available_shells: {', '.join(_available_shells())}",
            f"cwd: {_state['cwd']}",
            f"default_timeout: {DEFAULT_TIMEOUT:g}s (max {MAX_TIMEOUT:g}s)",
        ]
    )


async def _command_path() -> Optional[str]:
    """PATH as commands see it: on macOS/Linux the login profile extends the server's PATH."""
    env = _base_env()
    if not IS_WINDOWS:
        try:
            result = await _execute(_default_shell(), "printenv PATH", os.path.expanduser("~"), 10, env)
            if result.exit_code == 0 and (lines := result.stdout.strip().splitlines()):
                return lines[-1]  # profiles may print text before it
        except (ValueError, OSError):
            pass
    return env.get("PATH")


@mcp.tool()
async def check_tools() -> str:
    """Report which common developer tools (git, gh, node, python...) are installed, where
    and in which version, plus the PATH commands use. Helps diagnose "command not found"."""
    path = await _command_path()

    async def check(tool: str) -> str:
        location = shutil.which(tool, path=path)
        if not location:
            return f"{tool}: not found"
        try:
            result = await _execute(
                _default_shell(), f"{tool} --version", os.path.expanduser("~"), 10, _base_env()
            )
            text = (result.stdout or result.stderr).strip().splitlines()
            version = text[0] if result.exit_code == 0 and text else "version unknown"
        except (ValueError, OSError):
            version = "version unknown"
        return f"{tool}: {version} ({location})"

    tools = await asyncio.gather(*(check(t) for t in TOOLS))
    entries = [p for p in (path or "").split(os.pathsep) if p]
    return "\n".join([*tools, "", "PATH:", *(f"  {p}" for p in entries)])


@mcp.tool()
def get_env(name: Optional[str] = None) -> str:
    """Return an environment variable that commands start with, or list all of them.

    Login profiles (.zprofile, .bash_profile) may add more inside run_command.

    Args:
        name: Variable to read. Omit to list everything; values of variables whose names
            look like secrets are hidden in the list.
    """
    env = _base_env()
    if name:
        key = name.upper() if IS_WINDOWS else name
        return f"{name}={env[key]}" if key in env else f"{name} is not set"
    return "\n".join(
        f"{k}={'(hidden)' if _SECRET_NAME.search(k) else v}" for k, v in sorted(env.items())
    )


def main() -> None:
    if sys.argv[1:] == ["install"]:
        from .install import install

        print(install())
        return
    if sys.argv[1:]:
        raise SystemExit("usage: shell-mcp [install]")
    mcp.run()  # stdio transport


if __name__ == "__main__":
    main()
