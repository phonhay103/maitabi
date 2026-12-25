"""Wire-level tests for Skills over MCP (SEP-2640) on the real MCP server.

The client speaks raw JSON-RPC over stdio, so the assertions see the exact wire
messages an external host receives rather than sharing the server's patched
in-process mcp.types models.
"""

from __future__ import annotations

import hashlib
import json
import select
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml

SKILLS = Path(__file__).resolve().parents[1] / "src" / "maitabi" / ".agents" / "skills"
SKILL_NAME = "maitabi-mcp"
SKILL_DIR = SKILLS / SKILL_NAME
SKILL_URI = f"skill://{SKILL_NAME}/SKILL.md"
FILTER_URI = f"skill://{SKILL_NAME}/references/filter-mapping.md"


class StdioServer:
    """Minimal raw JSON-RPC client for `python -m maitabi.mcp.server`."""

    def __init__(self) -> None:
        self.proc = subprocess.Popen(
            [sys.executable, "-m", "maitabi.mcp.server"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
        )
        self._id = 0
        self.initialization = self.request(
            "initialize",
            {
                "protocolVersion": "2025-11-25",
                "capabilities": {},
                "clientInfo": {"name": "pytest", "version": "1"},
            },
        )
        self.notify("notifications/initialized")

    def notify(self, method: str, params: dict[str, Any] | None = None) -> None:
        message: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            message["params"] = params
        self._write(message)

    def request(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        self._id += 1
        message: dict[str, Any] = {"jsonrpc": "2.0", "id": self._id, "method": method}
        if params is not None:
            message["params"] = params
        self._write(message)
        while True:
            response = self._read()
            if response.get("id") == self._id:
                return response

    def _write(self, message: dict[str, Any]) -> None:
        assert self.proc.stdin is not None
        self.proc.stdin.write(json.dumps(message) + "\n")
        self.proc.stdin.flush()

    def _read(self) -> dict[str, Any]:
        assert self.proc.stdout is not None
        ready, _, _ = select.select([self.proc.stdout], [], [], 10)
        if not ready:
            self.close()
            raise AssertionError("timed out waiting for MCP server")
        line = self.proc.stdout.readline()
        if not line:
            stderr = self.proc.stderr.read() if self.proc.stderr else ""
            self.close()
            raise AssertionError(f"MCP server closed early: {stderr}")
        return json.loads(line)

    def close(self) -> None:
        if self.proc.poll() is None:
            if self.proc.stdin is not None:
                self.proc.stdin.close()
            self.proc.terminate()
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=5)


@pytest.fixture
def client() -> StdioServer:
    server = StdioServer()
    try:
        yield server
    finally:
        server.close()


def _expected_files() -> dict[str, bytes]:
    return {
        f"skill://{SKILL_NAME}/{path.relative_to(SKILL_DIR).as_posix()}": path.read_bytes()
        for path in sorted(SKILL_DIR.rglob("*"))
        if path.is_file() and "__pycache__" not in path.parts
    }


def _expected_frontmatter() -> dict[str, Any]:
    text = (SKILL_DIR / "SKILL.md").read_text(encoding="utf-8").removeprefix("\ufeff")
    _, frontmatter, _ = text.split("---", 2)
    return yaml.safe_load(frontmatter)


def test_initialize_advertises_resources_and_skills_extension(client: StdioServer) -> None:
    result = client.initialization["result"]
    capabilities = result["capabilities"]
    assert "resources" in capabilities
    assert capabilities["extensions"]["io.modelcontextprotocol/skills"] == {"directoryRead": True}
    assert SKILL_URI in result["instructions"]


def test_skills_list_manifest_matches_embedded_files(client: StdioServer) -> None:
    result = client.request("skills/list", {})["result"]
    assert result["resultType"] == "complete"
    assert result["ttlMs"] >= 0
    assert result["cacheScope"] in {"public", "private"}
    assert len(result["skills"]) == 1

    skill = result["skills"][0]
    assert skill["uri"] == SKILL_URI
    assert skill["frontmatter"] == _expected_frontmatter()
    assert skill["frontmatter"]["name"] == SKILL_NAME

    expected = _expected_files()
    entries = skill["resources"]
    assert len(entries) == len(expected)
    by_uri = {entry["uri"]: entry for entry in entries}
    assert set(by_uri) == set(expected)
    assert SKILL_URI in by_uri
    for uri, content in expected.items():
        assert by_uri[uri]["digest"] == f"sha256:{hashlib.sha256(content).hexdigest()}"
        assert by_uri[uri]["size"] == len(content)


def test_skills_get_returns_the_entry_and_errors_on_unknown(client: StdioServer) -> None:
    listed = client.request("skills/list", {})["result"]["skills"][0]
    result = client.request("skills/get", {"uri": SKILL_URI})["result"]
    assert result["resultType"] == "complete"
    assert result["skill"] == listed

    for uri in ("skill://nope/SKILL.md", FILTER_URI, f"skill://{SKILL_NAME}"):
        response = client.request("skills/get", {"uri": uri})
        assert response["error"]["code"] == -32602
        assert response["error"]["data"]["uri"] == uri


def test_resources_list_and_read_serve_skill_files(client: StdioServer) -> None:
    resources = client.request("resources/list", {})["result"]["resources"]
    expected = _expected_files()
    by_uri = {resource["uri"]: resource for resource in resources}
    assert set(by_uri) == set(expected)

    skill_resource = by_uri[SKILL_URI]
    assert skill_resource["name"] == SKILL_NAME
    assert skill_resource["mimeType"] == "text/markdown"
    assert skill_resource["description"] == _expected_frontmatter()["description"]
    assert by_uri[FILTER_URI]["mimeType"] == "text/markdown"

    for uri in (SKILL_URI, FILTER_URI):
        contents = client.request("resources/read", {"uri": uri})["result"]["contents"]
        assert len(contents) == 1
        assert contents[0]["uri"] == uri
        assert contents[0]["mimeType"] == "text/markdown"
        assert contents[0]["text"] == expected[uri].decode("utf-8")


def test_resources_directory_read_lists_direct_children(client: StdioServer) -> None:
    root_uri = f"skill://{SKILL_NAME}"
    root = client.request("resources/directory/read", {"uri": root_uri})["result"]
    assert root["resultType"] == "complete"
    root_by_uri = {resource["uri"]: resource for resource in root["resources"]}
    assert set(root_by_uri) == {SKILL_URI, f"skill://{SKILL_NAME}/references"}
    assert root_by_uri[SKILL_URI]["name"] == SKILL_NAME
    assert root_by_uri[SKILL_URI]["mimeType"] == "text/markdown"
    assert root_by_uri[SKILL_URI]["description"] == _expected_frontmatter()["description"]
    assert root_by_uri[f"skill://{SKILL_NAME}/references"]["name"] == "references"
    assert root_by_uri[f"skill://{SKILL_NAME}/references"]["mimeType"] == "inode/directory"

    refs = client.request("resources/directory/read", {"uri": f"skill://{SKILL_NAME}/references"})["result"]
    assert [(resource["uri"], resource["name"], resource["mimeType"]) for resource in refs["resources"]] == [
        (FILTER_URI, "filter-mapping.md", "text/markdown")
    ]

    for uri in (SKILL_URI, f"{root_uri}/references/", "skill://nope", "skill://nope/references"):
        response = client.request("resources/directory/read", {"uri": uri})
        assert response["error"]["code"] == -32602
        assert response["error"]["data"]["uri"] == uri
