"""Read owner-only adapter credentials. Never include the secret in an error."""
import os
from pathlib import Path
import stat


def config_dir():
    override = os.environ.get("COMMANDOS_CONFIG", "").strip()
    if override:
        return Path(override)
    return Path.home() / "commandos" / "config"


def blocked(reason):
    return {"status": "BLOCKED", "reason": reason}


def read_owner_file(path):
    """Return the file text, None when missing, or 'DENIED' when not owner-only."""
    path = Path(path)
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    except OSError:
        return "DENIED"
    if path.is_symlink() or not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        return "DENIED"
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return "DENIED"
    if "\x00" in text or len(text) > 4096:
        return "DENIED"
    stripped = text.strip()
    if not stripped or any(ord(ch) < 32 for ch in stripped):
        return "DENIED"
    return stripped


def credential(filename, env_var):
    found = read_owner_file(config_dir() / filename)
    if found == "DENIED":
        return "DENIED"
    if found:
        return found
    env = os.environ.get(env_var, "")
    stripped = env.strip()
    if not stripped or any(ord(ch) < 32 for ch in stripped) or len(stripped) > 4096:
        return None
    return stripped
