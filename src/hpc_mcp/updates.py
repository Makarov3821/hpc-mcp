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
import tomllib
import urllib.request
import urllib.error
import sqlite3
from contextlib import closing
from email.utils import parsedate_to_datetime

from .upgrade_metadata import compatibility, local_metadata, target_metadata

REPOSITORY = "https://github.com/Makarov3821/hpc-mcp"
API = "https://api.github.com/repos/Makarov3821/hpc-mcp"
DEFAULT_MAX_AGE = 86400
MAX_RESPONSE_BYTES = 1024 * 1024
MAIN_REF = "/git/ref/heads/main"
OFFICIAL_ORIGINS = {REPOSITORY, REPOSITORY + ".git",
                    "git@github.com:Makarov3821/hpc-mcp.git"}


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
        if not isinstance(direct, dict):
            direct = {}
        directory = direct.get("dir_info", {})
        editable = isinstance(directory, dict) and directory.get("editable") is True
        vcs = direct.get("vcs_info", {})
        if isinstance(vcs, dict) and direct.get("url") in (REPOSITORY, REPOSITORY + ".git") \
                and vcs.get("vcs") == "git":
            commit = vcs.get("commit_id")
            if isinstance(commit, str) and re.fullmatch(r"[0-9a-f]{40}", commit):
                packaged_commit = commit
    except importlib.metadata.PackageNotFoundError:
        editable = True  # PYTHONPATH source checkout
    except (OSError, ValueError, TypeError, AttributeError):
        pass
    result = {"version": version, "python": sys.executable, "kind": "package",
              "repository": REPOSITORY, "checkout": None}
    if packaged_commit:
        result["commit"] = packaged_commit
    source_layout = root / "src" / "hpc_mcp" / "updates.py" == Path(__file__).resolve()
    if (editable or source_layout) and (root / "pyproject.toml").is_file():
        result.update(kind="source", checkout=str(root), commit=None, branch=None,
                      dirty=None, origin=None, git_status="unavailable")
        try:
            with (root / "pyproject.toml").open("rb") as stream:
                raw = stream.read(65537)
            if len(raw) <= 65536:
                declared = tomllib.loads(raw.decode())["project"]["version"]
                if isinstance(declared, str):
                    result["version"] = declared
        except (OSError, ValueError, KeyError, TypeError):
            pass
        try:
            commit = _git(root, "rev-parse", "HEAD")
            if not _sha(commit):
                return result
            result.update(commit=commit, branch=_git(root, "branch", "--show-current"),
                          dirty=bool(_git(root, "status", "--porcelain", "--untracked-files=normal")))
            origin = _git(root, "remote", "get-url", "origin")
            # Unrecognized URLs can contain credentials; do not echo them in status or plans.
            result.update(origin=origin if origin in OFFICIAL_ORIGINS else None,
                          origin_status="official" if origin in OFFICIAL_ORIGINS else "unrecognized",
                          git_status="available")
        except (OSError, subprocess.SubprocessError, ValueError):
            pass
    return result


def _request(path: str, timeout: int, max_bytes: int = MAX_RESPONSE_BYTES) -> dict:
    request = urllib.request.Request(API + path, headers={
        "Accept": "application/vnd.github+json", "User-Agent": "hpc-mcp-update-check",
        "X-GitHub-Api-Version": "2022-11-28"})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read(max_bytes + 1)
        if len(raw) > max_bytes:
            raise UpdateError("upstream_response_too_large", "Update response exceeds size limit.",
                              False, "Use a lightweight verification path; "
                              "retrying the same oversized request will not help.",
                              max_response_bytes=max_bytes)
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
    def __init__(self, state_dir: str | Path, runtime=None, config_path=None):
        self.root = Path(state_dir).expanduser().absolute()
        self.cache = self.root / "update-check.json"
        self.runtime = runtime
        self.config_path = config_path
        self.startup_metadata = runtime.metadata if runtime else local_metadata()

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

    def _with_runtime(self, result, local):
        return {**result, "version": self.runtime.describe(local)} if self.runtime else result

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
            return self._with_runtime({**cached, "cached": True, "installation": local}, local)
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
            return self._with_runtime(result, local)  # Failed comparisons are never cached.
        self.root.mkdir(parents=True, exist_ok=True)
        descriptor, temporary = tempfile.mkstemp(prefix=".update-", dir=self.root)
        try:
            with os.fdopen(descriptor, "w") as stream:
                json.dump(result, stream)
            os.replace(temporary, self.cache)
        finally:
            Path(temporary).unlink(missing_ok=True)
        return self._with_runtime(result, local)

    def plan(self, force: bool = False, max_age_seconds: int = DEFAULT_MAX_AGE,
             timeout: int = 10, configured_tool_profile: str | None = None,
             selected_tool_profile: str | None = None, save_plan: bool = False,
             verification: str = 'quick') -> dict:
        if type(save_plan) is not bool:
            raise ValueError('save_plan must be boolean')
        if verification not in ('quick', 'full'):
            raise ValueError('verification must be quick or full')
        if configured_tool_profile not in (None, "default", "batch", "advanced"):
            raise ValueError("configured_tool_profile must be default, batch or advanced")
        if selected_tool_profile not in (None, "batch", "advanced"):
            raise ValueError("selected_tool_profile must be batch or advanced")
        check = self.check(force, max_age_seconds, timeout)
        local = check["installation"]
        blockers = []
        blocker_details = []

        def block(code, message, retryable=False):
            blockers.append(message)
            blocker_details.append(dict(error_code=code, message=message, retryable=retryable))

        if not check["ok"]:
            block(check["error_code"], f"Cannot verify upstream ({check['error_code']}): "
                  f"{check['message']} {check['suggested_action']}", check["retryable"])
        if local["kind"] != "source":
            block("unsupported_installation",
                  "Only a verified editable Git checkout supports this update plan; "
                  "reinstall using README.")
        else:
            if local.get("origin") not in OFFICIAL_ORIGINS:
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
        profile = self.runtime.profile if self.runtime else {
            "configured": None, "effective": None, "source": "unknown"}
        if profile["effective"] is None:
            profile = {"configured": None, "effective": None, "source": "unknown"}
        if configured_tool_profile is not None:
            if profile["effective"] is not None:
                raise ValueError("cannot override the running server's observed tool profile")
            configured = None if configured_tool_profile == "default" else configured_tool_profile
            default = self.startup_metadata.get("metadata", {}).get("default_tool_profile")
            profile = {"configured": configured, "effective": configured or default,
                       "source": "user_reported"}
        target = (target_metadata(check["latest_commit"], timeout) if check["ok"]
                  and _sha(check.get("latest_commit")) else {
                      "status": "unknown", "error_code": "target_not_verified"})
        migration = compatibility(target, profile, self.startup_metadata, selected_tool_profile)
        version = self.runtime.describe(local) if self.runtime else None
        if version and version["reload_required"] is True:
            block("process_reload_required", "Disk installation changed since process startup; "
                  "restart and generate a new plan before upgrading again.")
        if check.get("update_available"):
            if migration["status"] != "verified":
                block("target_compatibility_unknown", "Cannot verify the target catalog and "
                      "effective startup profile; inspect compatibility before updating.",
                      target.get("retryable", False))
            if migration.get("manual_migration_required"):
                block("manual_migration_required", "Target declares a manual migration; "
                      "review its migration notes before updating.")
            if tuple(migration.get("minimum_python", [])) > sys.version_info[:2]:
                block("unsupported_python", "The target requires a newer Python interpreter.")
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
        reload_needed = (bool(check.get("update_available")) or bool(commands)
                         or (selected_tool_profile is not None
                             and selected_tool_profile != profile["effective"])
                         or (version is not None and version["reload_required"] is True))
        migration["client_reload_required"] = (True if reload_needed else None
            if version is not None and version["reload_required"] is None else False)
        guard = version.get('installation_control', {}) if version else {}
        admin = [local['python'], '-m', 'hpc_mcp.installation_guard']
        if guard.get('control_dir'):
            admin += ['--control-dir', guard['control_dir']]
        admin += ['--state-dir', str(self.root)]
        from .upgrade_plans import execution_plan
        drainable = {'active_coordinator', 'active_sync'}
        executable = (execution_plan(local, target, migration, self.root, self.config_path, guard,
                                     verification=verification)
                      if check.get('update_available') and all(
                          item['error_code'] in drainable for item in blocker_details) else {
                          'available': False, 'error': 'plan_not_executable',
                          'message': 'Resolve source/compatibility blockers or verify an available update.'})
        saved = None
        if save_plan and executable['available']:
            from .upgrade_support import atomic, private_read
            folder = self.root / 'upgrade-plans'
            folder.mkdir(mode=0o700, parents=True, exist_ok=True)
            import stat
            if folder.is_symlink() or folder.stat().st_uid != os.getuid() \
                    or stat.S_IMODE(folder.stat().st_mode) & 0o077:
                raise ValueError('upgrade plan directory must be private and owned')
            path = folder / (executable['review_token'] + '.json')
            envelope = {k: executable[k] for k in ('plan', 'review_token')}
            if path.exists() or path.is_symlink():
                if private_read(path) != envelope:
                    raise ValueError('saved upgrade plan changed; inspect it before continuing')
            else:
                atomic(path, envelope)
            saved = str(path)
        return {"ok": not blockers, "check": check, "blockers": blockers,
                "blocker_details": blocker_details,
                "version": version, "compatibility": migration,
                'execution_plan': executable, 'execution_plan_path': saved,
                "coordination": {"protocol": 1, "guard_enforced_for_this_process": guard.get('enforced', False),
                    "status_tool": "installation_status", "admin_argv_prefix": admin,
                    "gate_required_before_execution": True, "exclusive_window_required": True,
                    "automatic_process_termination": False, "executor_implemented": True,
                    "legacy_processes_require_inspection": True},
                "commands": commands, "execute_in_order": True,
                "stop_on_error": True, "restart_required": bool(commands),
                "notes": ["Stop the MCP client connection before running these commands; recheck local changes first.",
                          "Keep the same absolute config/state paths when restarting; history and snapshots are retained.",
                          "Commands are a plan only. This tool never fetches, installs or restarts the server."]
                         + ["Use the saved execution plan with the standalone upgrade executor; "
                            "it drains clients and holds the exclusive maintenance window. "
                            "Blocked legacy Git/pip command lists must never be run independently."]
                         + (["Target requires full verification after installation; "
                             "do not report the upgrade complete before it passes."]
                            if migration.get("full_verification_required") else [])}
