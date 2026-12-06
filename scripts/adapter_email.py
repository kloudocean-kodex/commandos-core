"""Provider-neutral mail adapter. Send is dry-run unless mode is live and the recipient is allow-listed."""
from email.message import EmailMessage
from email.utils import formatdate, make_msgid
import imaplib
import re
import smtplib
import ssl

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
    if action != "send":
        return {"status": "rejected", "reason": "unknown mail action"}
    if "sender" in params:
        return {"status": "rejected", "reason": "sender must come from owner configuration", "sent": False}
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
    if sender is not None:
        return {"status": "rejected", "reason": "sender must come from owner configuration", "sent": False}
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
    configured_sender = read_owner_file(config_dir() / f"email-{provider}-sender")
    if configured_sender is not None and not ADDRESS.fullmatch(configured_sender):
        return blocked("email sender file permissions or format")
    host, port = PROVIDERS[provider]["smtp"]
    result = {"status": "dry-run", "provider": provider, "to": target, "smtp": host, "port": port, "sent": False}
    if configured_sender is not None:
        result["sender"] = configured_sender
    if mode != "live":
        return result
    identity, _, error = _mail_credentials(provider)
    if error is not None:
        return error
    return {**result, "status": "ready", "sender": configured_sender or identity, "identity_present": True}


def _mail_credentials(provider):
    password = credential(f"email-{provider}-app-password", f"EMAIL_{provider.upper()}_APP_PASSWORD")
    identity = credential(f"email-{provider}-username", f"EMAIL_{provider.upper()}_USERNAME")
    if password == "DENIED" or identity == "DENIED":
        return None, None, blocked("email credential file permissions")
    if not password or not identity or normalize_recipient(identity) is None:
        return None, None, blocked("email username or app password file is missing")
    return identity.strip(), password, None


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
    planned = prepare_send(provider, recipient, "dry-run", subject=subject)
    if planned.get("status") != "dry-run":
        return planned
    identity, password, error = _mail_credentials(provider)
    if error is not None:
        return error
    target = planned["to"]
    sender = planned.get("sender", identity)
    host, port = PROVIDERS[provider]["smtp"]
    message = build_message(sender, target, normalize_subject(subject))
    result = {"provider": provider, "to": target, "sender": sender, "message_id": message["Message-ID"]}
    client = None
    try:
        client = (smtp_factory or smtplib.SMTP)(host, port, timeout=20)
        client.starttls(context=ssl.create_default_context())
        client.login(identity, password)
        try:
            refused = client.send_message(message, from_addr=sender, to_addrs=[target])
        except (smtplib.SMTPRecipientsRefused, smtplib.SMTPSenderRefused, smtplib.SMTPDataError):
            return {**result, "status": "failed", "reason": "smtp server rejected the message",
                    "sent": False, "delivery_state": "rejected_by_server"}
        except (OSError, smtplib.SMTPException):
            return {**result, "status": "failed", "reason": "smtp delivery outcome unknown",
                    "sent": None, "delivery_state": "unknown"}
        if refused:
            return {**result, "status": "failed", "reason": "smtp server refused the recipient",
                    "sent": False, "delivery_state": "rejected_by_server"}
        return {**result, "status": "ok", "sent": True, "delivery_state": "accepted_by_server"}
    except (OSError, smtplib.SMTPException):
        return {**result, "status": "failed", "reason": "smtp connection or login failed",
                "sent": False, "delivery_state": "not_attempted"}
    finally:
        if client is not None:
            _close_smtp(client)


def _close_smtp(client):
    try:
        client.quit()
    except (OSError, smtplib.SMTPException):
        try:
            client.close()
        except (OSError, smtplib.SMTPException):
            pass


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
    client = imaplib.IMAP4_SSL(host, port, ssl_context=ssl.create_default_context(), timeout=20)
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
