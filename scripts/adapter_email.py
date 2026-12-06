"""Provider-neutral mail adapter. Send is dry-run unless mode is live and the recipient is allow-listed."""
from email.message import EmailMessage
from email.utils import formatdate, make_msgid
import imaplib
import hashlib
import json
import re
import smtplib
import ssl
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import HTTPRedirectHandler, Request, build_opener

from adapter_credentials import blocked, config_dir, credential, read_owner_file

PROVIDERS = {
    "gmail": {"imap": ("imap.gmail.com", 993), "smtp": ("smtp.gmail.com", 587)},
    "zoho": {"imap": ("imap.zoho.com", 993), "smtp": ("smtp.zoho.com", 587)},
    "icloud": {"imap": ("imap.mail.me.com", 993), "smtp": ("smtp.mail.me.com", 587)},
}
ADDRESS = re.compile(r"[A-Za-z0-9._%+-]{1,64}@[A-Za-z0-9.-]{1,255}")
HEADER_NAMES = ("from", "subject", "date")
ZOHO_ACCOUNTS = "https://mail.zoho.in/api/accounts"
ZOHO_TOKEN = "https://accounts.zoho.in/oauth/v2/token"
ZOHO_OAUTH_ACTIONS = ("oauth-read", "oauth-senders", "oauth-send")


def describe():
    return {"name": "adapter_email", "kind": "imap-smtp", "network": True, "default": "dry-run"}


def run(params=None):
    params = params or {}
    provider = params.get("provider", "gmail")
    mode = params.get("mode", "dry-run")
    action = params.get("action", "send")
    if provider not in PROVIDERS:
        return {"status": "rejected", "reason": "unknown mail provider"}
    if action in ZOHO_OAUTH_ACTIONS and provider == "zoho":
        if action == "oauth-read":
            return zoho_oauth_read(mode, mailbox=params.get("mailbox"))
        return zoho_sender_action(mode, action, mailbox=params.get("mailbox"),
                                  sender=params.get("from_email"), recipient=params.get("to"))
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


def build_message(sender, recipient, subject, body="CommandOS phase 1B mail check."):
    message = EmailMessage()
    message["From"] = sender
    message["To"] = recipient
    message["Subject"] = subject
    message["Date"] = formatdate(usegmt=True)
    domain = sender.split("@", 1)[1]
    message["Message-ID"] = make_msgid(domain=domain)
    message.set_content(body)
    return message


def send_live(provider, recipient, subject="CommandOS phase 1B", smtp_factory=None,
              *, body="CommandOS phase 1B mail check."):
    planned = prepare_send(provider, recipient, "dry-run", subject=subject)
    if planned.get("status") != "dry-run":
        return planned
    identity, password, error = _mail_credentials(provider)
    if error is not None:
        return error
    target = planned["to"]
    sender = planned.get("sender", identity)
    host, port = PROVIDERS[provider]["smtp"]
    message = build_message(sender, target, normalize_subject(subject), body)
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


class _ZohoNoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _zoho_json(url, *, form=None, token=None, message=None):
    data = urlencode(form).encode("ascii") if form is not None else None
    headers = {"Accept": "application/json"}
    if message is not None:
        data = json.dumps(message).encode("utf-8")
        headers["Content-Type"] = "application/json"
    request = Request(url, data=data, headers=headers)
    if token is not None:
        request.add_unredirected_header("Authorization", "Zoho-oauthtoken " + token)
    with build_opener(_ZohoNoRedirect()).open(request, timeout=12) as response:
        raw = response.read(1024 * 1024 + 1)
    if len(raw) > 1024 * 1024:
        raise ValueError("Zoho reply exceeds the bounded read")
    result = json.loads(raw)
    if not isinstance(result, dict):
        raise ValueError("Invalid Zoho reply")
    return result


def _zoho_rows(reply):
    status, rows = reply.get("status"), reply.get("data")
    if not isinstance(status, dict) or status.get("code") != 200 or not isinstance(rows, list):
        raise ValueError("Invalid Zoho Mail result")
    if any(not isinstance(row, dict) for row in rows):
        raise ValueError("Invalid Zoho Mail result")
    return rows


def _zoho_id(rows, field):
    if len(rows) != 1:
        raise ValueError("Zoho mailbox or folder could not be bound")
    value = rows[0].get(field)
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{1,25}", value):
        raise ValueError("Invalid Zoho identifier")
    return value


def _zoho_session(request, mailbox):
    config = config_dir()
    owner = normalize_recipient(mailbox)
    if mailbox is None:
        raw = read_owner_file(config / "email-zoho-oauth.json")
        owner = normalize_recipient(read_owner_file(config / "email-zoho-username"))
        grant = json.loads(raw) if raw and raw != "DENIED" else None
    else:
        if owner is None:
            raise ValueError("Invalid Zoho mailbox")
        directory = config / "zoho-mail"
        name = hashlib.sha256(owner.encode()).hexdigest()
        raw = read_owner_file(directory / f"{name}.json")
        client = read_owner_file(directory / "client.json")
        if not raw or raw == "DENIED" or not client or client == "DENIED":
            raise FileNotFoundError("Zoho mailbox grant is unavailable")
        saved = json.loads(raw)
        if not isinstance(saved, dict) or saved.keys() != {"mailbox", "refresh_token"} or saved["mailbox"] != owner:
            raise ValueError("Invalid Zoho mailbox binding")
        app = json.loads(client)
        if not isinstance(app, dict) or app.keys() != {"client_id", "client_secret"}:
            raise ValueError("Invalid Zoho OAuth client")
        grant = {**app, "refresh_token": saved["refresh_token"]}
    if not owner or grant is None:
        raise FileNotFoundError("Zoho mailbox grant is unavailable")
    if not isinstance(grant, dict) or grant.keys() != {"client_id", "client_secret", "refresh_token"} or any(
            not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9._~-]{8,1024}", value)
            for value in grant.values()):
        raise ValueError("Invalid Zoho OAuth grant")
    refresh = request(ZOHO_TOKEN, form={**grant, "grant_type": "refresh_token"})
    token = refresh.get("access_token")
    if not isinstance(token, str) or not re.fullmatch(r"[A-Za-z0-9._~-]{8,2048}", token):
        raise PermissionError("Zoho OAuth refresh refused")
    accounts = _zoho_rows(request(ZOHO_ACCOUNTS, token=token))
    account = _zoho_id([row for row in accounts if normalize_recipient(row.get("primaryEmailAddress")) == owner],
                       "accountId")
    return owner, f"{ZOHO_ACCOUNTS}/{account}", token


def zoho_oauth_read(mode, request=None, *, mailbox=None):
    evidence = {"provider": "zoho", "transport": "oauth-rest-india", "read_only": True}
    if mode != "live":
        return {**evidence, "status": "dry-run", "message_limit": 1}
    request = request or _zoho_json
    try:
        _, path, token = _zoho_session(request, mailbox)
        folders = _zoho_rows(request(f"{path}/folders", token=token))
        inbox = _zoho_id([r for r in folders if isinstance(r.get("folderName"), str)
                          and r["folderName"].casefold() == "inbox"], "folderId")
        query = urlencode({"folderId": inbox, "start": 1, "limit": 1})
        messages = _zoho_rows(request(f"{path}/messages/view?{query}", token=token))
        if len(messages) > 1:
            raise ValueError("Zoho did not honor the message limit")
    except FileNotFoundError:
        return {**evidence, **blocked("owner-only Zoho OAuth grant and mailbox are required")}
    except HTTPError as exc:
        return {**evidence, "status": "failed", "reason": "Zoho provider refused the read", "http_status": exc.code}
    except (OSError, ValueError, TypeError, AttributeError):
        return {**evidence, "status": "failed", "reason": "Zoho OAuth scope or response could not be verified"}
    return {**evidence, "status": "ok", "mailbox_matches": True, "inbox_found": True,
            "message_metadata_count": len(messages)}


def zoho_sender_action(mode, action, *, mailbox=None, sender=None, recipient=None,
                       request=None, body="CommandOS Zoho sender check."):
    """Resolve a selected Zoho From address and restrict the current send to the owner inbox."""
    request = request or _zoho_json
    evidence = {"provider": "zoho", "transport": "oauth-rest-india"}
    if action == "oauth-send":
        sender = normalize_recipient(sender)
        recipient = normalize_recipient(recipient)
        if sender is None or recipient is None or recipient != allow_list():
            return {**evidence, "status": "rejected", "reason": "valid sender and owner recipient are required"}
    try:
        owner, path, token = _zoho_session(request, mailbox)
        details = request(path, token=token)
        status = details.get("status")
        rows = details.get("data")
        account = rows[0] if isinstance(rows, list) and len(rows) == 1 else rows
        if not isinstance(status, dict) or status.get("code") != 200 or not isinstance(account, dict):
            raise ValueError("Invalid Zoho account details")
        if normalize_recipient(account.get("primaryEmailAddress")) != owner:
            raise ValueError("Invalid Zoho account binding")
        senders = {normalize_recipient(row.get("fromAddress")) for row in account.get("sendMailDetails", [])
                   if isinstance(row, dict) and row.get("status") is True} - {None}
        if action == "oauth-senders":
            return {**evidence, "status": "ok", "mailbox": owner, "senders": sorted(senders)}
        if sender not in senders:
            return {**evidence, "status": "rejected", "reason": "Zoho did not enable this sender on the chosen mailbox"}
        evidence.update(sender=sender, to=recipient)
        if mode != "live":
            return {**evidence, "status": "dry-run", "sent": False}
        response = request(path + "/messages", token=token, message={"fromAddress": sender, "toAddress": recipient,
                           "subject": "CommandOS Layer 1 operational report", "content": body, "mailFormat": "plaintext"})
        if response.get("status", {}).get("code") != 200:
            return {**evidence, "status": "failed", "reason": "Zoho did not confirm message acceptance"}
        return {**evidence, "status": "ok", "sent": True, "delivery_state": "accepted_by_server"}
    except FileNotFoundError:
        return {**evidence, **blocked("owner-only Zoho OAuth grant and mailbox are required")}
    except (OSError, ValueError, TypeError, AttributeError):
        return {**evidence, "status": "failed", "reason": "Zoho authorization or provider response could not be verified"}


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
