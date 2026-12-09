"""Where the app and `BetterComfy.exe --mcp` meet: a named pipe of this Windows account, opened with a key that lies
in this account's own app folder. Small on purpose: the --mcp side loads only this and the standard library."""
import os
import secrets

from .config import BASE

KEY_FILE = os.path.join(BASE, "mcp.key")


def pipe_name():
    """One pipe per Windows account and app folder (a second data folder, e.g. for testing, gets its own)."""
    import hashlib
    user = "".join(ch for ch in (os.environ.get("USERNAME") or "user") if ch.isalnum())[:32] or "user"
    tag = hashlib.sha256(os.path.normcase(os.path.abspath(BASE)).encode("utf-8")).hexdigest()[:10]
    return r"\\.\pipe\BetterComfy-mcp-" + user + "-" + tag


def key(create=False):
    try:
        with open(KEY_FILE, "rb") as fh:
            k = fh.read()
        if len(k) >= 32:
            return k
    except OSError:
        pass
    if not create:
        return None
    k = secrets.token_bytes(32)
    os.makedirs(BASE, exist_ok=True)
    with open(KEY_FILE, "wb") as fh:
        fh.write(k)
    return k
