"""Free-tier text generation. Pollinations is first; keyed providers join only when a key file exists."""
import json
import os
from pathlib import Path
import stat
import subprocess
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
    {"name": "nexus-local", "model": "qwen2.5-0.5b-instruct-q4_k_m", "needs_key": False},
)
LOCAL_FOLDER = "commandos/venvs/local-inference"


def local_inference(prompt, *, max_tokens=48):
    if not isinstance(prompt, str) or not 0 < len(prompt) <= 1100 or "<|" in prompt:
        raise ValueError("Local inference prompt outside the approved bounds")
    if type(max_tokens) is not int or not 1 <= max_tokens <= 80:
        raise ValueError("Local inference token budget outside the approved bounds")
    root = Path.home() / LOCAL_FOLDER
    binary = root / "llama-b13032" / "llama-completion"
    model = root / "model.gguf"
    for asset in (binary, model):
        info = asset.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o022:
            raise ValueError("Unexpected local inference artifact")
    if model.stat().st_size != 491400032:
        raise ValueError("Unexpected local model size")
    deps = root / "dependencies" / "usr/lib/aarch64-linux-gnu"
    env = {"PATH": os.defpath, "LD_LIBRARY_PATH": f"{binary.parent}:{deps}"}
    chat = f"<|im_start|>user\n{prompt}<|im_end|>\n<|im_start|>assistant\n"
    args = ["nice", "-n", "10", str(binary), "-m", str(model), "-p", chat,
            "--no-conversation", "--simple-io", "--no-warmup", "--temp", "0",
            "-t", "1", "-c", "768", "-n", str(max_tokens), "-ngl", "0"]
    try:
        result = subprocess.run(args, env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                                encoding="utf-8", timeout=12, check=True)
    except subprocess.SubprocessError as exc:
        raise ValueError("Local inference failed") from exc
    _, prefix, answer = result.stdout.partition("\nassistant\n")
    if not prefix or not answer.strip() or len(answer) > 1200:
        raise ValueError("Local inference returned an invalid response")
    return answer.split("[end of text]", 1)[0].strip()


def _local_transport(prompt, _key, _model):
    return local_inference(prompt, max_tokens=8), None


def _controlled_primary_failure(*_args):
    raise TimeoutError("owner-operated fallback rehearsal")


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
    kind = params.get("probe", "availability")
    if kind == "fallback":
        return generate(ARITHMETIC, transports={"pollinations": _controlled_primary_failure,
                                                 "nexus-local": _local_transport},
                        keys={}, quota=PersistentQuota(Path.home() / "commandos/state/ai-quota"),
                        controlled_failure=True)
    prompt = FIXED_PROBES.get(kind)
    if prompt is None:
        return empty("rejected", "unknown fixed probe")
    return generate(prompt, quota=PersistentQuota(Path.home() / "commandos/state/ai-quota"))


def empty(status, reason, provider=None, model=None, latency_ms=None, tokens=None, cost_usd=None):
    return {"status": status, "reason": reason, "text": None, "provider": provider, "model": model,
            "latency_ms": latency_ms, "tokens": tokens, "cost_usd": cost_usd}


def generate(prompt, *, transports=None, keys=None, quota=None, now=None, controlled_failure=False):
    if not isinstance(prompt, str) or prompt not in EXPECTED_OUTPUT:
        return empty("rejected", "prompt is not an approved test prompt")
    expected = EXPECTED_OUTPUT[prompt]
    now = int(time.time()) if now is None else now
    quota = quota or Quota()
    keys = keys if keys is not None else live_keys()
    transports = transports if transports is not None else {"pollinations": pollinations_transport,
                                                            "gemini": gemini_transport,
                                                            "openrouter": openrouter_transport,
                                                            "nexus-local": _local_transport}
    skipped = []
    for item in PROVIDERS:
        name = item["name"]
        key = keys.get(name)
        if key == "DENIED":
            return blocked("ai key file permissions")
        if item["needs_key"] and not key:
            skipped.append(name)
            continue
        if name not in transports:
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
                "fallback_used": bool(skipped), "provider_observations": skipped,
                "controlled_primary_failure": controlled_failure, "cost_usd": None}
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
