"""Connect to Claude with one button: Better Comfy adds itself (`BetterComfy.exe --mcp`) to Claude Desktop's list of
connections, and to Claude Code's when its command line tool is there. Only the "better-comfy" entry is ever written
or taken out; everything else in those files stays as it is (a backup is kept next to them before the first change)."""
import glob
import json
import os
import shutil
import subprocess
import sys

NAME = "Better-Comfy"                   # Claude shows it as "Better Comfy"
OLD_NAMES = ("better-comfy",)


def command():
    """(program, arguments) that start the Claude side of Better Comfy."""
    if getattr(sys, "frozen", False):
        return sys.executable, ["--mcp"]
    main = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "main.py")
    return sys.executable, [main, "--mcp"]


def desktop_configs():
    """Claude Desktop's settings files: the usual one, and the one of the Microsoft Store version."""
    out = []
    roaming = os.environ.get("APPDATA")
    local = os.environ.get("LOCALAPPDATA")
    if roaming and os.path.isdir(os.path.join(roaming, "Claude")):
        out.append(os.path.join(roaming, "Claude", "claude_desktop_config.json"))
    if local:
        for pkg in glob.glob(os.path.join(local, "Packages", "Claude_*")):
            d = os.path.join(pkg, "LocalCache", "Roaming", "Claude")
            if os.path.isdir(d):
                out.append(os.path.join(d, "claude_desktop_config.json"))
    return out


def _read(path):
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else None
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        return None                             # unreadable: left alone


def _write(path, data):
    if os.path.isfile(path) and not os.path.isfile(path + ".before-better-comfy"):
        shutil.copy2(path, path + ".before-better-comfy")
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2)
    os.replace(tmp, path)


def code_config():
    """Claude Code's own settings file (also used by the Code tab of Claude Desktop)."""
    return os.path.join(os.path.expanduser("~"), ".claude.json")


def _code_set(on):
    """Adds or takes out the entry in Claude Code's list of connections for all its projects. True when done."""
    path = code_config()
    data = _read(path)
    if data is None:
        return False
    servers = data.get("mcpServers")
    if not isinstance(servers, dict):
        if not on:
            return True
        servers = data["mcpServers"] = {}
    for old in OLD_NAMES:
        servers.pop(old, None)
    if on:
        prog, args = command()
        servers[NAME] = {"type": "stdio", "command": prog, "args": args, "env": {}}
    elif NAME in servers:
        del servers[NAME]
    else:
        return True
    try:
        _write(path, data)
        return True
    except OSError:
        return False


def claude_cli():
    return shutil.which("claude")


def code_line():
    """The line to paste into a terminal for Claude Code, when its tool isn't found."""
    prog, args = command()
    return f'claude mcp add --scope user {NAME} -- "{prog}" ' + " ".join(f'"{a}"' if " " in a else a for a in args)


def connect():
    """Adds it everywhere it can. Returns (places it was added to, problems)."""
    prog, args = command()
    done, bad = [], []
    for path in desktop_configs():
        data = _read(path)
        if data is None:
            bad.append("Claude Desktop's settings file couldn't be read, so it was left alone.")
            continue
        servers = data.setdefault("mcpServers", {})
        if not isinstance(servers, dict):
            bad.append("Claude Desktop's settings file looks unusual, so it was left alone.")
            continue
        for old in OLD_NAMES:
            servers.pop(old, None)
        servers[NAME] = {"command": prog, "args": args}
        try:
            _write(path, data)
            done.append("Claude Desktop")
        except OSError:
            bad.append("Claude Desktop's settings file couldn't be written.")
    # Claude Code (and the Code tab): straight into its settings file, so no command line tool is needed
    if _code_set(True):
        done.append("Claude Code")
    else:
        bad.append("Claude Code's settings file couldn't be read or written, so it was left alone.")
    return sorted(set(done)), bad


def disconnect():
    for path in desktop_configs():
        data = _read(path)
        if data and isinstance(data.get("mcpServers"), dict) and \
                any(n in data["mcpServers"] for n in (NAME,) + OLD_NAMES):
            for n in (NAME,) + OLD_NAMES:
                data["mcpServers"].pop(n, None)
            try:
                _write(path, data)
            except OSError:
                pass
    _code_set(False)


def connected():
    """Whether Claude Code and every Claude Desktop found know it (only half: Connect adds the rest)."""
    if NAME not in ((_read(code_config()) or {}).get("mcpServers") or {}):
        return False
    return all(NAME in ((_read(p) or {}).get("mcpServers") or {}) for p in desktop_configs())


def renew():
    """At start: an entry under an old name (or pointing at a program that moved) is written anew."""
    prog, args = command()
    stale = False
    for path in [code_config()] + desktop_configs():
        servers = (_read(path) or {}).get("mcpServers") or {}
        if any(n in servers for n in OLD_NAMES):
            stale = True
        e = servers.get(NAME)
        if isinstance(e, dict) and (e.get("command") != prog or e.get("args") != args):
            stale = True
    if stale:
        connect()
