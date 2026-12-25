"""Serve the MCP-owned `maitabi-mcp` skill via Skills over MCP (SEP-2640).

`maitabi-mcp` is an MCP skill, not a Library Skill: it lives in
`src/maitabi/mcp/skills/maitabi-mcp/` and is served to MCP clients rather than
linked into `~/.agents/skills` by `maitabi skills`.

The MCP Python SDK 1.x predates SEP-2640, so this module adds the extension on
top of FastMCP's low-level server: it widens the client/server union types with
the three extension methods (`skills/list`, `skills/get`,
`resources/directory/read`), registers the skill's files as ordinary MCP
resources under `skill://maitabi-mcp/...`, and advertises
`io.modelcontextprotocol/skills` with `directoryRead: true`.

The packaged skill directory (`src/maitabi/mcp/skills/maitabi-mcp`) is the
single source of truth; digests, sizes and frontmatter are computed from those
bytes at server startup.
"""

from __future__ import annotations

import hashlib
import json
import mimetypes
import re
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any, Literal, cast
from urllib.parse import quote

import mcp.types as mt
import yaml
from fastmcp import FastMCP
from fastmcp.resources import BinaryResource, TextResource
from mcp.server.lowlevel.server import NotificationOptions
from mcp.shared.exceptions import McpError
from pydantic import AnyUrl, BaseModel, RootModel

SKILLS_EXTENSION_ID = "io.modelcontextprotocol/skills"
SKILLS_SOURCE = Path(__file__).resolve().parent / "skills"
# The MCP-owned skill is not a Library Skill and is not installed by `maitabi skills`.
SERVED_SKILLS = ("maitabi-mcp",)

_SKILL_NAME = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
_FRONTMATTER = re.compile(r"\A---[ \t]*\r?\n(.*?)^---[ \t]*\r?$", re.DOTALL | re.MULTILINE)
_MIME_TYPES = {**mimetypes.MimeTypes().types_map[True], ".md": "text/markdown"}


class SkillResourceEntry(BaseModel):
    """One file in a skill's manifest: `{uri, digest, size}`."""

    uri: str
    digest: str
    size: int


class SkillEntry(BaseModel):
    """A SEP-2640 skill entry returned by `skills/list` and `skills/get`."""

    uri: str
    frontmatter: dict[str, Any]
    resources: list[SkillResourceEntry]


class _CompleteResult(mt.Result):
    """Result fields shared by the cacheable SEP-2640 methods."""

    resultType: Literal["complete"] = "complete"
    ttlMs: int = 0
    cacheScope: Literal["public", "private"] = "private"


class ListSkillsResult(_CompleteResult):
    skills: list[SkillEntry]


class GetSkillResult(_CompleteResult):
    skill: SkillEntry


class ReadResourceDirectoryResult(_CompleteResult):
    resources: list[mt.Resource]


class ListSkillsParams(mt.PaginatedRequestParams):
    pass


class GetSkillParams(mt.RequestParams):
    uri: str


class ReadResourceDirectoryParams(mt.PaginatedRequestParams):
    uri: str


class ListSkillsRequest(mt.Request[ListSkillsParams | None, Literal["skills/list"]]):
    method: Literal["skills/list"] = "skills/list"
    params: ListSkillsParams | None = None


class GetSkillRequest(mt.Request[GetSkillParams, Literal["skills/get"]]):
    method: Literal["skills/get"] = "skills/get"
    params: GetSkillParams


class ReadResourceDirectoryRequest(mt.Request[ReadResourceDirectoryParams, Literal["resources/directory/read"]]):
    method: Literal["resources/directory/read"] = "resources/directory/read"
    params: ReadResourceDirectoryParams


@dataclass(frozen=True)
class SkillFile:
    relative: PurePosixPath
    content: bytes
    mime_type: str
    is_text: bool


@dataclass(frozen=True)
class Skill:
    name: str
    frontmatter: dict[str, Any]
    files: tuple[SkillFile, ...]

    @property
    def uri(self) -> str:
        return _skill_uri(self.name, ("SKILL.md",))

    @property
    def description(self) -> str:
        return cast("str", self.frontmatter["description"])

    def entry(self) -> SkillEntry:
        return SkillEntry(
            uri=self.uri,
            frontmatter=self.frontmatter,
            resources=[
                SkillResourceEntry(
                    uri=_skill_uri(self.name, file.relative.parts),
                    digest=f"sha256:{hashlib.sha256(file.content).hexdigest()}",
                    size=len(file.content),
                )
                for file in self.files
            ],
        )


def _skill_uri(name: str, parts: tuple[str, ...] = ()) -> str:
    authority = quote(name, safe="")
    if not parts:
        return f"skill://{authority}"
    encoded = "/".join(quote(part, safe="") for part in parts)
    return f"skill://{authority}/{encoded}"


def _is_text(content: bytes) -> bool:
    if b"\0" in content:
        return False
    try:
        content.decode("utf-8")
    except UnicodeDecodeError:
        return False
    return True


def _parse_frontmatter(content: bytes) -> dict[str, Any]:
    try:
        text = content.decode("utf-8").removeprefix("\ufeff")
    except UnicodeDecodeError as exc:
        raise ValueError("SKILL.md must be UTF-8") from exc
    match = _FRONTMATTER.match(text)
    if match is None:
        raise ValueError("SKILL.md must start with YAML frontmatter between two '---' lines")
    try:
        parsed = yaml.safe_load(match.group(1))
    except yaml.YAMLError as exc:
        raise ValueError(f"SKILL.md frontmatter is not valid YAML: {exc}") from exc
    if not isinstance(parsed, dict):
        raise ValueError("SKILL.md frontmatter must be a YAML mapping")
    try:
        json.dumps(parsed)
    except (TypeError, ValueError) as exc:
        raise ValueError("SKILL.md frontmatter must be JSON-serializable") from exc
    return cast("dict[str, Any]", parsed)


def _load_skill(directory: Path) -> Skill:
    name = directory.name
    if not _SKILL_NAME.fullmatch(name):
        raise ValueError(f"invalid skill directory name: {name!r}")
    skill_md = directory / "SKILL.md"
    if not skill_md.is_file():
        raise ValueError(f"embedded skill is missing SKILL.md: {directory}")
    frontmatter = _parse_frontmatter(skill_md.read_bytes())
    if frontmatter.get("name") != name:
        raise ValueError(f"{skill_md}: frontmatter name must be {name!r}")
    description = frontmatter.get("description")
    if not isinstance(description, str) or not 1 <= len(description) <= 1024:
        raise ValueError(f"{skill_md}: description must contain 1 to 1024 characters")

    files: list[SkillFile] = []
    for path in sorted(p for p in directory.rglob("*") if p.is_file()):
        relative = PurePosixPath(path.relative_to(directory).as_posix())
        if any(part.startswith(".") or part == "__pycache__" for part in relative.parts):
            continue
        content = path.read_bytes()
        is_text = _is_text(content)
        mime_type = _MIME_TYPES.get(relative.suffix.lower(), "text/plain" if is_text else "application/octet-stream")
        files.append(SkillFile(relative=relative, content=content, mime_type=mime_type, is_text=is_text))
    if not any(file.relative == PurePosixPath("SKILL.md") for file in files):
        raise ValueError(f"embedded skill is missing SKILL.md: {directory}")
    return Skill(name=name, frontmatter=frontmatter, files=tuple(files))


def _load_served_skills() -> list[Skill]:
    skills: list[Skill] = []
    for name in SERVED_SKILLS:
        directory = SKILLS_SOURCE / name
        if not directory.is_dir():
            raise RuntimeError(f"embedded skill missing from package: {name}")
        skills.append(_load_skill(directory))
    return skills


def _register_skill_resources(server: FastMCP, skill: Skill) -> None:
    for file in skill.files:
        uri = _skill_uri(skill.name, file.relative.parts)
        is_skill_md = file.relative == PurePosixPath("SKILL.md")
        name = skill.name if is_skill_md else f"{skill.name}/{file.relative.as_posix()}"
        description = skill.description if is_skill_md else None
        if file.is_text:
            server.add_resource(
                TextResource(
                    uri=uri,
                    name=name,
                    description=description,
                    mime_type=file.mime_type,
                    text=file.content.decode("utf-8"),
                )
            )
        else:
            server.add_resource(
                BinaryResource(
                    uri=uri,
                    name=name,
                    description=description,
                    mime_type=file.mime_type,
                    data=file.content,
                )
            )


def _build_directories(skills: list[Skill]) -> dict[str, list[mt.Resource]]:
    directories: dict[str, dict[str, mt.Resource]] = {}
    for skill in skills:
        for file in skill.files:
            parts = file.relative.parts
            for depth in range(len(parts)):
                directory_uri = _skill_uri(skill.name, parts[:depth])
                child_parts = parts[: depth + 1]
                child_uri = _skill_uri(skill.name, child_parts)
                if depth + 1 == len(parts):
                    if file.relative == PurePosixPath("SKILL.md"):
                        child = mt.Resource(
                            uri=AnyUrl(child_uri),
                            name=skill.name,
                            description=skill.description,
                            mimeType=file.mime_type,
                        )
                    else:
                        child = mt.Resource(
                            uri=AnyUrl(child_uri),
                            name=child_parts[-1],
                            mimeType=file.mime_type,
                        )
                else:
                    child = mt.Resource(
                        uri=AnyUrl(child_uri),
                        name=child_parts[-1],
                        mimeType="inode/directory",
                    )
                directories.setdefault(directory_uri, {})[child_uri] = child
    return {
        uri: sorted(children.values(), key=lambda resource: str(resource.uri)) for uri, children in directories.items()
    }


def _make_server_result(result: BaseModel) -> mt.ServerResult:
    result_class: Any = mt.ServerResult
    return cast("mt.ServerResult", result_class(result))


def _install_extended_types() -> None:
    """Teach mcp.types about the SEP-2640 request/result methods (SDK 1.x has no extensions)."""
    if getattr(mt, "_maitabi_skills_types_installed", False):
        return
    client_type = mt.ClientRequestType | ListSkillsRequest | GetSkillRequest | ReadResourceDirectoryRequest

    class ExtendedClientRequest(RootModel[client_type]):
        pass

    server_type = ListSkillsResult | GetSkillResult | ReadResourceDirectoryResult | mt.ServerResultType

    class ExtendedServerResult(RootModel[server_type]):
        pass

    patched: dict[str, object] = {
        "ClientRequestType": client_type,
        "ClientRequest": ExtendedClientRequest,
        "ServerResultType": server_type,
        "ServerResult": ExtendedServerResult,
        "_maitabi_skills_types_installed": True,
    }
    for attribute, value in patched.items():
        setattr(mt, attribute, value)


def _advertise_skills_extension(server: FastMCP) -> None:
    low_level = server._mcp_server
    original_get_capabilities = low_level.get_capabilities

    def get_capabilities(
        notification_options: NotificationOptions,
        experimental_capabilities: dict[str, dict[str, Any]],
    ) -> mt.ServerCapabilities:
        capabilities = original_get_capabilities(notification_options, experimental_capabilities)
        extra = dict(capabilities.model_extra or {})
        existing = extra.get("extensions")
        extensions: dict[str, Any] = dict(existing) if isinstance(existing, dict) else {}
        extensions[SKILLS_EXTENSION_ID] = {"directoryRead": True}
        return capabilities.model_copy(update={"extensions": extensions})

    setattr(low_level, "get_capabilities", get_capabilities)  # noqa: B010


def _unknown(kind: str, uri: str) -> McpError:
    return McpError(mt.ErrorData(code=mt.INVALID_PARAMS, message=f"Unknown {kind}: {uri}", data={"uri": uri}))


def register_skills(server: FastMCP) -> None:
    """Attach the embedded MCP skill as resources and SEP-2640 methods to `server`."""
    _install_extended_types()
    skills = _load_served_skills()
    skills_by_uri = {skill.uri: skill for skill in skills}
    directories = _build_directories(skills)
    for skill in skills:
        _register_skill_resources(server, skill)

    async def handle_list_skills(_request: ListSkillsRequest) -> mt.ServerResult:
        return _make_server_result(ListSkillsResult(skills=[skill.entry() for skill in skills]))

    async def handle_get_skill(request: GetSkillRequest) -> mt.ServerResult:
        uri = request.params.uri
        skill = skills_by_uri.get(uri)
        if skill is None:
            raise _unknown("skill", uri)
        return _make_server_result(GetSkillResult(skill=skill.entry()))

    async def handle_read_directory(request: ReadResourceDirectoryRequest) -> mt.ServerResult:
        uri = request.params.uri
        children = directories.get(uri)
        if children is None:
            raise _unknown("directory", uri)
        return _make_server_result(ReadResourceDirectoryResult(resources=children))

    server._mcp_server.request_handlers[ListSkillsRequest] = handle_list_skills
    server._mcp_server.request_handlers[GetSkillRequest] = handle_get_skill
    server._mcp_server.request_handlers[ReadResourceDirectoryRequest] = handle_read_directory
    _advertise_skills_extension(server)
