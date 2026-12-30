"""Quota readings, from the same two RPCs the Antigravity CLI uses.

    POST /v1internal:loadCodeAssist            -> {cloudaicompanionProject}
    POST /v1internal:retrieveUserQuotaSummary  -> {groups: [{displayName, buckets: [
           {bucketId, window, remainingFraction, resetTime}]}]}

Buckets seen so far: ``gemini-5h`` and ``gemini-weekly`` (Gemini models), ``3p-5h`` and
``3p-weekly`` (Claude and GPT models through agy). agy reports what is *left*; aswap shows
what is *used*, so the numbers read like claude-swap's.

Not every limit is visible here. Accounts also hit an "Individual quota reached" ceiling
that this endpoint does not report; ``aswap exec`` catches that one when it happens.
"""

from __future__ import annotations

import json
import re
import subprocess
import time
import urllib.error
import urllib.request

from antigravity_swap import __version__
from antigravity_swap.credentials import parse_rfc3339

HOSTS = ("daily-cloudcode-pa.googleapis.com", "cloudcode-pa.googleapis.com")
TIMEOUT = 15
WINDOW_ORDER = ("gemini-5h", "gemini-weekly", "3p-5h", "3p-weekly")


# The server shapes the quota summary by client. Any User-Agent other than agy's own
# "antigravity/cli/<version>" gets only the Claude and GPT group, with no Gemini 5h or
# weekly buckets. The version after the prefix is required; its value is not checked.
USER_AGENT = f"antigravity/cli/1.5.14 (antigravity-swap/{__version__})"


class UsageError(Exception):
    def __init__(self, kind: str, message: str):
        super().__init__(message)
        self.kind = kind  # "auth", "http-<code>", "network", "empty"


def _call(host: str, path: str, body: dict, token: str) -> dict:
    req = urllib.request.Request(
        f"https://{host}{path}",
        data=json.dumps(body).encode(),
        method="POST",
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "User-Agent": USER_AGENT,
        },
    )
    with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
        return json.loads(r.read().decode("utf-8"))


def fetch(token: str, project: str | None = None) -> dict:
    """Fetch and normalize one account's quota. Raises UsageError."""
    last: UsageError | None = None
    for host in HOSTS:
        proj = project
        for attempt in range(2):
            try:
                if not proj:
                    proj = _call(host, "/v1internal:loadCodeAssist", {}, token).get("cloudaicompanionProject")
                if not proj:
                    last = UsageError("empty", f"{host}: no project in loadCodeAssist")
                    break
                resp = _call(host, "/v1internal:retrieveUserQuotaSummary", {"project": proj}, token)
                return {"ts": time.time(), "project": proj, "host": host, "groups": normalize(resp)}
            except urllib.error.HTTPError as e:
                if e.code == 401:
                    raise UsageError("auth", "access token rejected (401)") from None
                if proj and attempt == 0 and e.code in (403, 404):
                    proj = None  # a stale cached project; ask for it again
                    continue
                last = UsageError(f"http-{e.code}", f"HTTP {e.code} from {host}")
                break
            except (urllib.error.URLError, TimeoutError, OSError, ValueError) as e:
                last = UsageError("network", f"{host}: {e}")
                break
    raise last or UsageError("network", "no host answered")


def fetch_active(cmd: list[str], gdir) -> dict:
    """Read the active login's quota using agy's supported JSON command."""
    from antigravity_swap.agy import dir_args

    try:
        result = subprocess.run(cmd + dir_args(gdir) + ["usage", "--json"],
                                stdin=subprocess.DEVNULL, capture_output=True, text=True,
                                encoding="utf-8", errors="replace", timeout=TIMEOUT)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise UsageError("unavailable", "agy usage could not be run") from e
    if result.returncode != 0:
        raise UsageError("unavailable", "agy usage failed")
    try:
        data = json.loads(result.stdout)
        if not isinstance(data, dict) or data.get("status") != "SUCCESS" or not isinstance(data.get("response"), str):
            raise ValueError
        groups = {}
        seen = set()
        names = {"Gemini Models": "gemini", "Claude and GPT models": "3p"}
        windows_ = {"Five Hour Limit Remaining": "5h", "Weekly Limit Remaining": "weekly"}
        for line in data["response"].splitlines():
            fields = line.split("\t")
            if len(fields) < 2 or fields[0] not in names or fields[1] not in windows_:
                continue
            if len(fields) != 4:
                raise ValueError
            match = re.fullmatch(r"(\d+(?:\.\d+)?)%", fields[2].strip())
            if not match or not 0 <= float(match.group(1)) <= 100:
                raise ValueError
            reset = fields[3].strip()
            if reset and parse_rfc3339(reset) is None:
                raise ValueError
            window = windows_[fields[1]]
            bucket_id = f"{names[fields[0]]}-{window}"
            if bucket_id in seen:
                raise ValueError
            seen.add(bucket_id)
            groups.setdefault(fields[0], []).append({"bucket_id": bucket_id, "window": window,
                "remaining_fraction": float(match.group(1)) / 100, "reset_time": reset})
        if not groups:
            raise ValueError
    except (ValueError, TypeError):
        raise UsageError("invalid", "invalid agy usage response") from None
    return {"ts": time.time(), "groups": [
        {"display_name": name, "buckets": buckets} for name, buckets in groups.items()]}


def normalize(resp: dict) -> list[dict]:
    groups = []
    for g in resp.get("groups") or []:
        buckets = []
        for b in g.get("buckets") or []:
            if b.get("disabled") or b.get("remainingFraction") is None:
                continue
            buckets.append({
                "bucket_id": b.get("bucketId") or "",
                "window": b.get("window") or "",
                "remaining_fraction": float(b["remainingFraction"]),
                "reset_time": b.get("resetTime") or "",
            })
        if buckets:
            groups.append({"display_name": g.get("displayName") or "", "buckets": buckets})
    return groups


def windows(reading: dict | None) -> dict[str, dict]:
    """{bucket_id: {"used": pct, "resets_at": epoch|None}} for one reading."""
    out: dict[str, dict] = {}
    for g in (reading or {}).get("groups") or []:
        for b in g.get("buckets") or []:
            used = round((1.0 - float(b.get("remaining_fraction", 1.0))) * 100.0, 1)
            out[b.get("bucket_id", "")] = {"used": max(0.0, min(100.0, used)),
                                           "resets_at": parse_rfc3339(b.get("reset_time"))}
    return out


def in_pool(bucket_id: str, pool: str) -> bool:
    if pool == "all":
        return True
    if pool == "3p":
        return bucket_id.startswith("3p-")
    return bucket_id.startswith("gemini-")


def binding_used(reading: dict | None, pool: str) -> float | None:
    """The most-used window in the pool: the one that will stop you first."""
    vals = [w["used"] for b, w in windows(reading).items() if in_pool(b, pool)]
    return max(vals) if vals else None


def weekly_reset(reading: dict | None, pool: str) -> float | None:
    ts = [w["resets_at"] for b, w in windows(reading).items()
          if in_pool(b, pool) and b.endswith("weekly") and w["resets_at"]]
    return min(ts) if ts else None


def earliest_recovery(reading: dict | None, pool: str, threshold: float) -> float | None:
    """When the binding window in the pool drops back under ``threshold``: its reset."""
    ts = [w["resets_at"] for b, w in windows(reading).items()
          if in_pool(b, pool) and w["used"] >= threshold and w["resets_at"]]
    return max(ts) if ts else None
