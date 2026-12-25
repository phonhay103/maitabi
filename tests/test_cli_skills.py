"""Tests for the agent skills embedded in the maitabi package."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from maitabi.cli.main import main
from maitabi.cli.skills import embedded_skills

EXPECTED = {"maitabi-bus-extractor", "maitabi-cli"}


def test_embedded_skills_are_in_package() -> None:
    found = embedded_skills()
    assert {skill.name for skill in found} == EXPECTED
    for skill in found:
        assert (skill.path / "SKILL.md").is_file()
        assert (skill.path / "references" / "filter-mapping.md").is_file()
        assert len(skill.sha256) == 64


def test_skills_list_json(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["skills", "list", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["command"] == "maitabi"
    assert {item["name"] for item in payload["skills"]} == EXPECTED


def test_skills_path(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["skills", "path", "maitabi-cli"]) == 0
    printed = Path(capsys.readouterr().out.strip())
    assert printed.name == "maitabi-cli"
    assert (printed / "SKILL.md").is_file()
    assert main(["skills", "path", "missing"]) == 1
    assert main(["skills", "path", "maitabi-mcp"]) == 1


def test_skills_install_check_remove(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    target = tmp_path / ".agents" / "skills"
    assert main(["skills", "check", "--target", str(target)]) == 1
    assert main(["skills", "install", "--target", str(target)]) == 0
    for name in EXPECTED:
        link = target / name
        assert link.is_symlink()
        assert (link / "SKILL.md").is_file()
    assert main(["skills", "check", "--target", str(target)]) == 0
    assert main(["skills", "remove", "--target", str(target)]) == 0
    assert not any((target / name).exists() for name in EXPECTED)
    capsys.readouterr()
    assert main(["skills", "remove", "--target", str(target)]) == 0


def test_skills_install_global(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    assert main(["skills", "install", "--global"]) == 0
    target = tmp_path / ".agents" / "skills"
    assert all((target / name).is_symlink() for name in EXPECTED)
    assert main(["skills", "check", "--global"]) == 0
    assert main(["skills", "remove", "--global"]) == 0


def test_skills_install_refuses_hand_authored(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    target = tmp_path / "skills"
    name = sorted(EXPECTED)[0]
    authored = target / name
    authored.mkdir(parents=True)
    marker = authored / "SKILL.md"
    marker.write_text("hand authored", encoding="utf-8")
    assert main(["skills", "install", "--target", str(target)]) == 1
    assert marker.read_text(encoding="utf-8") == "hand authored"
    assert not authored.is_symlink()
    assert "hand-authored" in capsys.readouterr().err
    assert main(["skills", "remove", "--target", str(target)]) == 1
    assert marker.is_file()


def test_skills_install_repairs_broken_link(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    target = tmp_path / ".agents" / "skills"
    target.mkdir(parents=True)
    name = "maitabi-cli"
    broken = target / name
    broken.symlink_to(tmp_path / "missing" / ".agents" / "skills" / name)
    assert main(["skills", "check", "--target", str(target)]) == 1
    assert "broken" in capsys.readouterr().out
    assert main(["skills", "install", "--target", str(target)]) == 0
    assert broken.is_symlink()
    assert (broken / "SKILL.md").is_file()
    assert main(["skills", "check", "--target", str(target)]) == 0


def test_skills_install_copy_is_checked_but_remove_leaves_it(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    target = tmp_path / ".agents" / "skills"
    assert main(["skills", "install", "--target", str(target), "--copy"]) == 0
    for name in EXPECTED:
        assert (target / name).is_dir()
        assert not (target / name).is_symlink()
        assert (target / name / "SKILL.md").is_file()
    assert main(["skills", "check", "--target", str(target)]) == 0
    capsys.readouterr()
    assert main(["skills", "remove", "--target", str(target)]) == 1
    assert all((target / name).is_dir() for name in EXPECTED)


def test_skills_accepts_relative_target(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    target = Path("custom-skills")
    assert main(["skills", "install", "--target", str(target)]) == 0
    assert (tmp_path / target / "maitabi-cli").is_symlink()
    assert os.readlink(tmp_path / target / "maitabi-cli").startswith("..")
