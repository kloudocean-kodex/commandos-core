"""Free-tier text generation. Pollinations is first; keyed providers join only when a key file exists."""
import json
from pathlib import Path
import stat
import time
import urllib.error
import urllib.parse
import urllib.request

from adapter_credentials import blocked, credential

PROMPT = "Reply with the single word pong."
ARITHMETIC = "What is 17 plus 25? Reply with only the number."
FIXED_PROBES = {"availability": PROMPT, "arithmetic": ARITHMETIC}
EXPECTED_OUTPUT = {PROMPT: "pong", ARITHMETIC: "42"}
PROVIDERS = (
    {"name": "pollinations", "model": "openai", "needs_key": False},
    {"name": "gemini", "model": "gemini-2.0-flash", "needs_key": True},
    {"name": "openrouter", "model": "openrouter/free", "needs_key": True},
)


def describe():
    return {"name": "adapter_ai", "kind": "text-generation", "network": True,
            "chain": [item["name"] for item in PROVIDERS]}


class Quota:
    def __init__(self, limit=5, window=60):
        self.limit = limit
        self.window = window
        self.events = []

    def reserve(self, provider, now):
        self.events = [item for item in self.events if now - item[1] < self.window]
        if sum(provider == name for name, _ in self.events) >= self.limit:
            return False
        self.events.append((provider, now))
        return True


class PersistentQuota:
    """Reserve a local attempt before a request, including requests that later fail."""

    def __init__(self, work):
        self.work = work

    def reserve(self, provider, now):
        from archive_transfer import atomic_write, private_work, require_private

        names = {p["name"] for p in PROVIDERS}
        with private_work(self.work):
            path = self.work / "attempts.json"
            try:
                require_private(path, stat.S_ISREG)
                with path.open("rb") as stream:
                    raw = stream.read(16385)
                if len(raw) > 16384:
                    raise ValueError("invalid quota history")
                events = json.loads(raw)
            except FileNotFoundError:
                events = []
            if not isinstance(events, list) or any(
                    not isinstance(event, list) or len(event) != 2
                    or not isinstance(event[0], str) or event[0] not in names
                    or type(event[1]) is not int or not 0 <= event[1] <= now for event in events):
                raise ValueError("invalid quota history")
            current = [event for event in events if now - event[1] < 86400]
            matching = [stamp for name, stamp in current if name == provider]
            if len(matching) >= 30 or sum(now - stamp < 60 for stamp in matching) >= 5:
                return False
            atomic_write(path, current + [[provider, now]])
            return True


def run(params=None):
    params = params or {}
    mode = params.get("mode", "offline")
    if mode != "live":
        return empty("offline", "offline")
    prompt = FIXED_PROBES.get(params.get("probe", "availability"))
    if prompt is None:
        return empty("rejected", "unknown fixed probe")
    return generate(prompt, quota=PersistentQuota(Path.home() / "commandos/state/ai-quota"))


def empty(status, reason, provider=None, model=None, latency_ms=None, tokens=None, cost_usd=None):
    return {"status": status, "reason": reason, "text": None, "provider": provider, "model": model,
            "latency_ms": latency_ms, "tokens": tokens, "cost_usd": cost_usd}


def generate(prompt, *, transports=None, keys=None, quota=None, now=None):
    if not isinstance(prompt, str) or prompt not in EXPECTED_OUTPUT:
        return empty("rejected", "prompt is not an approved test prompt")
    expected = EXPECTED_OUTPUT[prompt]
    now = int(time.time()) if now is None else now
    quota = quota or Quota()
    keys = keys if keys is not None else live_keys()
    transports = transports if transports is not None else {"pollinations": pollinations_transport,
                                                            "gemini": gemini_transport,
                                                            "openrouter": openrouter_transport}
    skipped = []
    for item in PROVIDERS:
        name = item["name"]
        key = keys.get(name)
        if key == "DENIED":
            return blocked("ai key file permissions")
        if item["needs_key"] and not key:
            skipped.append(name)
            continue
        try:
            reserved = quota.reserve(name, now)
        except (OSError, ValueError, ImportError):
            return blocked("ai quota state unavailable")
        if not reserved:
            skipped.append(name + ":quota")
            continue
        started = time.monotonic()
        try:
            text, tokens = transports[name](prompt, key, item["model"])
        except (OSError, ValueError, KeyError, IndexError, TypeError):
            skipped.append(name + ":failed")
            continue
        if not isinstance(text, str) or text.strip() != expected:
            skipped.append(name + ":unexpected-response")
            continue
        return {"status": "ok", "reason": None, "text": expected, "provider": name,
                "model": item["model"], "latency_ms": int((time.monotonic() - started) * 1000),
                "tokens": tokens if type(tokens) is int and tokens >= 0 else None,
                "fallback_used": bool(skipped), "provider_observations": skipped, "cost_usd": None}
    if skipped and all(item["needs_key"] and not keys.get(item["name"]) for item in PROVIDERS if item["needs_key"]) and "pollinations:failed" in skipped:
        return empty("BLOCKED", "no free provider available")
    if not any(not item["needs_key"] or keys.get(item["name"]) for item in PROVIDERS):
        return empty("BLOCKED", "no free provider available")
    return empty("BLOCKED", "no free provider available")


def live_keys():
    # A key alone does not establish a zero-budget Gemini project.
    return {"pollinations": None, "gemini": None,
            "openrouter": credential("openrouter.key", "OPENROUTER_API_KEY")}


def _read(url, headers, timeout=20):
    request = urllib.request.Request(url, headers={**headers, "User-Agent": "CommandOS-Nexus/1b"})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return response.read(20000)


def pollinations_transport(prompt, _key, model):
    quoted = urllib.parse.quote(prompt, safe="")
    raw = _read(f"https://text.pollinations.ai/{quoted}?model={urllib.parse.quote(model)}", {})
    return raw.decode("utf-8", "replace"), None


def gemini_transport(prompt, key, model):
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={urllib.parse.quote(key)}"
    request = urllib.request.Request(url, data=json.dumps({"contents": [{"parts": [{"text": prompt}]}]}).encode(),
                                     headers={"Content-Type": "application/json", "User-Agent": "CommandOS-Nexus/1b"},
                                     method="POST")
    with urllib.request.urlopen(request, timeout=20) as response:
        payload = json.loads(response.read(20000).decode())
    text = payload["candidates"][0]["content"]["parts"][0]["text"]
    tokens = payload.get("usageMetadata", {}).get("totalTokenCount")
    return text, tokens if type(tokens) is int else None


def openrouter_transport(prompt, key, model):
    request = urllib.request.Request(
        "https://openrouter.ai/api/v1/chat/completions",
        data=json.dumps({"model": model, "messages": [{"role": "user", "content": prompt}]}).encode(),
        headers={"Authorization": "Bearer " + key, "Content-Type": "application/json",
                 "User-Agent": "CommandOS-Nexus/1b"},
        method="POST")
    with urllib.request.urlopen(request, timeout=20) as response:
        payload = json.loads(response.read(20000).decode())
    text = payload["choices"][0]["message"]["content"]
    tokens = payload.get("usage", {}).get("total_tokens")
    return text, tokens if type(tokens) is int else None
