"""Bounded update discovery and reviewable commands; never update the running server."""

from __future__ import annotations

import importlib.metadata
import http.client
import json
import math
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
import tempfile
import time
import urllib.request
import urllib.error
import sqlite3
from contextlib import closing
from email.utils import parsedate_to_datetime

REPOSITORY = "https://github.com/Makarov3821/hpc-mcp"
API = "https://api.github.com/repos/Makarov3821/hpc-mcp"
DEFAULT_MAX_AGE = 86400
MAX_RESPONSE_BYTES = 1024 * 1024
MAIN_REF = "/git/ref/heads/main"


class UpdateError(ValueError):
    """Safe diagnostics: never return server bodies, URLs or exception text to clients."""

    def __init__(self, code, message, retryable, suggested_action, **details):
        super().__init__(message)
        self.fields = dict(error_code=code, error=message, message=message,
                           retryable=retryable, suggested_action=suggested_action, **details)


def _invalid_response():
    return UpdateError("upstream_invalid_response", "Invalid upstream update response.", False,
                       "Check the official API response format or update the updater; "
                       "do not install.")


def _retry_after(headers):
    """Interpret rate-limit metadata without returning arbitrary upstream header values."""
    for name in ("Retry-After", "X-RateLimit-Reset"):
        value = headers.get(name)
        if value is None:
            continue
        try:
            if name == "X-RateLimit-Reset":
                seconds = float(value) - time.time()
            elif value.strip().isdigit():
                seconds = int(value)
            else:
                seconds = parsedate_to_datetime(value).timestamp() - time.time()
            if math.isfinite(seconds):
                return max(0, math.ceil(seconds))
        except (ValueError, TypeError, OverflowError, AttributeError):
            continue
    return None


def _failure(error):
    if isinstance(error, UpdateError):
        return error
    if isinstance(error, urllib.error.HTTPError):
        headers = error.headers or {}
        limited = error.code == 429 or (error.code == 403 and (
            headers.get("X-RateLimit-Remaining") == "0" or headers.get("Retry-After") is not None))
        if limited:
            delay = _retry_after(headers)
            return UpdateError("upstream_rate_limited", "Upstream update check is rate limited.",
                               True, "Wait for the rate-limit window before checking again.",
                               http_status=error.code,
                               **({"retry_after_seconds": delay} if delay is not None else {}))
        return UpdateError("upstream_http_error", "Upstream update request failed.",
                           error.code in (408, 425) or 500 <= error.code < 600,
                           "Inspect the HTTP status; preserve the installation "
                           "until verification succeeds.",
                           http_status=error.code)
    reason = error.reason if isinstance(error, urllib.error.URLError) else error
    if isinstance(reason, TimeoutError):
        return UpdateError("upstream_timeout", "Upstream update request timed out.", True,
                           "Retry later or increase timeout within the supported limit.")
    if isinstance(error, (OSError, http.client.HTTPException)):
        return UpdateError("upstream_network_error",
                           "Cannot reach the upstream update service.", True,
                           "Check network connectivity and retry; update status remains unknown.")
    return _invalid_response()


def _sha(value):
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{40}", value) is not None


def _git(root: Path, *args: str) -> str:
    result = subprocess.run(["git", "-C", str(root), *args], capture_output=True,
                            text=True, timeout=10, check=True)
    return result.stdout.strip()


def installation() -> dict:
    root = Path(__file__).resolve().parents[2]
    version = "unknown"
    editable = False
    packaged_commit = None
    try:
        distribution = importlib.metadata.distribution("hpc-mcp")
        version = distribution.version
        direct = json.loads(distribution.read_text("direct_url.json") or "{}")
        editable = direct.get("dir_info", {}).get("editable") is True
        vcs = direct.get("vcs_info", {})
        if direct.get("url") in (REPOSITORY, REPOSITORY + ".git") and vcs.get("vcs") == "git":
            commit = vcs.get("commit_id")
            if isinstance(commit, str) and re.fullmatch(r"[0-9a-f]{40}", commit):
                packaged_commit = commit
    except importlib.metadata.PackageNotFoundError:
        editable = True  # PYTHONPATH source checkout
    except (ValueError, TypeError):
        pass
    result = {"version": version, "python": sys.executable, "kind": "package",
              "repository": REPOSITORY, "checkout": None}
    if packaged_commit:
        result["commit"] = packaged_commit
    try:
        source_layout = root / "src" / "hpc_mcp" / "updates.py" == Path(__file__).resolve()
        if (editable or source_layout) and (root / "pyproject.toml").is_file():
            result.update(kind="source", checkout=str(root),
                          commit=_git(root, "rev-parse", "HEAD"),
                          branch=_git(root, "branch", "--show-current"),
                          dirty=bool(_git(root, "status", "--porcelain", "--untracked-files=normal")),
                          origin=_git(root, "remote", "get-url", "origin"))
    except (OSError, subprocess.SubprocessError):
        result.update(kind="unknown", checkout=None)
    return result


def _request(path: str, timeout: int) -> dict:
    request = urllib.request.Request(API + path, headers={
        "Accept": "application/vnd.github+json", "User-Agent": "hpc-mcp-update-check",
        "X-GitHub-Api-Version": "2022-11-28"})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read(MAX_RESPONSE_BYTES + 1)
        if len(raw) > MAX_RESPONSE_BYTES:
            raise UpdateError("upstream_response_too_large", "Update response exceeds 1 MiB.",
                              False, "Use a lightweight verification path; "
                              "retrying the same oversized request will not help.")
        value = json.loads(raw)
        if not isinstance(value, dict):
            raise _invalid_response()
        return value
    except (OSError, ValueError, http.client.HTTPException, RecursionError) as error:
        diagnostic = _failure(error)
        if isinstance(error, urllib.error.HTTPError):
            error.close()
        raise diagnostic from None


def _latest_commit(response):
    if not isinstance(response, dict) or response.get("ref") != "refs/heads/main":
        raise _invalid_response()
    obj = response.get("object")
    if not isinstance(obj, dict) or obj.get("type") != "commit" or not _sha(obj.get("sha")):
        raise _invalid_response()
    return obj["sha"]


def _comparison(response, base):
    if not isinstance(response, dict):
        raise _invalid_response()
    status = response.get("status")
    obj = response.get("base_commit")
    # Identical commits are handled without HTTP; distinct pinned SHAs cannot be identical.
    if status not in ("ahead", "behind", "diverged") \
            or not isinstance(obj, dict) or obj.get("sha") != base:
        raise _invalid_response()
    return status


class UpdateService:
    def __init__(self, state_dir: str | Path):
        self.root = Path(state_dir).expanduser().absolute()
        self.cache = self.root / "update-check.json"

    def cached(self) -> dict | None:
        try:
            with self.cache.open("rb") as stream:
                raw = stream.read(MAX_RESPONSE_BYTES + 1)
            if len(raw) > MAX_RESPONSE_BYTES:
                return None
            value = json.loads(raw)
            if not isinstance(value, dict) or value.get("repository") != REPOSITORY \
                    or value.get("ok") is not True:
                return None
            return value
        except (OSError, ValueError, RecursionError):
            return None

    def check(self, force: bool = False, max_age_seconds: int = DEFAULT_MAX_AGE,
              timeout: int = 10) -> dict:
        if not isinstance(force, bool):
            raise ValueError("force must be boolean")
        for name, value, maximum in (("max_age_seconds", max_age_seconds, 604800),
                                     ("timeout", timeout, 60)):
            if type(value) is not int or not (0 if name == "max_age_seconds" else 1) <= value <= maximum:
                raise ValueError(f"invalid {name}")
        local = installation()
        cached = self.cached()
        now = time.time()
        if not force and cached and cached.get("local_commit") == local.get("commit") \
                and cached.get("local_version") == local["version"] \
                and type(cached.get("checked_at")) in (int, float) \
                and 0 <= now - cached["checked_at"] < max_age_seconds:
            return {**cached, "cached": True, "installation": local}
        result = {"ok": False, "repository": REPOSITORY, "checked_at": now,
                  "local_commit": local.get("commit"), "local_version": local["version"],
                  "update_available": None, "cached": False, "installation": local}
        try:
            latest = _latest_commit(_request(MAIN_REF, timeout))
            result.update(latest_commit=latest, release_url=REPOSITORY + "/commit/" + latest)
            status = "unknown"
            if local.get("commit") == latest:
                status = "identical"
            elif local.get("commit"):
                if not _sha(local["commit"]):
                    raise _invalid_response()
                # GitHub only includes changed files (and patches) on page 1.
                # Page 2 still contains the comparison metadata, even with no commits.
                response = _request(
                    f"/compare/{local['commit']}...{latest}?per_page=1&page=2", timeout)
                status = _comparison(response, local["commit"])
            result.update(ok=True, latest_commit=latest, comparison=status,
                          update_available=True if status == "ahead" else
                          False if status in ("behind", "identical") else None,
                          release_url=REPOSITORY + "/commit/" + latest)
        except (OSError, ValueError, KeyError, TypeError, http.client.HTTPException,
                RecursionError) as error:
            result.update(_failure(error).fields)
            if cached:
                result["last_successful_check"] = {
                    key: cached[key] for key in
                    ("checked_at", "local_commit", "local_version", "latest_commit",
                     "comparison", "update_available") if key in cached}
                result["last_successful_check"]["stale"] = True
                result["last_successful_check"]["same_installation"] = (
                    cached.get("local_commit") == local.get("commit")
                    and cached.get("local_version") == local["version"])
            return result  # Failed comparison is unknown; never cache it as up to date.
        self.root.mkdir(parents=True, exist_ok=True)
        descriptor, temporary = tempfile.mkstemp(prefix=".update-", dir=self.root)
        try:
            with os.fdopen(descriptor, "w") as stream:
                json.dump(result, stream)
            os.replace(temporary, self.cache)
        finally:
            Path(temporary).unlink(missing_ok=True)
        return result

    def plan(self, force: bool = False, max_age_seconds: int = DEFAULT_MAX_AGE,
             timeout: int = 10) -> dict:
        check = self.check(force, max_age_seconds, timeout)
        local = check["installation"]
        blockers = []
        blocker_details = []

        def block(code, message, retryable=False):
            blockers.append(message)
            blocker_details.append(dict(error_code=code, message=message, retryable=retryable))

        origins = {REPOSITORY, REPOSITORY + ".git",
                   "git@github.com:Makarov3821/hpc-mcp.git"}
        if not check["ok"]:
            block(check["error_code"], f"Cannot verify upstream ({check['error_code']}): "
                  f"{check['message']} {check['suggested_action']}", check["retryable"])
        if local["kind"] != "source":
            block("unsupported_installation",
                  "Only a verified editable Git checkout supports this update plan; "
                  "reinstall using README.")
        else:
            if local.get("origin") not in origins:
                block("unofficial_origin", "Origin does not match the official repository.")
            if local.get("branch") != "main":
                block("unsupported_branch", "Switch to main after preserving local branch work.")
            if local.get("dirty"):
                block("dirty_checkout",
                      "Commit or stash local changes, including untracked files, before updating.")
            if check.get("comparison") in ("behind", "diverged", "unknown"):
                code = {"behind": "local_history_ahead", "diverged": "history_diverged",
                        "unknown": "comparison_unknown"}[check["comparison"]]
                block(code, "Local history needs review; automatic fast-forward plan unavailable.")
        database = self.root / "history.sqlite3"
        if database.exists():
            try:
                with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True, timeout=2)) as db:
                    if db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='monitor_runtime'").fetchone():
                        runtime = db.execute("SELECT data FROM monitor_runtime WHERE id=1").fetchone()
                        if runtime and json.loads(runtime[0]).get("state") in ("starting", "running", "stopping"):
                            block("active_coordinator", "Stop the coordinator with monitor_stop "
                                  "and wait for stopped before updating; it survives MCP shutdown.")
                    if db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='operations'").fetchone():
                        active = db.execute("SELECT id FROM operations WHERE json_extract(data,'$.state') IN ('queued','running') LIMIT 1").fetchone()
                        if active:
                            block("active_sync", f"Finish or inspect sync operation {active[0]} "
                                  "before updating; workers survive MCP shutdown.")
            except (sqlite3.Error, ValueError, TypeError, AttributeError):
                block("operation_state_unknown", "Cannot verify coordinator or sync operation "
                      "state; inspect local history before updating.")
        commands = []
        if not blockers and check.get("update_available"):
            root = Path(local["checkout"])
            # Fetch a verified commit, rather than racing an advancing main branch.
            for argv in (["git", "fetch", "origin", check["latest_commit"]],
                         ["git", "merge", "--ff-only", check["latest_commit"]],
                         [local["python"], "-m", "pip", "install", "--upgrade", "-c",
                          str(root / "requirements-mcp.lock"), "-e", str(root) + "[mcp]"]):
                commands.append({"argv": argv, "cwd": str(root), "display": shlex.join(argv)})
        return {"ok": not blockers, "check": check, "blockers": blockers,
                "blocker_details": blocker_details,
                "commands": commands, "execute_in_order": True,
                "stop_on_error": True, "restart_required": bool(commands),
                "notes": ["Stop the MCP client connection before running these commands; recheck local changes first.",
                          "Keep the same absolute config/state paths when restarting; history and snapshots are retained.",
                          "Commands are a plan only. This tool never fetches, installs or restarts the server."]}
