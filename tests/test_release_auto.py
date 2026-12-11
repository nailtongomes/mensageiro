"""Executa o preparador real do release para os disparos automático, manual e por tag."""

import os
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize(
    ("event", "ref", "existing_tag", "expected", "run"),
    [
        ("push", "refs/heads/main", False, 0, "true"),
        ("push", "refs/heads/main", True, 0, "false"),
        ("workflow_dispatch", "refs/heads/main", False, 0, "true"),
        ("workflow_dispatch", "refs/heads/main", True, 1, None),
        ("workflow_dispatch", "refs/heads/feature", False, 1, None),
        ("push", "refs/tags/v1.8.0", True, 0, "true"),
        ("push", "refs/tags/v1.9.0", False, 1, None),
    ],
)
def test_release_preparation(tmp_path, event, ref, existing_tag, expected, run):
    workflow = yaml.safe_load((ROOT / ".github/workflows/release.yml").read_text())
    script = next(
        step["run"] for step in workflow["jobs"]["prepare"]["steps"] if step.get("id") == "v"
    )
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    (tmp_path / "pyproject.toml").write_text('[project]\nversion = "1.8.0"\n')
    (tmp_path / "CHANGELOG.md").write_text("## [1.8.0]\n")
    subprocess.run(["git", "add", "."], cwd=tmp_path, check=True)
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=Teste",
            "-c",
            "user.email=teste@example.com",
            "commit",
            "-qm",
            "versão",
        ],
        cwd=tmp_path,
        check=True,
    )
    sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=tmp_path, text=True).strip()
    if existing_tag:
        subprocess.run(["git", "tag", "v1.8.0"], cwd=tmp_path, check=True)
    output = tmp_path / "output"
    output.touch()
    result = subprocess.run(
        ["bash", "-c", script],
        cwd=tmp_path,
        text=True,
        capture_output=True,
        env={
            **os.environ,
            "EVENT": event,
            "GITHUB_REF": ref,
            "GITHUB_REF_NAME": ref.rsplit("/", 1)[-1],
            "GITHUB_SHA": sha,
            "GITHUB_OUTPUT": str(output),
            "GITHUB_STEP_SUMMARY": str(tmp_path / "summary"),
        },
    )
    assert result.returncode == expected, result.stdout + result.stderr
    values = dict(line.split("=", 1) for line in output.read_text().splitlines())
    if run is not None:
        assert values["release"] == run
    if run == "true":
        assert values["tag"] == "v1.8.0" and values["sha"] == sha
