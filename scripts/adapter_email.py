"""Provider-neutral mail adapter. Send is dry-run unless mode is live and the recipient is allow-listed."""
from email.message import EmailMessage
from email.utils import formatdate, make_msgid
import imaplib
import re
import smtplib

from adapter_credentials import blocked, config_dir, credential, read_owner_file

PROVIDERS = {
    "gmail": {"imap": ("imap.gmail.com", 993), "smtp": ("smtp.gmail.com", 587)},
    "zoho": {"imap": ("imap.zoho.com", 993), "smtp": ("smtp.zoho.com", 587)},
    "icloud": {"imap": ("imap.mail.me.com", 993), "smtp": ("smtp.mail.me.com", 587)},
}
ADDRESS = re.compile(r"[A-Za-z0-9._%+-]{1,64}@[A-Za-z0-9.-]{1,255}")
HEADER_NAMES = ("from", "subject", "date")


def describe():
    return {"name": "adapter_email", "kind": "imap-smtp", "network": True, "default": "dry-run"}


def run(params=None):
    params = params or {}
    provider = params.get("provider", "gmail")
    mode = params.get("mode", "dry-run")
    action = params.get("action", "send")
    if provider not in PROVIDERS:
        return {"status": "rejected", "reason": "unknown mail provider"}
    if action == "headers":
        return read_latest(provider, mode)
    recipient = params.get("to")
    if mode == "live":
        return send_live(provider, recipient, "CommandOS phase 1B")
    return prepare_send(provider, recipient, mode)


def allow_list():
    found = read_owner_file(config_dir() / "email-allowlist")
    if found == "DENIED":
        return "DENIED"
    if not found:
        return None
    if any(ch in found for ch in "\r\n,;") or not ADDRESS.fullmatch(found):
        return "DENIED"
    return found.casefold()


def normalize_recipient(value):
    """One address only. None, lists, extra addresses, and header injection do not match."""
    if value is None or isinstance(value, (list, tuple, set, dict)):
        return None
    if not isinstance(value, str) or any(ch in value for ch in "\r\n\x00,;"):
        return None
    if any(ch.isspace() and ch != " " for ch in value):
        return None
    cleaned = value.strip()
    if not cleaned or any(ch.isspace() for ch in cleaned) or not ADDRESS.fullmatch(cleaned):
        return None
    return cleaned.casefold()


def normalize_subject(value):
    if not isinstance(value, str) or any(ch in value for ch in "\r\n\x00"):
        return None
    cleaned = " ".join(value.split())
    if not cleaned or len(cleaned) > 200:
        return None
    return cleaned


def prepare_send(provider, recipient, mode, sender=None, subject="CommandOS phase 1B"):
    if provider not in PROVIDERS:
        return {"status": "rejected", "reason": "unknown mail provider"}
    allowed = allow_list()
    if allowed == "DENIED":
        return blocked("email allow-list permissions or format")
    if not allowed:
        return blocked("email allow-list file is missing")
    target = normalize_recipient(recipient)
    if target is None or target != allowed:
        return {"status": "rejected", "reason": "recipient is not allow-listed", "sent": False}
    if normalize_subject(subject) is None:
        return {"status": "rejected", "reason": "subject is not allowed", "sent": False}
    host, port = PROVIDERS[provider]["smtp"]
    result = {"status": "dry-run", "provider": provider, "to": target, "smtp": host, "port": port, "sent": False}
    if mode != "live":
        return result
    password = credential(f"email-{provider}-app-password", f"EMAIL_{provider.upper()}_APP_PASSWORD")
    identity = sender or credential(f"email-{provider}-username", f"EMAIL_{provider.upper()}_USERNAME")
    if password == "DENIED" or identity == "DENIED":
        return blocked("email credential file permissions")
    if not password or not identity or normalize_recipient(identity) is None:
        return blocked("email app password file is missing")
    return {**result, "status": "ready", "identity_present": True}


def build_message(sender, recipient, subject):
    message = EmailMessage()
    message["From"] = sender
    message["To"] = recipient
    message["Subject"] = subject
    message["Date"] = formatdate(usegmt=True)
    domain = sender.split("@", 1)[1]
    message["Message-ID"] = make_msgid(domain=domain)
    message.set_content("CommandOS phase 1B mail check.")
    return message


def send_live(provider, recipient, subject="CommandOS phase 1B", smtp_factory=None):
    planned = prepare_send(provider, recipient, "live", subject=subject)
    if planned.get("status") != "ready":
        return planned
    identity = credential(f"email-{provider}-username", f"EMAIL_{provider.upper()}_USERNAME")
    password = credential(f"email-{provider}-app-password", f"EMAIL_{provider.upper()}_APP_PASSWORD")
    target = planned["to"]
    host, port = PROVIDERS[provider]["smtp"]
    message = build_message(identity, target, normalize_subject(subject))
    try:
        client = (smtp_factory or smtplib.SMTP)(host, port, timeout=20)
        try:
            client.starttls()
            client.login(identity, password)
            client.send_message(message)
        finally:
            client.quit()
    except (OSError, smtplib.SMTPException):
        return {"status": "failed", "reason": "smtp send failed", "sent": False}
    return {"status": "ok", "provider": provider, "to": target, "sent": True}


def parse_headers(raw):
    if not isinstance(raw, (bytes, str)):
        return blocked("mail headers unavailable")
    text = raw.decode("utf-8", "replace") if isinstance(raw, bytes) else raw
    found = {}
    for line in text.splitlines():
        if ":" not in line or line[:1].isspace():
            continue
        name, value = line.split(":", 1)
        key = name.strip().lower()
        if key in HEADER_NAMES and key not in found:
            found[key] = " ".join(value.split())[:200]
    if not found:
        return {"status": "failed", "reason": "no headers"}
    return {"status": "ok", "headers": found}


def read_latest(provider, mode, fetch=None):
    if provider not in PROVIDERS:
        return {"status": "rejected", "reason": "unknown mail provider"}
    host, port = PROVIDERS[provider]["imap"]
    if mode != "live" and fetch is None:
        return {"status": "dry-run", "provider": provider, "imap": host, "port": port, "headers_only": True}
    password = credential(f"email-{provider}-app-password", f"EMAIL_{provider.upper()}_APP_PASSWORD")
    identity = credential(f"email-{provider}-username", f"EMAIL_{provider.upper()}_USERNAME")
    if fetch is None and (password == "DENIED" or identity == "DENIED"):
        return blocked("email credential file permissions")
    if fetch is None and (not password or not identity):
        return blocked("email app password file is missing")
    if fetch is None:
        fetch = lambda: imap_fetch(provider, identity, password)
    try:
        raw = fetch()
    except (OSError, imaplib.IMAP4.error):
        return {"status": "failed", "reason": "imap read failed"}
    parsed = parse_headers(raw)
    parsed["provider"] = provider
    parsed["headers_only"] = True
    return parsed


def imap_fetch(provider, identity, password):
    host, port = PROVIDERS[provider]["imap"]
    client = imaplib.IMAP4_SSL(host, port, timeout=20)
    try:
        client.login(identity, password)
        client.select("INBOX", readonly=True)
        status, data = client.search(None, "ALL")
        if status != "OK" or not data or not data[0]:
            return b""
        latest = data[0].split()[-1]
        status, fetched = client.fetch(latest, "(BODY.PEEK[HEADER.FIELDS (FROM SUBJECT DATE)])")
        if status != "OK":
            return b""
        for part in fetched:
            if isinstance(part, tuple) and len(part) > 1:
                return part[1]
        return b""
    finally:
        try:
            client.logout()
        except imaplib.IMAP4.error:
            pass
