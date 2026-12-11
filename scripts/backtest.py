"""Backtest com os dados de produção do link de análise (D-74).

Uso:
    python scripts/backtest.py <link de análise ou pasta> [--dias 7] [--salvar pasta] [--raio 300]

O link é o de hoje (painel → Links compartilhados → Link de análise de hoje, ou
``mensageiro analysis-link``). Com ``--salvar`` os JSON baixados ficam numa pasta, e o backtest
roda de novo sobre ela depois, sem rede (o link muda todo dia). Só biblioteca padrão.

Saída em Markdown, em três partes:

- **Retrato:** como o serviço se comportou na janela (volume, falhas por classe, atrasos, piores
  destinos). Serve de linha de base para comparar versões: rode antes e depois de um deploy.
- **Contrafactual:** o que teria acontecido com outra política de retentativa. Cada tentativa
  simulada usa a observação real mais próxima no tempo: primeiro da mesma revisão, depois de
  qualquer chave do mesmo destino (só falhas do destino: 5xx, 429, timeout, conexão, DNS, TLS),
  dentro de ``--raio`` segundos. Sem observação perto, a entrega fica *inconclusiva*: o
  backtest não inventa dado.
- **Validação:** o cenário ``atual`` (a política em vigor) precisa reproduzir o desfecho real;
  abaixo de 95% de concordância, os contrafactuais não merecem confiança.
"""

from __future__ import annotations

import argparse
import json
import math
import socket
import ssl
import sys
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

KINDS = ("tentativas", "revisoes", "chaves")
# Classes que dizem respeito ao servidor do destino (D-72): valem para outras chaves dele.
HOST_CLASSES = {"http_5xx", "http_429", "timeout", "conexao", "dns", "tls"}
# Classes ligadas à URL ou ao payload desta chave.
KEY_CLASSES = {"http_4xx", "http_410", "http_3xx", "bloqueado", "http_outro"}
VALIDATION_MIN = 0.95


# ------------------------------------------------------------------ entrada
class LoadError(Exception):
    """Falha ao obter os dados, com mensagem pronta para quem roda o script."""


LINK_HINT = (
    "Copie o link de hoje no painel (Links compartilhados → Link de análise de hoje) ou com "
    "`mensageiro analysis-link`."
)


def _network_reason(reason: object) -> str:
    if isinstance(reason, ConnectionRefusedError):
        return "conexão recusada (o serviço está no ar?)"
    if isinstance(reason, socket.gaierror):
        return "nome não encontrado (DNS)"
    if isinstance(reason, (TimeoutError, socket.timeout)):
        return "tempo esgotado"
    if isinstance(reason, ssl.SSLError):
        return "erro de TLS (certificado?)"
    return "falha de rede"


def fetch_json(url: str) -> Any:
    req = urllib.request.Request(url, headers={"user-agent": "mensageiro-backtest"})
    host = urllib.parse.urlsplit(url).netloc
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            return json.load(resp)
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            raise LoadError(
                "o link de análise não vale mais: ele muda todo dia à meia-noite UTC e pode ter "
                "sido trocado no painel (ou o link de análise está desligado). " + LINK_HINT
            ) from None
        if exc.code == 429:
            raise LoadError("acessos demais por minuto; espere um minuto e rode de novo") from None
        if exc.code == 422:
            raise LoadError("parâmetro recusado pelo serviço: --dias vai de 1 a 15") from None
        raise LoadError(f"o serviço respondeu HTTP {exc.code} em {host}") from None
    except urllib.error.URLError as exc:
        raise LoadError(f"não consegui falar com {host}: {_network_reason(exc.reason)}") from None
    except TimeoutError:
        raise LoadError(f"não consegui falar com {host}: tempo esgotado") from None
    except json.JSONDecodeError:
        raise LoadError(
            f"a resposta de {host} não é JSON: confira se o endereço é o link de análise. "
            + LINK_HINT
        ) from None


def download(link: str, days: int) -> dict[str, Any]:
    base = link.split("?", 1)[0].rstrip("/")
    data: dict[str, Any] = {"resumo": fetch_json(f"{base}/resumo.json?dias={days}")}
    for kind in KINDS:
        items: list[dict[str, Any]] = []
        url: str | None = f"{base}/eventos.json?tipo={kind}&dias={days}&limite=5000"
        while url:
            page = fetch_json(url)
            items += page["itens"]
            url = page.get("proximo")
        data[kind] = items
    return data


def load(source: str, days: int, save: str | None = None) -> dict[str, Any]:
    if urllib.parse.urlparse(source).scheme in ("http", "https"):
        data = download(source, days)
        if save:
            folder = Path(save)
            folder.mkdir(parents=True, exist_ok=True)
            for name, value in data.items():
                (folder / f"{name}.json").write_text(json.dumps(value, ensure_ascii=False))
        return data
    folder = Path(source)
    if not folder.is_dir():
        raise LoadError(
            f"{source} não é um link (http/https) nem uma pasta existente. " + LINK_HINT
        )
    names = ("resumo", *KINDS)
    missing = [f"{n}.json" for n in names if not (folder / f"{n}.json").is_file()]
    if missing:
        raise LoadError(
            f"faltam arquivos em {source}: {', '.join(missing)}. A pasta vem de uma execução "
            "anterior com --salvar."
        )
    data = {}
    for name in names:
        try:
            data[name] = json.loads((folder / f"{name}.json").read_text(encoding="utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError):
            raise LoadError(f"{folder / f'{name}.json'} não é JSON válido") from None
    return data


# ------------------------------------------------------------------ modelo
@dataclass
class Policy:
    schedule: list[float]
    max_interval: float
    max_attempts: int | None
    ttl_seconds: float
    stop_on_4xx: bool = False

    def delay(self, failures: int) -> float:
        """Recuo depois da falha número ``failures`` (como ``policy.backoff_seconds``, sem
        jitter: o backtest usa o meio do intervalo)."""
        index = min(failures, len(self.schedule)) - 1
        return min(self.schedule[index], self.max_interval)


@dataclass
class Revision:
    chave: str
    rev: int
    destino: str | None
    criada: int
    resultado: str | None
    real_attempts: list[dict[str, Any]] = field(default_factory=list)

    @property
    def real_delivered_at(self) -> int | None:
        ok = [a for a in self.real_attempts if a["ok"]]
        return min(a["inicio"] + (a["ms"] or 0) for a in ok) if ok else None


@dataclass
class Simulated:
    outcome: str  # delivered | failed | inconclusive | open
    attempts: int
    delay_s: float | None = None


def build(data: dict[str, Any]) -> tuple[list[Revision], dict[str, list[dict[str, Any]]]]:
    by_rev: dict[tuple[str, int], list[dict[str, Any]]] = defaultdict(list)
    by_host: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for a in data["tentativas"]:
        if a.get("teste"):
            continue
        by_rev[(a["chave"], a["rev"])].append(a)
        if a["destino"] is not None and (a["ok"] or a["classe"] in HOST_CLASSES):
            by_host[a["destino"]].append(a)
    for items in (*by_rev.values(), *by_host.values()):
        items.sort(key=lambda a: a["inicio"])
    revisions = [
        Revision(
            r["chave"],
            r["rev"],
            r["destino"],
            r["criada"],
            r["resultado"],
            by_rev.get((r["chave"], r["rev"]), []),
        )
        for r in data["revisoes"]
        if not r.get("teste")
    ]
    return revisions, by_host


def nearest(items: list[dict[str, Any]], t: float, radius_ms: float) -> dict[str, Any] | None:
    best = None
    for a in items:
        gap = abs(a["inicio"] - t)
        if gap <= radius_ms and (best is None or gap < abs(best["inicio"] - t)):
            best = a
    return best


def simulate(
    r: Revision,
    policy: Policy,
    by_host: dict[str, list[dict[str, Any]]],
    radius_s: float,
    now_ms: int,
) -> Simulated:
    radius = radius_s * 1000
    deadline = r.criada + policy.ttl_seconds * 1000
    t = float(r.criada)
    failures = 0
    while True:
        if t > now_ms:
            return Simulated("open", failures)
        if t > deadline:
            return Simulated("failed", failures)
        if policy.max_attempts is not None and failures >= policy.max_attempts:
            return Simulated("failed", failures)
        seen = nearest(r.real_attempts, t, radius) or nearest(
            by_host.get(r.destino or "", []), t, radius
        )
        if seen is None:
            return Simulated("inconclusive", failures)
        if seen["ok"]:
            return Simulated("delivered", failures + 1, (t - r.criada) / 1000)
        failures += 1
        if policy.stop_on_4xx and seen["classe"] in KEY_CLASSES:
            return Simulated("failed", failures)
        t += policy.delay(failures) * 1000


def real_outcome(r: Revision) -> str | None:
    if r.resultado == "delivered":
        return "delivered"
    if r.resultado == "expired":
        return "failed"
    return None  # substituída, cancelada ou em aberto: fora da comparação


def percentile(values: list[float], q: float) -> float | None:
    if not values:
        return None
    values = sorted(values)
    return values[min(len(values) - 1, max(0, math.ceil(q * len(values)) - 1))]


def scenarios(config: dict[str, Any]) -> dict[str, Policy]:
    schedule = [float(x) for x in config["retry_schedule"]]
    current = Policy(
        schedule,
        float(config["retry_max_interval"]),
        config.get("max_attempts"),
        float(config["ttl_seconds"]),
    )
    fewer = max(2, min(len(schedule), 3))
    return {
        "atual": current,
        f"no_maximo_{fewer}_tentativas": Policy(
            schedule, current.max_interval, fewer, current.ttl_seconds
        ),
        "encerrar_no_4xx": Policy(
            schedule, current.max_interval, current.max_attempts, current.ttl_seconds, True
        ),
        "recuo_pela_metade": Policy(
            [x / 2 for x in schedule],
            current.max_interval / 2,
            current.max_attempts,
            current.ttl_seconds,
        ),
        "recuo_em_dobro": Policy(
            [x * 2 for x in schedule],
            current.max_interval * 2,
            current.max_attempts,
            current.ttl_seconds,
        ),
    }


# ------------------------------------------------------------------ relatório
def _iso_ms(value: str) -> int:
    return int(datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp() * 1000)


def _fmt(v: float | None, unit: str = "s") -> str:
    if v is None:
        return "—"
    if unit == "s" and v >= 120:
        return f"{v / 60:.1f} min"
    return f"{v:.1f} {unit}" if isinstance(v, float) else f"{v} {unit}"


def portrait(summary: dict[str, Any]) -> list[str]:
    now = summary["agora"]
    lines = [
        "## Retrato",
        "",
        f"Versão {summary['versao']} ({summary['backend']}), janela de "
        f"{summary['janela']['dias']} dia(s) até {summary['janela']['ate']}.",
        "",
        f"- Pendentes agora: {now['pendentes']['total']} "
        f"(mais antiga há {_fmt(now['pendentes'].get('oldest_age_seconds'))}).",
        "- Alertas: "
        + (", ".join(a["id"] for a in now["alertas"]) or "nenhum")
        + "; destinos degradados: "
        + (
            "não informado"
            if now["destinos_degradados"] is None
            else str(len(now["destinos_degradados"]))
        )
        + ".",
        "",
        "| dia | revisões | tentativas | falhas | entregues | expiradas | atraso p95 | classes |",
        "|---|---:|---:|---:|---:|---:|---:|---|",
    ]
    for d in summary["por_dia"]:
        classes = ", ".join(f"{k} {v}" for k, v in sorted(d["classes"].items())) or "—"
        lines.append(
            f"| {d['dia']} | {d['revisoes']} | {d['tentativas']} | {d['falhas']} | "
            f"{d['entregues']} | {d['expiradas']} | "
            f"{_fmt(d['atraso_ate_entrega_s']['p95'])} | {classes} |"
        )
    worst = sorted(summary["destinos"], key=lambda d: -d["falhas"])[:5]
    if worst:
        lines += [
            "",
            "| destino | tentativas | falhas | acerto na 1ª | períodos fora (maior) | classes |",
            "|---|---:|---:|---:|---|---|",
        ]
        for d in worst:
            fora = d["periodos_fora"]
            first = d["acerto_na_primeira"]
            lines.append(
                f"| {d['destino']} | {d['tentativas']} | {d['falhas']} | "
                f"{'—' if first is None else f'{first:.0%}'} | "
                f"{fora['quantos']} ({_fmt(fora['maior_s'])}) | "
                f"{', '.join(f'{k} {v}' for k, v in d['classes'].items()) or '—'} |"
            )
    return lines


def counterfactual(
    data: dict[str, Any], radius_s: float
) -> tuple[list[str], dict[str, dict[str, Any]]]:
    summary = data["resumo"]
    now_ms = _iso_ms(summary["gerado_em"])
    revisions, by_host = build(data)
    results: dict[str, dict[str, Any]] = {}
    current_runs: list[tuple[Revision, Simulated]] = []
    for name, policy in scenarios(summary["configuracao"]).items():
        runs = [(r, simulate(r, policy, by_host, radius_s, now_ms)) for r in revisions]
        if name == "atual":
            current_runs = runs
        count = Counter(s.outcome for _, s in runs)
        delays = [s.delay_s for _, s in runs if s.delay_s is not None]
        results[name] = {
            "entregues": count["delivered"],
            "falharam": count["failed"],
            "inconclusivas": count["inconclusive"],
            "em_aberto": count["open"],
            "tentativas": sum(s.attempts for _, s in runs),
            "atraso_p50_s": percentile(delays, 0.5),
            "atraso_p95_s": percentile(delays, 0.95),
        }
    base = results["atual"]
    lines = [
        "## Contrafactual",
        "",
        f"{len(revisions)} revisões simuladas com observação a até {radius_s:g} s. "
        "Δ em relação ao cenário `atual`.",
        "",
        "| cenário | entregues | falharam | inconclusivas | tentativas (Δ) | atraso p50 "
        "| atraso p95 |",
        "|---|---:|---:|---:|---:|---:|---:|",
    ]
    for name, r in results.items():
        delta = r["tentativas"] - base["tentativas"]
        lines.append(
            f"| {name} | {r['entregues']} ({r['entregues'] - base['entregues']:+d}) | "
            f"{r['falharam']} ({r['falharam'] - base['falharam']:+d}) | {r['inconclusivas']} | "
            f"{r['tentativas']} ({delta:+d}) | {_fmt(r['atraso_p50_s'])} | "
            f"{_fmt(r['atraso_p95_s'])} |"
        )

    # Validação: o cenário atual contra o desfecho real.
    compared = agree = 0
    attempt_gap: list[float] = []
    for r, s in current_runs:
        real = real_outcome(r)
        if real is None or s.outcome not in ("delivered", "failed"):
            continue
        compared += 1
        agree += s.outcome == real
        attempt_gap.append(abs(s.attempts - len(r.real_attempts)))
    rate = agree / compared if compared else None
    results["validacao"] = {"comparadas": compared, "concordancia": rate}
    lines += [
        "",
        "## Validação",
        "",
        f"O cenário `atual` reproduziu o desfecho real em {agree} de {compared} revisões "
        f"comparáveis ({'—' if rate is None else f'{rate:.1%}'}); diferença mediana de "
        f"tentativas: {_fmt(percentile(attempt_gap, 0.5), 'tentativa(s)')}.",
    ]
    if rate is None:
        lines.append("\n**Sem revisões comparáveis:** amplie `--dias` ou `--raio`.")
    elif rate < VALIDATION_MIN:
        lines.append(
            f"\n**Atenção:** abaixo de {VALIDATION_MIN:.0%}. Os contrafactuais acima não "
            "merecem confiança; verifique o raio, a janela e se houve mudança de política."
        )
    return lines, results


def report(data: dict[str, Any], radius_s: float) -> tuple[str, dict[str, Any]]:
    lines = ["# Backtest do mensageiro", ""]
    lines += portrait(data["resumo"])
    lines.append("")
    more, results = counterfactual(data, radius_s)
    lines += more
    return "\n".join(lines) + "\n", results


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("fonte", help="link de análise de hoje ou pasta salva com --salvar")
    parser.add_argument("--dias", type=int, default=7, help="janela, de 1 a 15 (padrão 7)")
    parser.add_argument("--raio", type=float, default=300, help="segundos (padrão 300)")
    parser.add_argument("--salvar", help="pasta onde guardar os JSON baixados")
    parser.add_argument("--saida", help="arquivo Markdown (padrão: a tela)")
    args = parser.parse_args(argv)
    try:
        data = load(args.fonte, args.dias, args.salvar)
    except LoadError as exc:
        # Mensagem legível em vez do traceback; 1 = não rodou (2 = validação abaixo de 95%).
        print(f"erro: {exc}", file=sys.stderr)
        return 1
    text, results = report(data, args.raio)
    if args.saida:
        Path(args.saida).write_text(text)
    else:
        sys.stdout.write(text)
    rate = results["validacao"]["concordancia"]
    return 0 if rate is None or rate >= VALIDATION_MIN else 2


if __name__ == "__main__":
    sys.exit(main())
