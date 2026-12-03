"""Windows environment logic; runs on every OS."""

from shell_mcp import windows


def test_env_merging():
    env = windows.build_env(
        {"Path": r"C:\Base", "FOO": "client"},
        [
            {"USERNAME": "me", "USERPROFILE": r"C:\Users\me"},
            {"FOO": "user", "Path": r"%USERPROFILE%\tools;C:\base" + "\\", "Cache": r"%USERPROFILE%\c"},
            {"USERNAME": "SYSTEM", "Path": r"C:\Machine"},
        ],
    )
    assert env["FOO"] == "client"  # process beats registry
    assert env["USERNAME"] == "me"  # user beats machine
    assert env["CACHE"] == r"C:\Users\me\c"
    assert env["HOMEDRIVE"] == "C:" and env["HOMEPATH"] == r"\Users\me"
    paths = env["PATH"].split(";")
    assert paths[:3] == [r"C:\Base", r"C:\Machine", r"C:\Users\me\tools"]
    assert sum(p.lower().rstrip("\\") == r"c:\base" for p in paths) == 1
    assert r"C:\Program Files\GitHub CLI" in paths


def test_unknown_reference_is_kept():
    assert windows._expand("%NOPE%", {}) == "%NOPE%"


def test_git_bash_found(monkeypatch):
    wanted = r"C:\Program Files\Git\bin\bash.exe"
    monkeypatch.setattr(windows.os.path, "isfile", lambda p: p == wanted)
    assert windows.find_git_bash({}) == wanted
