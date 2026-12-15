"""Fail-closed audit of Axiom Docs' repository-local memory manifest."""

from __future__ import annotations

import argparse
from functools import partial
import json
import sys
import tomllib
from pathlib import Path
from typing import Any


MANIFEST_PATH = Path(".codex/harness-memory.json")
RETIRED_GRAPHITI_HOST = "mem.axiomlocus.io"
EXPECTED: dict[str, object] = {
    "schema_version": 1,
    "project_id": "tiletactician-docs",
    "wiki_root": "docs/wiki",
    "agent_sot": "docs/AGENT_SOT.md",
}


class AuditError(ValueError):
    """A deterministic, user-actionable audit failure."""


def _reject_duplicate_keys(
    pairs: list[tuple[str, Any]],
    *,
    context: str,
) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise AuditError(f"{context} contains duplicate key: {key}")
        result[key] = value
    return result


def _read_manifest(repo: Path) -> dict[str, Any]:
    path = repo / MANIFEST_PATH
    if not path.exists() and not path.is_symlink():
        raise AuditError(f"missing {MANIFEST_PATH.as_posix()}")
    if path.is_symlink():
        raise AuditError("manifest must not be a symlink")
    parent = path.parent
    try:
        resolved_parent = parent.resolve(strict=True)
        resolved_path = path.resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise AuditError("manifest path cannot be resolved") from exc
    relative_parent = MANIFEST_PATH.parent.as_posix()
    if not resolved_parent.is_relative_to(repo):
        raise AuditError(f"manifest parent path escapes repository: {relative_parent}")
    if parent.is_symlink():
        raise AuditError(f"manifest parent must not be a symlink: {relative_parent}")
    if not resolved_path.is_relative_to(repo):
        raise AuditError(f"manifest path escapes repository: {MANIFEST_PATH.as_posix()}")
    if not path.is_file():
        raise AuditError("manifest is not a regular file")
    try:
        raw = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        raise AuditError("manifest cannot be read as UTF-8") from exc
    try:
        manifest = json.loads(
            raw,
            object_pairs_hook=partial(
                _reject_duplicate_keys,
                context="manifest",
            ),
        )
    except json.JSONDecodeError as exc:
        raise AuditError("manifest is not valid JSON") from exc
    if not isinstance(manifest, dict):
        raise AuditError("manifest must be a JSON object")
    return manifest


def _validate_manifest(manifest: dict[str, Any]) -> None:
    if set(manifest) - {"graphiti_group_id"} != set(EXPECTED):
        raise AuditError("manifest keys mismatch")
    schema_version = manifest["schema_version"]
    if type(schema_version) is not int or schema_version != 1:
        raise AuditError("schema_version must be integer 1")
    for key in ("project_id", "wiki_root", "agent_sot"):
        expected = EXPECTED[key]
        if not isinstance(manifest[key], str) or manifest[key] != expected:
            raise AuditError(f"{key} must equal {expected!r}")


def _validate_reference(repo: Path, relative: str, kind: str, expected_type: str) -> None:
    path = repo / relative
    try:
        resolved = path.resolve(strict=False)
    except (OSError, RuntimeError) as exc:
        raise AuditError(f"{kind} path cannot be resolved: {relative}") from exc
    if not resolved.is_relative_to(repo):
        raise AuditError(f"{kind} path escapes repository: {relative}")
    valid = resolved.is_dir() if expected_type == "directory" else resolved.is_file()
    if not valid:
        raise AuditError(f"{kind} path is not a {expected_type}: {relative}")


def _read_json(repo: Path, relative: str) -> dict[str, Any]:
    path = repo / relative
    if not path.is_file() or path.is_symlink():
        raise AuditError(f"missing or unsafe {relative}")
    try:
        value = json.loads(
            path.read_text(encoding="utf-8"),
            object_pairs_hook=partial(
                _reject_duplicate_keys,
                context=relative,
            ),
        )
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise AuditError(f"{relative} is not valid JSON") from exc
    if not isinstance(value, dict):
        raise AuditError(f"{relative} must be a JSON object")
    return value


def _validate_checkclear(repo: Path) -> None:
    config = _read_json(repo, ".agents/checkclear.config.json")
    schema_version = config.get("schema_version")
    if type(schema_version) is not int or schema_version != 1:
        raise AuditError("checkclear schema_version must equal 1")
    if config.get("required_stores") != ["local_breadcrumb"]:
        raise AuditError("checkclear required_stores must be local_breadcrumb")
    stores = config.get("stores")
    if not isinstance(stores, dict) or set(stores) != {"local_breadcrumb"}:
        raise AuditError("checkclear stores must be local_breadcrumb")
    local = stores["local_breadcrumb"]
    if not isinstance(local, dict) or local.get("enabled") is not True:
        raise AuditError("checkclear store local_breadcrumb must be enabled")
    if "condition" in local:
        raise AuditError("checkclear store local_breadcrumb must not have condition")
    for key in ("how", "readback"):
        if not isinstance(local.get(key), str) or not local[key].strip():
            raise AuditError(f"checkclear store local_breadcrumb requires nonempty {key}")

    if local.get("path") != ".agents/checkpoints":
        raise AuditError(
            "checkclear local_breadcrumb path must equal '.agents/checkpoints'"
        )
    _validate_reference(
        repo,
        local["path"],
        "checkclear local_breadcrumb",
        "directory",
    )


def _registers_retired_graphiti(servers: dict[str, Any]) -> bool:
    """True when a server is named graphiti or its URL names the retired endpoint."""
    for name, definition in servers.items():
        if name.casefold() == "graphiti":
            return True
        url = definition.get("url") if isinstance(definition, dict) else None
        if isinstance(url, str):
            folded = url.casefold()
            if RETIRED_GRAPHITI_HOST in folded or "graphiti" in folded:
                return True
    return False


def _validate_clients(repo: Path) -> None:
    claude_path = repo / ".mcp.json"
    if claude_path.exists() or claude_path.is_symlink():
        servers = _read_json(repo, ".mcp.json").get("mcpServers")
        if not isinstance(servers, dict):
            raise AuditError(".mcp.json mcpServers must be an object")
        if _registers_retired_graphiti(servers):
            raise AuditError(".mcp.json must not register retired Graphiti")

    config_path = repo / ".codex/config.toml"
    if not config_path.exists() and not config_path.is_symlink():
        return
    if not config_path.is_file() or config_path.is_symlink():
        raise AuditError("missing or unsafe .codex/config.toml")
    try:
        config = tomllib.loads(config_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, tomllib.TOMLDecodeError) as exc:
        raise AuditError(".codex/config.toml is invalid") from exc
    servers = config.get("mcp_servers", {})
    if not isinstance(servers, dict):
        raise AuditError(".codex/config.toml mcp_servers must be a table")
    if _registers_retired_graphiti(servers):
        raise AuditError(".codex/config.toml must not register retired Graphiti")


def audit(repo_arg: str) -> None:
    repo_path = Path(repo_arg).expanduser()
    try:
        repo = repo_path.resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise AuditError(f"repository root does not exist: {repo_arg}") from exc
    if not repo.is_dir():
        raise AuditError(f"repository root is not a directory: {repo_arg}")
    manifest = _read_manifest(repo)
    _validate_manifest(manifest)
    _validate_reference(repo, manifest["wiki_root"], "wiki_root", "directory")
    _validate_reference(repo, manifest["agent_sot"], "agent_sot", "file")
    _validate_checkclear(repo)
    _validate_clients(repo)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", required=True, help="repository root to audit")
    args = parser.parse_args(argv)
    try:
        audit(args.repo)
    except AuditError as exc:
        print(f"BLOCK harness-memory audit: {exc}")
        return 1
    print("PASS harness-memory audit: tiletactician-docs")
    return 0


if __name__ == "__main__":
    sys.exit(main())
