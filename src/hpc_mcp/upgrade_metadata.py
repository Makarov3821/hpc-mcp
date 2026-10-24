"""Bounded, declarative compatibility metadata; no executable migration instructions."""

import base64
import binascii
import hashlib
import json
from pathlib import Path
import re

METADATA_PATH = "src/hpc_mcp/upgrade_metadata.json"
MAX_METADATA_BYTES = 64 * 1024
MAX_METADATA_RESPONSE_BYTES = 128 * 1024


def parse_metadata(raw):
    if len(raw) > MAX_METADATA_BYTES:
        raise ValueError("metadata too large")
    value = json.loads(raw)
    if not isinstance(value, dict) or type(value.get("schema_version")) is not int:
        raise ValueError("invalid schema")
    if value["schema_version"] != 1:
        raise ValueError("unsupported schema")
    version = value.get("package_version")
    if not isinstance(version, str) or not re.fullmatch(r"[0-9][A-Za-z0-9.!+_-]{0,79}", version):
        raise ValueError("invalid package version")
    profiles = value.get("supported_tool_profiles")
    if not isinstance(profiles, list) or not profiles or len(profiles) > 16 \
            or any(p not in ("batch", "advanced") for p in profiles) \
            or len(set(profiles)) != len(profiles) \
            or value.get("default_tool_profile") not in profiles:
        raise ValueError("invalid tool profiles")
    for key in ("advanced_only_tools", "recommended_calculation_tools"):
        tools = value.get(key)
        if not isinstance(tools, list) or len(tools) > 256 or any(
            not isinstance(t, str) or not re.fullmatch(r"[a-z][a-z0-9_]{0,79}", t) for t in tools
        ) or len(set(tools)) != len(tools):
            raise ValueError("invalid tool list")
    renamed = value.get("renamed_tools", [])
    if not isinstance(renamed, list) or len(renamed) > 256:
        raise ValueError("invalid renamed tools")
    old_names = set()
    for item in renamed:
        if not isinstance(item, dict) or any(
            not isinstance(item.get(key), str)
            or not re.fullmatch(r"[a-z][a-z0-9_]{0,79}", item[key]) for key in ("old", "new")
        ) or item["old"] == item["new"] or item["old"] in old_names:
            raise ValueError("invalid renamed tool")
        old_names.add(item["old"])
    minimum = value.get("minimum_python")
    if not isinstance(minimum, list) or len(minimum) != 2 \
            or any(type(n) is not int or n < 0 or n > 100 for n in minimum):
        raise ValueError("invalid Python requirement")
    for key in ("manual_migration_required", "full_verification_required"):
        if type(value.get(key)) is not bool:
            raise ValueError("invalid verification requirement")
    for key in ('installation_control_protocol', 'upgrade_recovery_protocol'):
        if type(value.get(key, 0)) is not int or not 0 <= value.get(key, 0) <= 100:
            raise ValueError('invalid upgrade protocol')
    checks = value.get('required_upgrade_checks', [])
    if not isinstance(checks, list) or any(not isinstance(c, str) for c in checks) \
            or len(checks) != len(set(checks)) \
            or set(checks) - {'history', 'sdk', 'dependencies', 'handler_runner', 'full'}:
        raise ValueError('unknown required upgrade checks')
    if value.get("dynamic_prepare_tools_profile") not in profiles:
        raise ValueError("invalid application tool visibility")
    notes = value.get("migration_notes")
    if not isinstance(notes, list) or len(notes) > 32 or any(
        not isinstance(n, str) or len(n) > 2000 or any(ord(c) < 32 for c in n) for n in notes
    ):
        raise ValueError("invalid migration notes")
    parsed = {key: value[key] for key in (
        "schema_version", "package_version", "supported_tool_profiles", "default_tool_profile",
        "advanced_only_tools", "recommended_calculation_tools", "minimum_python",
        "manual_migration_required", "full_verification_required", "dynamic_prepare_tools_profile",
        "migration_notes")}
    return {**parsed, "renamed_tools": renamed,
            'required_upgrade_checks': checks,
            'installation_control_protocol': value.get('installation_control_protocol', 0),
            'upgrade_recovery_protocol': value.get('upgrade_recovery_protocol', 0)}


def local_metadata():
    try:
        with Path(__file__).with_name("upgrade_metadata.json").open("rb") as stream:
            raw = stream.read(MAX_METADATA_BYTES + 1)
        return {"status": "available", "source": "local_package",
                "metadata": parse_metadata(raw), "sha256": hashlib.sha256(raw).hexdigest()}
    except (OSError, ValueError, RecursionError):
        return {"status": "unknown", "error_code": "local_metadata_unavailable"}


def target_metadata(commit, timeout):
    from .updates import UpdateError, _request
    if not isinstance(commit, str) or not re.fullmatch(r"[0-9a-f]{40}", commit):
        raise ValueError("invalid target commit")
    try:
        response = _request(f"/contents/{METADATA_PATH}?ref={commit}", timeout,
                            max_bytes=MAX_METADATA_RESPONSE_BYTES)
        if response.get("type") != "file" or response.get("path") != METADATA_PATH \
                or response.get("encoding") != "base64" \
                or type(response.get("size")) is not int \
                or not 0 <= response["size"] <= MAX_METADATA_BYTES:
            raise ValueError("invalid file response")
        content = response.get("content")
        if not isinstance(content, str):
            raise ValueError("missing metadata")
        raw = base64.b64decode(content.replace("\n", "").replace("\r", ""), validate=True)
        if len(raw) != response["size"]:
            raise ValueError("metadata size mismatch")
        return {"status": "verified", "source": "official_api", "target_commit": commit,
                "metadata": parse_metadata(raw), "sha256": hashlib.sha256(raw).hexdigest()}
    except UpdateError as error:
        if error.fields.get("http_status") == 404:
            return {"status": "unknown", "target_commit": commit,
                    "error_code": "target_metadata_missing", "retryable": False,
                    "message": "The target does not publish upgrade compatibility metadata."}
        return {"status": "unknown", "target_commit": commit, **error.fields}
    except (ValueError, TypeError, binascii.Error, RecursionError):
        return {"status": "invalid", "target_commit": commit,
                "error_code": "target_metadata_invalid", "retryable": False,
                "message": "Target upgrade metadata is invalid or uses an unsupported schema."}


def compatibility(target, current_profile, current_metadata, selected=None):
    """Compare declared catalogs, without guessing omitted startup configuration."""
    if selected is not None and selected not in ("batch", "advanced"):
        raise ValueError("selected_tool_profile must be batch or advanced")
    metadata = target.get("metadata") if target.get("status") == "verified" else None
    result = {"status": target["status"], "target_metadata": target,
              "configured_tool_profile": current_profile["configured"],
              "current_effective_tool_profile": current_profile["effective"],
              "current_profile_source": current_profile["source"],
              "selected_tool_profile": selected, "target_default_tool_profile": None,
              "target_effective_tool_profile": None, "newly_hidden_tools": None,
              "renamed_tools": None,
              "hidden_tools": None, "behavior_changes": [],
              "recommended_entrypoints": [], "compatibility_startup_option": None,
              "target_startup_option": None, "client_reload_required": True,
              "client_config_modified": False, "task_data_migrated": False}
    if metadata is None:
        result["behavior_changes"].append("Target compatibility is unknown; do not infer defaults.")
        return result
    result["target_default_tool_profile"] = metadata["default_tool_profile"]
    result["target_supported_tool_profiles"] = metadata["supported_tool_profiles"]
    configured = current_profile["configured"]
    # A separate CLI cannot infer whether a client's launch arguments contained an override.
    effective = selected or configured or (metadata["default_tool_profile"]
        if current_profile["source"] != "unknown" else None)
    if effective is not None and effective not in metadata["supported_tool_profiles"]:
        result["status"] = "invalid"
        result["behavior_changes"].append("Selected tool profile is unsupported by the target.")
        return result
    hidden = metadata["advanced_only_tools"] if effective == "batch" else []
    old = current_metadata.get("metadata")
    previous = current_profile["effective"]
    old_hidden = old["advanced_only_tools"] if old and previous == "batch" else []
    result.update(target_default_tool_profile=metadata["default_tool_profile"],
                  target_effective_tool_profile=effective,
                  hidden_tools=sorted(hidden) if effective else None,
                  newly_hidden_tools=sorted(set(hidden) - set(old_hidden))
                    if effective and previous and old else None,
                  recommended_entrypoints=metadata["recommended_calculation_tools"],
                  renamed_tools=metadata.get("renamed_tools", []),
                  compatibility_startup_option=["serve", "--tool-profile", "advanced"]
                    if "advanced" in metadata["supported_tool_profiles"] else None,
                  target_startup_option=["serve", "--tool-profile", effective]
                    if effective else None,
                  dynamic_prepare_tools_profile=metadata["dynamic_prepare_tools_profile"],
                  minimum_python=metadata["minimum_python"],
                  manual_migration_required=metadata["manual_migration_required"],
                  full_verification_required=metadata["full_verification_required"],
                  required_upgrade_checks=metadata.get('required_upgrade_checks', []),
                  target_package_version=metadata["package_version"])
    result["behavior_changes"].extend(metadata["migration_notes"])
    if previous and effective and previous != effective:
        result["behavior_changes"].append(f"Tool profile changes from {previous} to {effective}.")
    if effective is None:
        result["status"] = "unknown"
        result["behavior_changes"].append(
            "Current client launch arguments are unknown; report the configured profile "
            "or explicitly select the target profile.")
    return result
