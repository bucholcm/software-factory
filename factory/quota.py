"""Read-only subscription meters and scheduling policy for model stages."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
import json
from http.client import HTTPException
import os
from pathlib import Path
import stat
import re
import select
import subprocess
import time
from urllib.request import HTTPRedirectHandler, Request, build_opener

FIVE_HOURS = 5 * 60 * 60
RESERVE_PERCENT = 90
POLL_SECONDS = 60
BLOCKER = "provider_quota_wait"


def provider_for(config, job):
    stage = job["stage"]
    if stage not in {"implementing", "fixing", "reviewing"}:
        return None
    review = stage == "reviewing"
    runtime = config.get("review_runtime", job["runtime"]) if review else job["runtime"]
    if runtime == "codex":
        return runtime
    if runtime == "opencode":
        model = (config.get("opencode_review_model") if review else None) or config.get("opencode_model")
        if isinstance(model, str) and model.startswith("opencode-go/"):
            return "opencode-go"
    return None


def _reset(value):
    if isinstance(value, str) and len(value) <= 64:
        try:
            stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
            value = stamp.timestamp() if stamp.tzinfo else None
        except (ValueError, OverflowError, OSError):
            return None
    return value if type(value) in (float, int) and 0 < value < 10**12 else None


def _meter(percent, reset, short, limited=False):
    if type(percent) not in (int, float) or not 0 <= percent <= 100:
        return None
    return {"used_percent": percent, "resets_at": _reset(reset), "five_hour": short,
            "limited": limited or percent >= 100}


def codex_meters(result):
    by_id = result.get("rateLimitsByLimitId") or {}
    limits = by_id.get("codex") if isinstance(by_id, dict) else None
    limits = limits or result.get("rateLimits")
    if not isinstance(limits, dict) or limits.get("limitId") not in (None, "codex"):
        return {}
    meters = {}
    for name in ("primary", "secondary"):
        window = limits.get(name)
        if isinstance(window, dict):
            meter = _meter(window.get("usedPercent"), window.get("resetsAt"),
                           window.get("windowDurationMins") == 300)
            if meter is not None:
                meters[name] = meter
    return meters


def go_meters(result):
    usage = result.get("usage")
    if not isinstance(usage, dict):
        return {}
    meters = {}
    for name in ("rolling", "weekly", "monthly"):
        window = usage.get(name)
        if isinstance(window, dict) and window.get("status") in ("ok", "rate-limited"):
            meter = _meter(window.get("percent"), window.get("resetsAt"), name == "rolling",
                           window["status"] == "rate-limited")
            if meter is not None:
                meters[name] = meter
    return meters


def _codex_probe(executable):
    child = subprocess.Popen([executable, "app-server"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                             stderr=subprocess.DEVNULL, bufsize=0)
    try:
        deadline = time.monotonic() + 8
        pending = bytearray()

        def send(message):
            child.stdin.write(json.dumps(message).encode() + b"\n")

        def response(request_id):
            while time.monotonic() < deadline:
                if b"\n" in pending:
                    line, _, rest = pending.partition(b"\n")
                    pending[:] = rest
                    event = json.loads(line)
                    if isinstance(event, dict) and event.get("id") == request_id:
                        result = event.get("result")
                        return result if isinstance(result, dict) else {}
                    continue
                remaining = max(0, deadline - time.monotonic())
                if not select.select([child.stdout], [], [], remaining)[0]:
                    break
                chunk = os.read(child.stdout.fileno(), 8192)
                if not chunk or len(pending) + len(chunk) > 1024 * 1024:
                    break
                pending.extend(chunk)
            return {}

        send({"id": 0, "method": "initialize",
              "params": {"clientInfo": {"name": "software_factory", "version": "1"}}})
        if not response(0):
            return {}
        send({"method": "initialized"})
        send({"id": 1, "method": "account/rateLimits/read"})
        return codex_meters(response(1))
    finally:
        if child.poll() is None:
            child.kill()
        child.wait()
        child.stdin.close()
        child.stdout.close()


def _go_cli_probe(executable, cwd=None):
    response = subprocess.run([executable, "api", "get", "/api/experimental/usage/limits"],
                              cwd=cwd, capture_output=True, timeout=8)
    if response.returncode or len(response.stdout) > 65536:
        return {}
    envelope = json.loads(response.stdout)
    data = envelope.get("data") if isinstance(envelope, dict) else None
    go = data.get("go") if isinstance(data, dict) else None
    meters = {}
    if isinstance(go, dict):
        for name in ("rolling", "weekly", "monthly"):
            window = go.get(name)
            if isinstance(window, dict) and type(window.get("limited")) is bool:
                milliseconds = window.get("resetsAt")
                reset = milliseconds / 1000 if type(milliseconds) in (float, int) else None
                meter = _meter(window.get("percent"), reset, name == "rolling", window["limited"])
                if meter is not None:
                    meters[name] = meter
    return meters


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def _go_probe(config):
    key = os.environ.get("OPENCODE_GO_API_KEY")
    if not key and config.get("opencode_go_usage_key_file"):
        path = Path(config["opencode_go_usage_key_file"]).expanduser()
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(descriptor, encoding="utf-8") as file:
            metadata = os.fstat(file.fileno())
            if stat.S_ISREG(metadata.st_mode) and metadata.st_uid == os.getuid() and not metadata.st_mode & 0o077:
                key = file.read(4097).strip()
    if not key or len(key) > 4096 or not key.isascii() or any(char.isspace() for char in key):
        return {}
    request = Request("https://opencode.ai/inference/go/v1/usage",
                      headers={"Authorization": "Bearer " + key, "Accept": "application/json"})
    with build_opener(_NoRedirect).open(request, timeout=5) as response:
        payload = response.read(65537)
    if len(payload) > 65536:
        return {}
    value = json.loads(payload)
    return go_meters(value) if isinstance(value, dict) else {}


def probe(config, provider):
    try:
        if provider == "codex" and config.get("codex_executable"):
            return _codex_probe(config["codex_executable"])
        if provider == "opencode-go":
            if os.environ.get("OPENCODE_GO_API_KEY") or config.get("opencode_go_usage_key_file"):
                return _go_probe(config)
            if config.get("opencode_executable"):
                return _go_cli_probe(config["opencode_executable"], cwd=config.get("repo"))
    except (OSError, ValueError, HTTPException, subprocess.SubprocessError):
        pass
    return {}


def quota_failure(event):
    """Recognize subscription exhaustion from native error frames only."""
    if event.get("type") not in ("error", "turn.failed"):
        return False
    error = event.get("error")
    if error is None and isinstance(event.get("part"), dict):
        error = event["part"].get("error") or event["part"]
    if error is None and event.get("type") == "error":
        error = event
    if not isinstance(error, dict):
        return False
    data = error.get("data")
    data = data if isinstance(data, dict) else {}
    body = data.get("responseBody")
    if isinstance(body, str) and len(body) <= 65536:
        try:
            nested = json.loads(body)
            if isinstance(nested, dict) and isinstance(nested.get("error"), dict):
                error = nested["error"]
        except ValueError:
            pass
    code = error.get("code") or data.get("code")
    if code in ("spend_limit_reached", "insufficient_quota", "billing_hard_limit_reached"):
        return False
    if (code == "usage_limit_reached"
            or error.get("type") in ("usage_limit_reached", "GoUsageLimitError", "provider.go-limit")
            or error.get("codexErrorInfo") == "usageLimitExceeded"):
        return True
    message = error.get("message") or data.get("message")
    return isinstance(message, str) and bool(re.match(
        r"^(?:You(?:['’]ve| have) hit your usage limit\b|(?:OpenCode Go )?5-hour (?:usage )?limit (?:has been )?reached\b"
        r"|You(?:['’]ve| have) reached (?:your|the) 5-hour (?:usage )?limit\b"
        r"|Go usage limit exceeded\b)",
        message, re.I,
    ))


def restart_time(meters, now, sampled, *, include_elapsed=False):
    resets = []
    for meter in meters.values():
        reset = meter["resets_at"]
        near_limit = meter["five_hour"] and meter["used_percent"] >= RESERVE_PERCENT
        if reset is None and meter["limited"]:
            reset = sampled + FIVE_HOURS
        if (meter["limited"] or near_limit) and reset is not None and (include_elapsed or reset > now):
            resets.append(reset)
    return max(resets, default=None)


class Monitor:
    def __init__(self, config):
        self.config = config
        self.pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="factory-quota")
        self.pending = {}
        self.observed = {}
        self.poll_after = {}

    def close(self):
        self.pool.shutdown(wait=False, cancel_futures=True)

    def update(self, providers, now, due=None):
        due = due or {}
        for provider in providers:
            if (provider == "codex" and not self.config.get("codex_executable")
                    or provider == "opencode-go" and not (
                        self.config.get("opencode_executable") or os.environ.get("OPENCODE_GO_API_KEY")
                        or self.config.get("opencode_go_usage_key_file"))):
                continue
            future = self.pending.get(provider)
            if future is not None:
                if not future.done():
                    continue
                meters = future.result()
                self.observed[provider] = (now, meters)
                del self.pending[provider]
                self.poll_after[provider] = now + POLL_SECONDS
            elif now >= self.poll_after.get(provider, 0) or self.observed.get(provider, (0, {}))[0] < due.get(provider, 0):
                self.pending[provider] = self.pool.submit(probe, self.config, provider)

    def waiting_for_probe(self, provider, due=0):
        sampled = self.observed.get(provider, (-1, {}))[0]
        return provider in self.pending and sampled < due

    def meters(self, provider, now):
        sampled, meters = self.observed.get(provider, (0, {}))
        return meters if now - sampled <= 2 * POLL_SECONDS else {}

    def reported_reset(self, provider, reset, now):
        return any(meter["resets_at"] == reset for meter in self.meters(provider, now).values())

    def reset_at(self, provider, now, *, exhausted=False, include_elapsed=False):
        sampled = self.observed.get(provider, (now, {}))[0]
        reset = restart_time(self.meters(provider, now), now, sampled, include_elapsed=include_elapsed)
        return reset if reset is not None else now + FIVE_HOURS if exhausted else None
