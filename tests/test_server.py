import asyncio
import json
import os
import sys
import time

import pytest

import shell_mcp
from shell_mcp.install import install

WIN = os.name == "nt"


def run(command, **kw):
    return asyncio.run(shell_mcp.run_command(command, **kw))


def test_default_shell():
    out = run("echo hello && echo world")
    assert "exit_code: 0" in out and "hello" in out and "world" in out


def test_exit_code():
    assert "exit_code: 3" in run("exit 3")


def test_quotes_and_pipe(tmp_path):
    (tmp_path / "a b.txt").write_text("needle\n")
    cmd = 'type "a b.txt" | findstr "needle"' if WIN else 'cat "a b.txt" | grep "needle"'
    assert "needle" in run(cmd, cwd=str(tmp_path))


def test_bash_keeps_cwd(tmp_path):
    (tmp_path / "marker").write_text("")
    out = run('echo "x y"; ls', shell="bash", cwd=str(tmp_path))
    assert "x y" in out and "marker" in out


@pytest.mark.skipif(not WIN, reason="Windows only")
@pytest.mark.parametrize("shell", ["powershell", "pwsh"])
def test_powershell(shell):
    assert "a b" in run('Write-Output "a b"', shell=shell)


@pytest.mark.skipif(not WIN, reason="Windows only")
def test_registry_is_readable():
    assert any("Path" in b or "PATH" in b for b in shell_mcp.windows.read_registry())


@pytest.mark.skipif(WIN, reason="not on Windows")
def test_cmd_unavailable():
    assert run("dir", shell="cmd").startswith("Error")


def test_timeout_kills_children_and_keeps_output():
    code = "import time; print('partial', flush=True); time.sleep(60)"
    started = time.monotonic()
    out = run(f'"{sys.executable}" -c "{code}"', timeout=5)
    assert "killed after" in out and "partial" in out
    assert time.monotonic() - started < 20


def test_stdin():
    cmd = f'"{sys.executable}" -c "import sys; print(sys.stdin.read().upper())"'
    assert "SHOUT" in run(cmd, stdin="shout")


def test_unread_stdin_is_not_an_error():
    assert "exit_code: 0" in run("exit 0", stdin="x" * 5_000_000)


def test_env_argument():
    assert "val42" in run("echo %Foo_x%" if WIN else "echo $Foo_x", env={"Foo_x": "val42"})


def test_deny(monkeypatch):
    monkeypatch.setattr(shell_mcp, "DENY", ["forbidden"])
    assert run("echo forbidden").startswith("Refused")


def test_missing_cwd():
    assert run("echo x", cwd="/does/not/exist").startswith("Error")


def test_get_env(monkeypatch):
    monkeypatch.setenv("MY_API_TOKEN", "hunter2")
    assert shell_mcp.get_env("MY_API_TOKEN") == "MY_API_TOKEN=hunter2"
    listing = shell_mcp.get_env()
    assert "hunter2" not in listing and "MY_API_TOKEN=(hidden)" in listing


def test_check_tools():
    out = asyncio.run(shell_mcp.check_tools())
    assert "git: git version" in out and "PATH:" in out


def test_install_merges_and_backs_up(tmp_path):
    path = tmp_path / "Claude" / "config.json"
    path.parent.mkdir()
    old = {"theme": "x", "mcpServers": {"other": {}, "shell": {"env": {"A": "1"}}}}
    path.write_text(json.dumps(old))
    install(path)
    new = json.loads(path.read_text())
    assert new["theme"] == "x" and "other" in new["mcpServers"]
    assert new["mcpServers"]["shell"]["env"] == {"A": "1"}
    assert new["mcpServers"]["shell"]["args"][-1] == "shell-mcp"
    assert json.loads((path.parent / "config.json.bak").read_text()) == old


def test_install_refuses_broken_json(tmp_path):
    path = tmp_path / "c.json"
    path.write_text("{oops")
    with pytest.raises(SystemExit):
        install(path)
    assert path.read_text() == "{oops"


def test_over_stdio():
    """Start the real server and talk MCP to it."""
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    async def go():
        params = StdioServerParameters(command=sys.executable, args=["-m", "shell_mcp"])
        async with stdio_client(params) as (r, w), ClientSession(r, w) as session:
            await session.initialize()
            names = {t.name for t in (await session.list_tools()).tools}
            result = await session.call_tool("run_command", {"command": "echo hi"})
            return names, result.content[0].text

    names, text = asyncio.run(go())
    assert names == {
        "run_command", "change_directory", "get_cwd", "system_info", "check_tools", "get_env",
    }
    assert "hi" in text
