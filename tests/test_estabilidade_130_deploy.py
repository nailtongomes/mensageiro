"""Estabilidade 1.3.0, parte de deploy: Caddy, compose, Dockerfile e workflows.

Conferências estáticas: falham se alguém desfaz uma das correções sem perceber.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
CADDYFILES = ("deploy/Caddyfile", "deploy/Caddyfile.postgres")
WORKFLOWS = sorted((ROOT / ".github" / "workflows").glob("*.yml"))


def services(name: str) -> dict[str, Any]:
    return dict(yaml.safe_load((ROOT / name).read_text())["services"])


# ---------------------------------------------------------------- Caddy
@pytest.mark.parametrize("name", CADDYFILES)
def test_caddy_retries_while_the_app_restarts(name: str) -> None:
    """Num reinício a porta fica fechada por alguns segundos: o Caddy repete em vez de 502."""
    text = (ROOT / name).read_text()
    block = text.split("reverse_proxy ", 1)[1].split("\n\t}", 1)[0]
    assert re.search(r"\blb_try_duration\s+30s\b", block)
    assert re.search(r"\blb_try_interval\s+250ms\b", block)


def _duration(value: str) -> float:
    number, unit = re.fullmatch(r"(\d+)(ms|s|m)", value).groups()  # type: ignore[union-attr]
    return int(number) * {"ms": 0.001, "s": 1, "m": 60}[unit]


@pytest.mark.parametrize("name", CADDYFILES)
def test_caddy_has_server_timeouts(name: str) -> None:
    """Issue #22: sem prazo para o cabeçalho, conexões lentas derrubavam o uvicorn (503)."""
    text = (ROOT / name).read_text()
    global_options = text.split("\n{\n", 1)[1].split("\n}\n", 1)[0]
    timeouts = global_options.split("servers {", 1)[1].split("timeouts {", 1)[1].split("}", 1)[0]
    values = dict(re.findall(r"^\s*(read_header|read_body|write|idle)\s+(\S+)", timeouts, re.M))
    assert set(values) == {"read_header", "read_body", "write", "idle"}
    assert _duration(values["read_header"]) <= 10
    # O corpo é lido depois da espera do lb_try_duration: um prazo menor cortava (504) os PUTs
    # que esperavam o reinício.
    try_duration = re.search(r"lb_try_duration\s+(\S+)", text).group(1)  # type: ignore[union-attr]
    assert _duration(values["read_body"]) > _duration(try_duration)


# ---------------------------------------------------------------- compose
@pytest.mark.parametrize(
    ("name", "service"),
    [
        ("compose.yaml", "mensageiro"),
        ("deploy/compose.sqlite.yml", "mensageiro"),
        ("deploy/compose.postgres.yml", "api"),
        ("deploy/compose.postgres.yml", "worker"),
        ("deploy/compose.postgres.yml", "postgres"),
    ],
)
def test_stop_grace_period_fits_the_shutdown(name: str, service: str) -> None:
    """O padrão do Docker (10 s) e os 30 s anteriores matavam o desligamento no meio."""
    assert services(name)[service]["stop_grace_period"] == "60s"


def test_worker_does_not_create_an_anonymous_volume_per_container() -> None:
    """Sem volume no worker, o VOLUME /data da imagem criava um anônimo por container."""
    svc = services("deploy/compose.postgres.yml")
    assert "api-data:/data" in svc["worker"]["volumes"]
    assert "api-data:/data" in svc["api"]["volumes"]


# ---------------------------------------------------------------- Dockerfile
def test_dockerfile_refreshes_apt_and_keeps_the_chain() -> None:
    text = (ROOT / "Dockerfile").read_text()
    final = text.rsplit("\nFROM ", 1)[1]
    assert re.search(r"^ARG APT_REFRESH\b", final, re.M)
    run = final.split("ARG APT_REFRESH", 1)[1].split("\nRUN ", 1)[1].split("\nCOPY ", 1)[0]
    assert "${APT_REFRESH}" in run and "apt-get upgrade" in run
    # "cmd 2>/dev/null; resto" quebrava a corrente: uma falha do apt ainda gerava a imagem.
    assert not re.search(r";\s*\\?\s*$", run, re.M)
    assert "2>/dev/null;" not in run.replace("2>/dev/null || true;", "")
    assert "|| true; }" in run


def test_release_and_ci_pass_apt_refresh() -> None:
    release = (ROOT / ".github/workflows/release.yml").read_text()
    assert "APT_REFRESH=${{ github.run_id }}" in release
    ci = (ROOT / ".github/workflows/ci.yml").read_text()
    assert "APT_REFRESH=" in ci


# ---------------------------------------------------------------- workflows
@pytest.mark.parametrize("path", WORKFLOWS, ids=lambda p: p.name)
def test_every_workflow_job_has_a_timeout(path: Path) -> None:
    jobs = yaml.safe_load(path.read_text())["jobs"]
    for name, job in jobs.items():
        if "uses" in job:  # chamada de workflow reutilizável não aceita timeout-minutes
            continue
        assert isinstance(job.get("timeout-minutes"), int), f"{path.name}:{name}"


@pytest.mark.parametrize("name", ["ci.yml", "security-weekly.yml"])
def test_trivy_findings_have_their_own_exit_code(name: str) -> None:
    """O Trivy sai com 1 nos próprios erros (limite de download da base): achado não pode ser 1."""
    text = (ROOT / ".github/workflows" / name).read_text()
    codes = re.findall(r"--exit-code\s+(\d+)", text)
    assert codes and all(code != "1" for code in codes)
    assert "mirror.gcr.io/aquasec/trivy-db" in text


def test_weekly_scan_fails_when_the_release_lookup_fails() -> None:
    text = (ROOT / ".github/workflows/security-weekly.yml").read_text()
    lookup = text.split("releases/latest", 1)[1].split("GITHUB_OUTPUT", 1)[0]
    assert "|| true" not in lookup
    assert "HTTP 404" in lookup and "exit 1" in lookup
