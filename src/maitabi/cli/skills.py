"""Embedded Library Skills shipped with this CLI (Library Skills layout).

The skill directories live inside the installed package at ``.agents/skills``.
They are the single source of truth: updating the CLI updates the skill. The
``skills`` subcommand lists them, links them into a project or ``~/.agents/skills``
and checks for drift. The MCP-owned `maitabi-mcp` skill lives under
``mcp/skills`` and is served over Skills over MCP instead. Must NOT import
fastmcp/mcp/server/mcp.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import sys
from dataclasses import dataclass
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path

DISTRIBUTION = "maitabi"
SKILLS_SOURCE = Path(__file__).resolve().parents[1] / ".agents" / "skills"


@dataclass(frozen=True)
class EmbeddedSkill:
    name: str
    path: Path
    sha256: str

    def to_dict(self) -> dict[str, str]:
        return {"name": self.name, "path": str(self.path), "sha256": self.sha256}


def _digest(directory: Path) -> str:
    digest = hashlib.sha256()
    for item in sorted(path for path in directory.rglob("*") if path.is_file()):
        digest.update(item.relative_to(directory).as_posix().encode())
        digest.update(b"\0")
        digest.update(item.read_bytes())
        digest.update(b"\0")
    return digest.hexdigest()


def embedded_skills() -> list[EmbeddedSkill]:
    """Return the skills bundled inside this installed package."""
    if not SKILLS_SOURCE.is_dir():
        return []
    return [
        EmbeddedSkill(skill_md.parent.name, skill_md.parent, _digest(skill_md.parent))
        for skill_md in sorted(SKILLS_SOURCE.glob("*/SKILL.md"))
    ]


def _package_version() -> str:
    try:
        return version(DISTRIBUTION)
    except PackageNotFoundError:
        return "dev"


def _is_managed_link(link: Path, skill: EmbeddedSkill) -> bool:
    """True when a symlink follows the ``.agents/skills/<name>`` convention."""
    target = Path(os.path.normpath(str(link.resolve(strict=False))))
    return link.name == skill.name and target.parts[-3:] == (".agents", "skills", skill.name)


def _status(link: Path, skill: EmbeddedSkill) -> str:
    if not link.exists() and not link.is_symlink():
        return "new"
    if link.is_symlink():
        target = link.resolve(strict=False)
        if not target.exists():
            return "broken" if _is_managed_link(link, skill) else "conflict"
        if target == skill.path.resolve():
            return "up to date"
        if _is_managed_link(link, skill):
            return "outdated"
        return "conflict"
    if link.is_dir():
        return "up to date (copy)" if _digest(link) == skill.sha256 else "hand-authored"
    return "conflict"


def _targets(args: argparse.Namespace) -> Path:
    if args.global_ and args.target:
        raise ValueError("use either --global or --target, not both")
    if args.global_:
        return Path.home() / ".agents" / "skills"
    if args.target:
        return Path(args.target).expanduser()
    return Path.cwd() / ".agents" / "skills"


def _select(names: list[str] | None) -> list[EmbeddedSkill]:
    skills = embedded_skills()
    if names is None or len(names) == 0:
        return skills
    by_name = {skill.name: skill for skill in skills}
    unknown = [name for name in names if name not in by_name]
    if unknown:
        raise ValueError(f"unknown embedded skill: {', '.join(unknown)} (available: {', '.join(by_name) or 'none'})")
    return [by_name[name] for name in names]


def _symlink(dest: Path, source: Path) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.is_symlink():
        dest.unlink()
    dest.symlink_to(os.path.relpath(source, dest.parent), target_is_directory=True)


def _command_list(args: argparse.Namespace) -> int:
    skills = embedded_skills()
    if args.json:
        payload = {
            "command": DISTRIBUTION,
            "version": _package_version(),
            "skills": [skill.to_dict() for skill in skills],
        }
        print(json.dumps(payload, indent=2))
        return 0
    for skill in skills:
        print(f"{skill.name}\t{skill.path}")
    return 0


def _command_path(args: argparse.Namespace) -> int:
    try:
        skill = _select([args.name])[0]
    except ValueError as exc:
        print(f"{DISTRIBUTION}: {exc}", file=sys.stderr)
        return 1
    print(skill.path)
    return 0


def _command_install(args: argparse.Namespace) -> int:
    try:
        target = _targets(args)
        skills = _select(args.skill)
    except ValueError as exc:
        print(f"{DISTRIBUTION}: {exc}", file=sys.stderr)
        return 2
    return_code = 0
    for skill in skills:
        dest = target / skill.name
        state = _status(dest, skill)
        if state.startswith("up to date"):
            print(f"{skill.name}: {state}")
        elif state in {"new", "outdated", "broken"}:
            if args.copy:
                if dest.is_symlink():
                    dest.unlink()
                shutil.copytree(skill.path, dest)
                print(f"{skill.name}: copied")
            else:
                _symlink(dest, skill.path)
                print(f"{skill.name}: {'linked' if state == 'new' else 'repaired'}")
        else:
            print(f"{skill.name}: {state}; refusing to overwrite {dest}", file=sys.stderr)
            return_code = 1
    return return_code


def _command_check(args: argparse.Namespace) -> int:
    try:
        target = _targets(args)
    except ValueError as exc:
        print(f"{DISTRIBUTION}: {exc}", file=sys.stderr)
        return 2
    statuses = [{"name": skill.name, "status": _status(target / skill.name, skill)} for skill in embedded_skills()]
    if args.json:
        payload = {
            "command": DISTRIBUTION,
            "version": _package_version(),
            "target": str(target),
            "skills": statuses,
        }
        print(json.dumps(payload, indent=2))
    else:
        for item in statuses:
            print(f"{item['name']}: {item['status']}")
    return 0 if all(str(item["status"]).startswith("up to date") for item in statuses) else 1


def _command_remove(args: argparse.Namespace) -> int:
    try:
        target = _targets(args)
    except ValueError as exc:
        print(f"{DISTRIBUTION}: {exc}", file=sys.stderr)
        return 2
    return_code = 0
    for skill in embedded_skills():
        dest = target / skill.name
        if dest.is_symlink() and _is_managed_link(dest, skill):
            dest.unlink()
            print(f"{skill.name}: removed")
        elif dest.exists() or dest.is_symlink():
            print(f"{skill.name}: not managed (left in place)", file=sys.stderr)
            return_code = 1
    return return_code


def _add_target_options(parser: argparse.ArgumentParser) -> None:
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--global", dest="global_", action="store_true", help="use ~/.agents/skills")
    group.add_argument(
        "--target",
        metavar="DIR",
        default=None,
        help="skills directory to manage (default: ./.agents/skills)",
    )


def add_arguments(parser: argparse.ArgumentParser) -> None:
    """Add the ``skills`` subcommand tree to a top-level parser."""
    sub = parser.add_subparsers(dest="skills_command", metavar="SKILLS_COMMAND", required=True)

    list_parser = sub.add_parser("list", help="list the skills embedded in this command")
    list_parser.add_argument("--json", action="store_true", help="print JSON")
    list_parser.set_defaults(func=_command_list)

    path_parser = sub.add_parser("path", help="print the installed path of one embedded skill")
    path_parser.add_argument("name", help="skill id")
    path_parser.set_defaults(func=_command_path)

    install_parser = sub.add_parser("install", help="symlink the embedded skills into a skills directory")
    install_parser.add_argument("-s", "--skill", action="append", metavar="NAME", help="only this skill (repeatable)")
    install_parser.add_argument("--copy", action="store_true", help="copy instead of symlink")
    _add_target_options(install_parser)
    install_parser.set_defaults(func=_command_install)

    check_parser = sub.add_parser("check", help="check whether the embedded skills are linked and current")
    check_parser.add_argument("--json", action="store_true", help="print JSON")
    _add_target_options(check_parser)
    check_parser.set_defaults(func=_command_check)

    remove_parser = sub.add_parser("remove", help="remove only the symlinks managed by this command")
    _add_target_options(remove_parser)
    remove_parser.set_defaults(func=_command_remove)


def run(args: argparse.Namespace) -> int:
    """Dispatch the selected ``skills`` subcommand."""
    handler = getattr(args, "func", None)
    if handler is None:
        return 2
    return int(handler(args))
