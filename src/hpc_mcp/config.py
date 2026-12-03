"""Validated local configuration; SSH credentials stay in OpenSSH configuration."""

from copy import deepcopy
from functools import lru_cache
from dataclasses import asdict, dataclass, field
from pathlib import Path
import re
from . import preferences
import os
import tempfile
import fcntl


@dataclass(frozen=True)
class Cluster:
    name: str
    ssh_host: str
    scheduler: str
    work_root: str
    init_scripts: tuple[str, ...] = ()
    connect_timeout: int = 10
    command_timeout: int = 30
    transfer_timeout: int = 300
    output_mode: str = "all"
    output_include: list[str] = field(default_factory=lambda: ["**"])
    output_exclude: list[str] = field(default_factory=list)
    sync_layout: str = "snapshot"
    sync_overwrite: str = "error"
    transfer_checksum: bool = True
    transfer_compress: bool = False
    max_input_bytes: int = 1024 ** 3
    max_output_file_bytes: int = 10 * 1024 ** 3
    max_output_bytes: int = 20 * 1024 ** 3
    sync_reserve_bytes: int = 256 * 1024 ** 2
    sync_resume: bool = True
    input_cache: bool = False
    input_exclude: list[str] = field(default_factory=lambda: [
        ".git", ".venv", "__pycache__", ".aws", ".ssh", ".codex", ".agents", ".hpc-mcp", ".xn02",
        ".hpc-mcp-sync", "clusters.toml",
    ])
    ssh_output_limit: int = 1024 ** 2

    def __post_init__(self):
        if not isinstance(self.ssh_host, str) or not re.fullmatch(
            r"[A-Za-z0-9][A-Za-z0-9_.@:-]*", self.ssh_host
        ):
            raise ValueError("ssh_host must be a hostname or SSH alias, never an option")
        if self.scheduler not in ("lsf", "slurm"):
            raise ValueError("scheduler must be lsf or slurm")
        if not isinstance(self.init_scripts, (list, tuple)):
            raise ValueError("init_scripts must be an array of remote absolute paths")
        for path in (self.work_root, *self.init_scripts):
            if not isinstance(path, str) or not path.startswith("/") or any(
                c in path for c in "\x00\r\n"
            ):
                raise ValueError("remote paths must be absolute, without NUL or newlines")
        for value in (self.connect_timeout, self.command_timeout):
            if type(value) is not int or not 1 <= value <= 300:
                raise ValueError("timeouts must be integers between 1 and 300 seconds")
        if type(self.transfer_timeout) is not int or not 1 <= self.transfer_timeout <= 86400:
            raise ValueError("transfer_timeout must be an integer between 1 and 86400 seconds")
        if self.output_mode not in ("all", "filtered"):
            raise ValueError("output_mode must be all or filtered")
        if self.sync_layout not in ("snapshot", "direct"):
            raise ValueError("sync_layout must be snapshot or direct")
        if self.sync_overwrite not in ("error", "replace", "merge"):
            raise ValueError("sync_overwrite must be error, replace or merge")
        for flag in (self.transfer_checksum, self.transfer_compress, self.sync_resume, self.input_cache):
            if type(flag) is not bool:
                raise ValueError("transfer flags must be booleans")
        for number in (self.max_input_bytes, self.ssh_output_limit, self.max_output_file_bytes, self.max_output_bytes):
            if type(number) is not int or number < 1:
                raise ValueError("byte limits must be positive integers")
        if type(self.sync_reserve_bytes) is not int or self.sync_reserve_bytes < 0:
            raise ValueError("sync_reserve_bytes must be nonnegative")
        for patterns in (self.output_include, self.output_exclude, self.input_exclude):
            validate_patterns(patterns)


def validate_patterns(patterns):
    if not isinstance(patterns, list) or any(
        not isinstance(p, str) or not p or p.startswith("/") or ".." in p.split("/")
        or any(c in p for c in "\x00\r\n\\") for p in patterns
    ):
        raise ValueError("patterns must be a list of relative strings without '..' or control characters")


class ConfigManager:
    """Atomically persist complete validated cluster settings, shared with running services."""

    def __init__(self, path, clusters):
        self.path = Path(path).expanduser().resolve()
        self.clusters = clusters

    def get(self, name: str) -> dict:
        if name not in self.clusters:
            raise ValueError(f"unknown cluster: {name}")
        settings = asdict(self.clusters[name])
        settings.pop("name")
        return settings

    def set(self, name: str, settings: dict, expected_current_digest=..., desired_digest=None) -> dict:
        if not re.fullmatch(r"[A-Za-z0-9_.-]+", name):
            raise ValueError("cluster name must contain letters, digits, '.', '_' or '-'")
        if not isinstance(settings, dict) or "name" in settings:
            raise ValueError("settings must be an object without the name field")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.with_suffix(self.path.suffix + ".lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            original = preferences.contents(self.path, optional=True)
            current = deepcopy(_clusters(original))
            if expected_current_digest is not ...:
                from .onboarding_store import digest
                actual = digest(asdict(current[name])) if name in current else None
                if desired_digest is not None and actual == desired_digest:
                    self.clusters.clear(); self.clusters.update(current)
                    return self.get(name)
                if actual != expected_current_digest:
                    raise ValueError('cluster configuration changed since confirmed preview')
            values = asdict(current[name]) if name in current else {}
            values.pop("name", None)
            values.update(settings)
            try:
                current[name] = Cluster(name=name, **values)
            except TypeError as exc:
                raise ValueError(str(exc)) from exc
            # Edit only the requested keys, retaining nested policies and TOML comments.
            import tomlkit
            document = tomlkit.parse(original.decode('utf-8'))
            section = document.setdefault("clusters", {}).setdefault(name, {})
            for option, value in settings.items():
                section[option] = list(value) if isinstance(value, tuple) else value
            descriptor, temporary = tempfile.mkstemp(dir=self.path.parent, prefix=".clusters-")
            try:
                with os.fdopen(descriptor, "w") as file:
                    file.write(tomlkit.dumps(document))
                    file.flush()
                    os.fsync(file.fileno())
                load_config(temporary)
                if preferences.contents(self.path, optional=True) != original:
                    raise ValueError('configuration changed during update; retry from the current file')
                os.replace(temporary, self.path)
            finally:
                if os.path.exists(temporary):
                    os.unlink(temporary)
            self.clusters.clear()
            self.clusters.update(current)
        return self.get(name)


@lru_cache(maxsize=8)
def _clusters(raw):
    data = preferences.parsed(raw)
    sections, _ = preferences.resolved(raw, None)
    clusters = {}
    for name, values in preferences.table(data.get("clusters", {}), "clusters").items():
        preferences.table(values, f"clusters.{name}")
        try:
            preferences.resolved(raw, name)
            clusters[name] = Cluster(name=name, **{k: v for k, v in values.items() if k not in sections})
        except (TypeError, ValueError) as exc:
            raise ValueError(f'clusters.{name}: {exc}') from exc
    return clusters


def load_config(path: str | Path) -> dict[str, Cluster]:
    try:
        return deepcopy(_clusters(preferences.contents(path)))
    except (TypeError, ValueError) as exc:
        raise ValueError(f"invalid configuration {path}: {exc}") from exc
