"""Process startup observations, kept separate from mutable on-disk identity."""

from copy import deepcopy
from datetime import datetime, timezone
import os

from .tool_catalog import DEFAULT_TOOL_PROFILE, validate_profile


class RuntimeIdentity:
    def __init__(self):
        from .updates import installation
        from .upgrade_metadata import local_metadata
        self._startup = deepcopy(installation())
        self._metadata = local_metadata()
        self.started_at = datetime.now(timezone.utc).isoformat()
        self.pid = os.getpid()
        self._profile = {"configured": None, "effective": None, "source": "not_applicable"}

    def set_profile(self, configured=None, source=None):
        source = source or ('default' if configured is None else 'api')
        if source not in ('default', 'argument', 'api', 'config') \
                or (source == 'default') != (configured is None):
            raise ValueError('invalid tool profile source')
        effective = validate_profile(DEFAULT_TOOL_PROFILE if configured is None else configured)
        profile = {"configured": configured, "effective": effective, "source": source}
        if self._profile["source"] != "not_applicable" and profile != self._profile:
            raise ValueError("runtime tool profile is already fixed")
        self._profile = profile

    @property
    def profile(self):
        return deepcopy(self._profile)

    @property
    def startup(self):
        return deepcopy(self._startup)

    @property
    def metadata(self):
        return deepcopy(self._metadata)

    def protocol_version(self):
        version = self._startup["version"]
        commit = self._startup.get("commit")
        if commit:
            version += "+g" + commit[:7]
        if self._startup.get("dirty"):
            version += ".dirty"
        return version

    @staticmethod
    def display(installation):
        commit = installation.get("commit")
        dirty = installation.get("dirty")
        details = [commit[:7] if commit else "commit unknown", installation["kind"]]
        if installation.get("branch"):
            details.append(installation["branch"])
        details.append("dirty" if dirty else "clean" if dirty is False else "worktree unknown")
        return f"hpc-mcp {installation['version']} ({', '.join(details)})"

    def describe(self, disk=None):
        from .installation_guard import current_status
        guard = current_status()
        if disk is None:
            from .updates import installation
            disk = installation()
        reasons = []
        for key in ("version", "commit", "checkout", "kind"):
            if self._startup.get(key) != disk.get(key):
                reasons.append(key + "_changed")
        if type(self._startup.get("dirty")) is bool and type(disk.get("dirty")) is bool \
                and self._startup["dirty"] != disk["dirty"]:
            reasons.append("worktree_changed")
        # Dirty edits can change without HEAD or the dirty flag changing. Do not assert parity.
        uncertain = (self._startup.get("dirty") is not False or disk.get("dirty") is not False
                     or not self._startup.get("commit") or not disk.get("commit"))
        return {"ok": True, "display": self.display(self._startup),
                "process": {"pid": self.pid, "started_at": self.started_at,
                            "installation": self.startup, "tool_profile": self.profile},
                "disk": deepcopy(disk), "disk_display": self.display(disk),
                "reload_required": True if reasons else None if uncertain else False,
                "reload_reasons": reasons,
                "identity_scope": "startup_observation; does not prove all loaded modules match "
                                  "when code is edited during runtime",
                "installation_lock_enforced": guard['enforced'], "installation_control": guard}
