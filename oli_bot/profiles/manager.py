import os
from pathlib import Path
from typing import List
import logging

from ..models import ProfileData
from .schema import (
    ProfileManifest,
    auto_generate_manifest,
    load_profile_manifest,
    dump_profile_manifest,
)
from .permissions import ProfilePermissionEnforcer

logger = logging.getLogger(__name__)


class ProfileManager:
    """Manages Agent profiles with manifest support, layering, and permission enforcement."""

    def __init__(self, profiles_dir: str = None):
        if not profiles_dir:
            self.profiles_dir: Path = Path(os.path.abspath(os.path.dirname(__file__)))
        else:
            self.profiles_dir = Path(profiles_dir)

    def list_profiles(self) -> List[str]:
        if not self.profiles_dir.is_dir():
            return []
        ignore_dirs = ["__pycache__"]
        return sorted(
            d.name
            for d in self.profiles_dir.iterdir()
            if d.is_dir() and d.name not in ignore_dirs
        )

    def load_profile(self, name: str, _visited: set[str] | None = None) -> ProfileData:
        profile_dir = Path.joinpath(self.profiles_dir, name)
        if not profile_dir.is_dir():
            raise ValueError(f"Profile directory '{name}' not found at {profile_dir}")

        _visited = _visited or set()
        if name in _visited:
            raise ValueError(f"Circular profile base reference detected for '{name}'")
        _visited.add(name)

        manifest = self._ensure_manifest(name)

        base_data = None
        if manifest.base is not None:
            base_data = self.load_profile(manifest.base, _visited=_visited)

        content = self._load_profile_content(name, base_data)

        if base_data is not None:
            enforcer = ProfilePermissionEnforcer.merge(
                manifest, base_enforcer=base_data.permission_enforcer
            )
        else:
            enforcer = ProfilePermissionEnforcer(manifest)

        return ProfileData(
            system_prompt=content,
            manifest=manifest,
            permission_enforcer=enforcer,
        )

    def _load_profile_content(
        self, name: str, base_data: ProfileData | None = None
    ) -> str:
        content = ""
        if base_data is not None:
            content = base_data.system_prompt

        agents_path = Path.joinpath(self.profiles_dir, name, "AGENTS.md")
        if agents_path.is_file():
            if content:
                content += "\n\n"
            content += agents_path.read_text(encoding="utf-8")

        skills_path = Path.joinpath(self.profiles_dir, name, "SKILLS.md")
        if skills_path.is_file():
            content += "\n\n## Skills / Additional Guidance\n\n"
            content += skills_path.read_text(encoding="utf-8")

        return content

    def _ensure_manifest(self, name: str) -> ProfileManifest:
        manifest_path = Path.joinpath(self.profiles_dir, name, "profile.json")
        if manifest_path.is_file():
            return load_profile_manifest(manifest_path)

        is_default = name == "default"
        manifest = auto_generate_manifest(name, is_default=is_default)
        dump_profile_manifest(manifest, manifest_path)
        logger.info("Auto-generated profile.json for profile '%s'", name)
        return manifest

    def profile_exists(self, name: str) -> bool:
        return (self.profiles_dir / name / "AGENTS.md").is_file()

    def create_profile(self, name: str, content: str) -> Path:
        profile_dir = Path.joinpath(self.profiles_dir, name)
        profile_dir.mkdir(parents=True, exist_ok=False)
        agends_path = Path.joinpath(profile_dir, "AGENTS.md")
        agends_path.write_text(content, encoding="utf-8")
        manifest = auto_generate_manifest(name)
        dump_profile_manifest(manifest, Path.joinpath(profile_dir, "profile.json"))
        return agends_path

    def allow_mcp_server(self, profile_name: str, server_name: str) -> ProfileManifest:
        """Add an MCP server tool-pattern to a profile's allow list and persist it.

        The pattern uses the MCP tool naming convention ``<server>__*``.
        Returns the updated manifest. Raises ValueError if the profile has no
        manifest directory.
        """
        pattern = f"{server_name}__*"
        profile_dir = Path.joinpath(self.profiles_dir, profile_name)
        manifest_path = Path.joinpath(profile_dir, "profile.json")
        if not profile_dir.is_dir():
            raise ValueError(f"Profile directory '{profile_name}' not found at {profile_dir}")

        if manifest_path.is_file():
            manifest = load_profile_manifest(manifest_path)
        else:
            is_default = profile_name == "default"
            manifest = auto_generate_manifest(profile_name, is_default=is_default)

        allow = list(manifest.permissions.allow_tools)
        deny = list(manifest.permissions.deny_tools)

        # If already allowed (exact or wildcard that covers it), don't duplicate.
        if pattern not in allow:
            # Common case: profile allows all builtin tools but has no MCP wildcard;
            # adding the specific server pattern is enough. Avoid adding when a
            # broader pattern like '*__*' or '*' already exists.
            covered = any(
                p in ("*", f"{server_name}__*", "*__*") for p in allow
            )
            if not covered:
                allow.append(pattern)

        # Remove an exact deny for this server pattern if present (user is opting in).
        deny = [p for p in deny if p != pattern]

        manifest.permissions.allow_tools = allow
        manifest.permissions.deny_tools = deny
        dump_profile_manifest(manifest, manifest_path)
        return manifest
