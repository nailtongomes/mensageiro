"""Relatório de desempenho e segurança de um PR (base × PR) e histórico da main.

    # métricas de segurança de uma árvore (usa as ferramentas do ambiente atual)
    uv run python -m bench.pr_report security --root ../base --out sec-base.json

    # relatório Markdown comparando base e PR
    uv run python -m bench.pr_report render --base-bench base.json --head-bench head.json \\
        --base-sec sec-base.json --head-sec sec-head.json [--history history.jsonl] > report.md

    # linha do histórico (main)
    uv run python -m bench.pr_report history-line --bench head.json --sec sec-head.json \\
        --sha "$GITHUB_SHA" >> history.jsonl

O desempenho é medido no mesmo runner, em sequência, para a comparação ser justa. Mesmo assim,
runner compartilhado tem ruído: variações de até ~20% costumam ser ruído. A comparação com a base
é informativa (D-43): o comando ``render`` sai com erro só abaixo do piso de vazão (``FLOORS``),
em invariante quebrada ou em problema de segurança novo.
"""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

# (nome, caminho no JSON do benchmark, maior_é_melhor, unidade)
PERF: list[tuple[str, str, bool, str]] = [
    ("Ingestão (PUT/s)", "ingest_new_keys.ingest.requests_per_second", True, ""),
    ("Ingestão: latência PUT p95", "ingest_new_keys.ingest.latency_ms.p95", False, " ms"),
    ("Do envio do PUT à entrega p95", "ingest_new_keys.lag_ms.p95", False, " ms"),
    ("Sobrescrita (PUT/s)", "overwrite_same_keys.ingest.requests_per_second", True, ""),
    ("Entregas/s (backlog)", "delivery_fast_receiver.deliveries_per_second", True, ""),
    (
        "Rápidos entregues com destino lento",
        "slow_receiver_isolation.fast_all_delivered_seconds",
        False,
        " s",
    ),
    (
        "Tráfego saudável sob erros: atraso p95",
        "errors_and_timeouts.healthy_probe_lag_ms.p95",
        False,
        " ms",
    ),
    (
        "Recuperação após indisponibilidade",
        "outage_and_recovery.drain_after_recovery_seconds",
        False,
        " s",
    ),
    ("Prune sob carga (PUT/s)", "prune_during_load.ingest.requests_per_second", True, ""),
    ("Reinício: tempo até drenar", "restart_during_processing.recovery_seconds", False, " s"),
    (
        "Banco travado: latência PUT máx",
        "database_locked_during_ingest.ingest.latency_ms.max",
        False,
        " ms",
    ),
    (
        "Banco travado: spool consolidado após destravar",
        "database_locked_during_ingest.spool_drained_after_release_seconds",
        False,
        " s",
    ),
    ("Rajada: latência PUT p99", "burst_flaskhub.ingest.latency_ms.p99", False, " ms"),
    (
        "Rajada sobrescrevendo: latência PUT p99",
        "burst_flaskhub.overwrite.latency_ms.p99",
        False,
        " ms",
    ),
    ("Lote de 500 itens: duração p50", "burst_flaskhub.batch_500.latency_ms.p50", False, " ms"),
    (
        "CPU média do serviço (ingestão)",
        "ingest_new_keys.resources.service.cpu_avg_pct",
        False,
        "%",
    ),
    (
        "RSS máx do serviço (ingestão)",
        "ingest_new_keys.resources.service.rss_max_mib",
        False,
        " MiB",
    ),
]

# Piso de vazão (D-43), em SQLite no runner do CI: (nome, caminho, mínimo, meta) em itens/s.
# Abaixo do mínimo (600/min) o PR falha; abaixo da meta (90/s) só aparece o aviso.
FLOORS: list[tuple[str, str, float, float]] = [
    ("Entregas/s (backlog)", "delivery_fast_receiver.deliveries_per_second", 10.0, 90.0),
    ("Ingestão (PUT/s)", "ingest_new_keys.ingest.requests_per_second", 10.0, 90.0),
]

# Invariantes: qualquer valor diferente do esperado é falha, sem tolerância.
INVARIANTS: list[tuple[str, str, Any]] = [
    ("Banco travado: pedidos recusados", "database_locked_during_ingest.refused", 0),
    ("Banco travado: duplicidades", "database_locked_during_ingest.duplicate_messages", 0),
    ("Sobrescrita: 409 inesperados", "overwrite_same_keys.ingest.errors.409", None),
    ("Destino rápido: duplicidades", "delivery_fast_receiver.duplicate_messages", 0),
    ("Rajada FlaskHub: pedidos recusados", "burst_flaskhub.failed_requests", 0),
]


def dig(data: Any, path: str) -> Any:
    node = data
    for part in path.split("."):
        if not isinstance(node, dict) or part not in node:
            return None
        node = node[part]
    return node


def num(value: Any) -> float | None:
    return float(value) if isinstance(value, int | float) else None


def fmt(value: float | None, unit: str = "") -> str:
    if value is None:
        return "—"
    if abs(value) >= 100:
        text = f"{value:,.0f}".replace(",", ".")
    elif abs(value) >= 10:
        text = f"{value:.1f}"
    else:
        text = f"{value:.2f}"
    return f"{text}{unit}"


# ------------------------------------------------------------------ segurança
def run(cmd: list[str], cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, check=False)


def security(root: Path) -> dict[str, Any]:
    """Coleta métricas de segurança de uma árvore do projeto."""
    out: dict[str, Any] = {"root": str(root), "collected_at": time.strftime("%Y-%m-%dT%H:%M:%SZ")}

    # 1. Vulnerabilidades conhecidas nas dependências de produção (pip-audit).
    with tempfile.TemporaryDirectory() as tmp:
        req = Path(tmp) / "requirements.txt"
        exp = run(
            [
                "uv",
                "export",
                "--frozen",
                "--no-dev",
                "--no-hashes",
                "--no-emit-project",
                "-o",
                str(req),
            ],
            root,
        )
        if exp.returncode == 0:
            pkgs = [
                line.split("==")[0].strip().lower()
                for line in req.read_text().splitlines()
                if "==" in line and not line.startswith("#")
            ]
            out["dependencies"] = {
                line.split("==")[0].strip().lower(): line.split("==")[1].split(";")[0].strip()
                for line in req.read_text().splitlines()
                if "==" in line and not line.startswith("#")
            }
            out["dependency_count"] = len(pkgs)
            audit_bin = shutil.which("pip-audit")
            cmd = [audit_bin] if audit_bin else ["uvx", "pip-audit"]
            audit = run(
                [*cmd, "-r", str(req), "--format", "json", "--progress-spinner", "off"], root
            )
            try:
                data = json.loads(audit.stdout or "{}")
                vulns = [
                    {"package": d["name"], "version": d["version"], "id": v["id"]}
                    for d in data.get("dependencies", [])
                    for v in d.get("vulns", [])
                ]
                out["vulnerabilities"] = vulns
            except json.JSONDecodeError:
                out["vulnerabilities_error"] = (audit.stderr or audit.stdout)[-500:]
        else:
            out["dependencies_error"] = exp.stderr[-500:]

    # 2. Regras de segurança do código (família S do ruff = bandit), com a configuração do
    #    projeto; e quantas estão suprimidas com noqa.
    ruff = shutil.which("ruff") or "ruff"
    base_cmd = [ruff, "check", "src", "--output-format", "json", "--exit-zero"]
    active = run(base_cmd, root)
    with_noqa = run([*base_cmd, "--ignore-noqa"], root)
    try:

        def security_only(raw: str) -> list[dict[str, Any]]:
            return [f for f in json.loads(raw or "[]") if str(f.get("code", "")).startswith("S")]

        found = security_only(active.stdout)
        out["code_findings"] = [
            {
                "code": f["code"],
                "file": f["filename"].split(str(root))[-1].lstrip("/"),
                "line": f["location"]["row"],
            }
            for f in found
        ]
        out["code_suppressed"] = len(security_only(with_noqa.stdout)) - len(found)
    except json.JSONDecodeError:
        out["code_findings_error"] = active.stderr[-500:]
    return out


# ------------------------------------------------------------------ relatório
def render(
    base_bench: dict[str, Any] | None,
    head_bench: dict[str, Any],
    base_sec: dict[str, Any] | None,
    head_sec: dict[str, Any],
    history: list[dict[str, Any]],
    warn_above: float,
    gross_above: float = 0.5,
) -> tuple[str, list[str]]:
    failures: list[str] = []
    lines = ["<!-- mensageiro:pr-report -->", "## Desempenho e segurança deste PR", ""]
    hb = head_bench.get("scenarios", {})
    bb = (base_bench or {}).get("scenarios", {})
    env = head_bench.get("environment", {})
    lines.append(
        f"Benchmark `{head_bench.get('profile')}` em SQLite, base e PR no mesmo runner "
        f"({env.get('cpu_count')} vCPU, {env.get('cpu_model')}). Runner compartilhado tem ruído: "
        f"variações abaixo de {warn_above:.0%} costumam ser ruído."
    )
    lines += ["", "| Métrica | base | PR | variação |", "|---|---:|---:|---:|"]
    for name, path, higher, unit in PERF:
        h = num(dig(hb, path))
        b = num(dig(bb, path)) if base_bench else None
        change = ""
        if h is not None and b not in (None, 0):
            assert b is not None
            delta = (h - b) / b
            worse = -delta if higher else delta
            change = f"{delta:+.0%}"
            if worse > gross_above:
                change += " ⚠️ bem pior (informativo)"
            elif worse > warn_above:
                change += " ⚠️ pior"
            elif -worse > warn_above:
                change += " ✅ melhor"
        lines.append(f"| {name} | {fmt(b, unit)} | {fmt(h, unit)} | {change or '—'} |")
    lines.append("")

    floor_lines = []
    for name, path, minimum, target in FLOORS:
        value = num(dig(hb, path))
        if value is None:
            mark = "—"
        elif value < minimum:
            mark = "❌ abaixo do mínimo"
            failures.append(f"{name}: {value:.0f}/s abaixo do mínimo de {minimum:.0f}/s")
        elif value < target:
            mark = "⚠️ abaixo da meta"
        else:
            mark = "✅"
        floor_lines.append(
            f"| {name} | {fmt(value)} | {minimum:.0f}/s ({minimum * 60:.0f}/min) | "
            f"{target:.0f}/s | {mark} |"
        )
    lines += [
        "**Piso de vazão** (D-43: a comparação acima é só acompanhamento; o PR falha abaixo do "
        "mínimo)",
        "",
        "| Métrica | PR | mínimo | meta | |",
        "|---|---:|---:|---:|---|",
        *floor_lines,
        "",
    ]

    inv_lines = []
    for name, path, expected in INVARIANTS:
        value = dig(hb, path)
        ok = (value in (None, 0)) if expected is None else (value == expected or value is None)
        if not ok:
            failures.append(f"{name}: {value}")
        inv_lines.append(
            f"| {name} | {value if value is not None else '—'} | {'✅' if ok else '❌'} |"
        )
    for name, scenario in hb.items():
        if isinstance(scenario, dict) and "error" in scenario:
            failures.append(f"cenário {name}: {scenario['error']}")
            inv_lines.append(f"| cenário {name} | {scenario['error']} | ❌ |")
    lines += ["**Invariantes**", "", "| Verificação | PR | |", "|---|---:|---|", *inv_lines, ""]

    # Segurança
    lines += ["### Segurança", ""]
    hv = head_sec.get("vulnerabilities", [])
    bv = (base_sec or {}).get("vulnerabilities", [])
    new_vulns = [v for v in hv if v not in bv]
    hf = head_sec.get("code_findings", [])
    bf = (base_sec or {}).get("code_findings", [])
    lines += [
        "| Verificação | base | PR |",
        "|---|---:|---:|",
        f"| Vulnerabilidades conhecidas nas dependências (pip-audit) | {len(bv) if base_sec else '—'} | {len(hv)} |",
        f"| Achados de segurança no código (ruff S) | {len(bf) if base_sec else '—'} | {len(hf)} |",
        f"| Achados suprimidos com `noqa` | {(base_sec or {}).get('code_suppressed', '—')} | {head_sec.get('code_suppressed', '—')} |",
        f"| Dependências de produção | {(base_sec or {}).get('dependency_count', '—')} | {head_sec.get('dependency_count', '—')} |",
        "",
    ]
    if new_vulns:
        failures.append(f"{len(new_vulns)} vulnerabilidade(s) nova(s) em dependências")
        lines.append("**Vulnerabilidades novas:**")
        lines += [f"- `{v['package']}=={v['version']}`: {v['id']}" for v in new_vulns]
        lines.append("")
    if hf:
        failures.append(f"{len(hf)} achado(s) de segurança no código")
        lines.append("**Achados no código:**")
        lines += [f"- `{f['code']}` em `{f['file']}:{f['line']}`" for f in hf[:20]]
        lines.append("")
    hd = head_sec.get("dependencies", {})
    bd = (base_sec or {}).get("dependencies", {})
    if base_sec and hd != bd:
        added = sorted(set(hd) - set(bd))
        removed = sorted(set(bd) - set(hd))
        changed = sorted(k for k in set(hd) & set(bd) if hd[k] != bd[k])
        lines.append("**Dependências de produção alteradas:**")
        lines += [f"- adicionada `{k}=={hd[k]}`" for k in added]
        lines += [f"- removida `{k}`" for k in removed]
        lines += [f"- `{k}` {bd[k]} → {hd[k]}" for k in changed]
        lines.append("")
    lines.append(
        "Também no CI: gitleaks no histórico, Trivy na imagem (CRITICAL/HIGH com correção) e "
        "testes de concorrência nos dois bancos."
    )

    if history:
        lines += ["", "### Tendência da main (últimas execuções)", ""]
        lines += [
            "| commit | data | PUT/s | entregas/s | vulns | achados |",
            "|---|---|---:|---:|---:|---:|",
        ]
        for item in history[-8:]:
            lines.append(
                f"| `{str(item.get('sha', ''))[:7]}` | {str(item.get('date', ''))[:10]} | "
                f"{fmt(num(item.get('ingest_rps')))} | "
                f"{fmt(num(item.get('deliveries_per_second')))} | "
                f"{item.get('vulnerabilities', '—')} | {item.get('code_findings', '—')} |"
            )
    lines += [
        "",
        f"**Resultado:** {'❌ ' + '; '.join(failures) if failures else '✅ vazão acima do mínimo, invariantes ok e sem problemas de segurança novos'}",
    ]
    return "\n".join(lines) + "\n", failures


def history_line(bench: dict[str, Any], sec: dict[str, Any], sha: str) -> dict[str, Any]:
    s = bench.get("scenarios", {})
    return {
        "sha": sha,
        "date": bench.get("environment", {}).get("date"),
        "profile": bench.get("profile"),
        "cpu": f"{bench.get('environment', {}).get('cpu_count')} × "
        f"{bench.get('environment', {}).get('cpu_model')}",
        "ingest_rps": dig(s, "ingest_new_keys.ingest.requests_per_second"),
        "ingest_p95_ms": dig(s, "ingest_new_keys.ingest.latency_ms.p95"),
        "lag_p95_ms": dig(s, "ingest_new_keys.lag_ms.p95"),
        "deliveries_per_second": dig(s, "delivery_fast_receiver.deliveries_per_second"),
        "locked_refused": dig(s, "database_locked_during_ingest.refused"),
        "locked_max_ms": dig(s, "database_locked_during_ingest.ingest.latency_ms.max"),
        "vulnerabilities": len(sec.get("vulnerabilities", [])),
        "code_findings": len(sec.get("code_findings", [])),
        "code_suppressed": sec.get("code_suppressed"),
        "dependency_count": sec.get("dependency_count"),
    }


def load(path: Path | None) -> Any:
    if path is None or not path.exists():
        return None
    return json.loads(path.read_text())


def main() -> None:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="cmd", required=True)
    p_sec = sub.add_parser("security")
    p_sec.add_argument("--root", type=Path, default=Path("."))
    p_sec.add_argument("--out", type=Path, required=True)
    p_ren = sub.add_parser("render")
    p_ren.add_argument("--base-bench", type=Path)
    p_ren.add_argument("--head-bench", type=Path, required=True)
    p_ren.add_argument("--base-sec", type=Path)
    p_ren.add_argument("--head-sec", type=Path, required=True)
    p_ren.add_argument("--history", type=Path)
    p_ren.add_argument("--warn-above", type=float, default=0.2)
    p_ren.add_argument("--out", type=Path)
    p_his = sub.add_parser("history-line")
    p_his.add_argument("--bench", type=Path, required=True)
    p_his.add_argument("--sec", type=Path, required=True)
    p_his.add_argument("--sha", required=True)
    args = parser.parse_args()

    if args.cmd == "security":
        args.out.write_text(json.dumps(security(args.root.resolve()), indent=2))
        return
    if args.cmd == "history-line":
        print(json.dumps(history_line(load(args.bench), load(args.sec), args.sha)))
        return
    history: list[dict[str, Any]] = []
    if args.history and args.history.exists():
        history = [json.loads(x) for x in args.history.read_text().splitlines() if x.strip()]
    text, failures = render(
        load(args.base_bench),
        load(args.head_bench),
        load(args.base_sec),
        load(args.head_sec),
        history,
        args.warn_above,
    )
    if args.out:
        args.out.write_text(text)
    print(text)
    if failures:
        sys.exit(1)


if __name__ == "__main__":
    main()
