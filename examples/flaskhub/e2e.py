"""Teste de ponta a ponta em produção: FlaskHub → mensageiro → n8n.

Publica alguns pedidos **fictícios** pelo mesmo montador de PUT do FlaskHub (``build_put``), com
o ``webhook_url`` apontando para o fluxo de teste do n8n (``examples/n8n/mensageiro-e2e.json``).
Espera as entregas, lê no mensageiro o que aconteceu em cada uma e no n8n o que chegou, e devolve
um relatório com o que passou, o que falhou e **onde olhar**.

Sem Flask: só ``httpx``. A rota do FlaskHub está em ``e2e_blueprint.py``; daqui também dá para
rodar de qualquer máquina:

    python examples/flaskhub/e2e.py --gerar-segredo
    MENSAGEIRO_URL=https://mensageiro.exemplo.com MENSAGEIRO_TOKEN=... \\
    MENSAGEIRO_E2E_N8N_URL=https://n8n.exemplo.com/webhook/mensageiro-e2e \\
    MENSAGEIRO_E2E_SECRET=whsec_... python examples/flaskhub/e2e.py

Os pedidos usam o ``user_id`` de teste do mensageiro (``TEST_USER_ID``): ficam fora dos alertas
e são apagados pela retenção curta (D-45, D-48). Cada execução tem um ``run`` próprio; as chaves
são ``<user_id de teste>:e2e-<run>-<cenário>``.

Cenários (todos por padrão):

- ``simples``: um pedido ``pendente``; uma entrega, assinatura conferida no n8n;
- ``sequencia``: ``pendente`` → ``executando`` → ``entregue`` em sequência rápida; o n8n nunca
  vê um estado mais velho depois de um mais novo, e o último que chega é ``entregue``;
- ``sensivel``: o ``verify_code`` chega real no n8n (senão ele responde ``422``) e fica
  mascarado no mensageiro;
- ``retentativa``: o n8n responde ``503`` nas 2 primeiras tentativas (``?falhar=2``); entregue
  na 3ª;
- ``gone``: o n8n responde ``410`` (``?status=410``); o mensageiro encerra na hora como
  ``expired:gone`` (D-59, a partir da 1.2.0).
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import secrets
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import quote

import httpx

try:  # copiado como pacote no FlaskHub
    from .mensageiro_client import SUCCESS_CODES, build_put
except ImportError:  # rodando como script, ao lado de mensageiro_client.py
    from mensageiro_client import SUCCESS_CODES, build_put  # type: ignore[no-redef]

SCENARIOS = ("simples", "sequencia", "sensivel", "retentativa", "gone")
FINISHED = {"delivered", "expired", "cancelled"}
VERIFY_CODE = "E2E-1234"
CPF = "000.000.000-00"
TZ = timezone(timedelta(hours=-3))


@dataclass
class Config:
    mensageiro_url: str
    token: str  # publisher da aplicação ou token global administrativo do mensageiro
    n8n_url: str  # .../webhook/mensageiro-e2e (URL de produção do fluxo ativo)
    secret: str  # whsec_..., o mesmo colado no nó Code do n8n
    n8n_log_url: str | None = None  # padrão: n8n_url + "-log"
    timeout: float = 10.0

    @classmethod
    def from_env(cls, env: Any = os.environ) -> Config:
        missing = [
            name
            for name in (
                "MENSAGEIRO_URL",
                "MENSAGEIRO_TOKEN",
                "MENSAGEIRO_E2E_N8N_URL",
                "MENSAGEIRO_E2E_SECRET",
            )
            if not env.get(name)
        ]
        if missing:
            raise ValueError("faltam variáveis: " + ", ".join(missing))
        return cls(
            mensageiro_url=env["MENSAGEIRO_URL"],
            token=env["MENSAGEIRO_TOKEN"],
            n8n_url=env["MENSAGEIRO_E2E_N8N_URL"],
            secret=env["MENSAGEIRO_E2E_SECRET"],
            n8n_log_url=env.get("MENSAGEIRO_E2E_N8N_LOG_URL") or None,
        )

    @property
    def log_url(self) -> str:
        return self.n8n_log_url or self.n8n_url.split("?")[0].rstrip("/") + "-log"


def new_secret() -> str:
    return "whsec_" + base64.b64encode(secrets.token_bytes(32)).decode()


def new_run() -> str:
    return datetime.now(TZ).strftime("%m%d%H%M%S") + secrets.token_hex(2)


# ---------------------------------------------------------------- relatório
@dataclass
class Step:
    name: str
    ok: bool
    detail: str
    hint: str | None = None
    data: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        out = {"passo": self.name, "ok": self.ok, "detalhe": self.detail}
        if self.hint:
            out["dica"] = self.hint
        if self.data:
            out["dados"] = self.data
        return out


@dataclass
class Report:
    run: str
    started: float = field(default_factory=time.time)
    steps: list[Step] = field(default_factory=list)
    scenarios: list[dict[str, Any]] = field(default_factory=list)
    info: dict[str, Any] = field(default_factory=dict)

    def step(self, *args: Any, **kwargs: Any) -> Step:
        s = Step(*args, **kwargs)
        self.steps.append(s)
        return s

    @property
    def ok(self) -> bool:
        return all(s.ok for s in self.steps) and all(c["ok"] for c in self.scenarios)

    def as_dict(self) -> dict[str, Any]:
        return {
            "run": self.run,
            "ok": self.ok,
            "duracao_segundos": round(time.time() - self.started, 1),
            "mensageiro": self.info,
            "passos": [s.as_dict() for s in self.steps],
            "cenarios": self.scenarios,
        }


def summary(report: dict[str, Any]) -> str:
    """Relatório em texto, para o terminal e para o log do FlaskHub."""
    lines = [
        f"E2E {report['run']}: {'OK' if report['ok'] else 'FALHOU'} "
        f"({report['duracao_segundos']}s, mensageiro {report['mensageiro'].get('version', '?')})"
    ]
    for s in report["passos"]:
        lines.append(f"  [{'ok' if s['ok'] else 'X '}] {s['passo']}: {s['detalhe']}")
        if s.get("dica"):
            lines.append(f"        dica: {s['dica']}")
    for c in report["cenarios"]:
        took = c.get("segundos_ate_terminar")
        took_text = f", {took}s" if took is not None else ""
        lines.append(
            f"  [{'ok' if c['ok'] else 'X '}] {c['cenario']}: {c.get('situacao', '?')}, "
            f"{c.get('tentativas', 0)} tentativa(s){took_text}; n8n recebeu "
            f"{len(c.get('n8n', []))}"
        )
        for problem in c.get("problemas", []):
            lines.append(f"        - {problem}")
        for warning in c.get("avisos", []):
            lines.append(f"        aviso: {warning}")
        if c.get("ultima_resposta_do_n8n"):
            lines.append(f"        resposta do n8n: {c['ultima_resposta_do_n8n'][:160]}")
        for hint in c.get("dicas", []):
            lines.append(f"        dica: {hint}")
        if not c["ok"] and c.get("painel"):
            lines.append(f"        painel: {c['painel']}")
    return "\n".join(lines)


# ---------------------------------------------------------------- diagnóstico
def hint_for(error: str | None, status_code: int | None, excerpt: str | None) -> str | None:
    """Causa provável de uma tentativa que falhou, pelo erro que o mensageiro registrou."""
    text = f"{error or ''} {excerpt or ''}"
    if "destino bloqueado" in text or "rede interna" in text:
        return (
            "a URL do n8n aponta para a rede interna, e o mensageiro recusa (D-57). Use a URL "
            "pública do n8n (https://n8n.seudominio/webhook/mensageiro-e2e), não n8n:5678"
        )
    if "segredo não configurado" in text:
        return "cole o segredo (MENSAGEIRO_E2E_SECRET) na constante SEGREDO do nó Code do n8n"
    if status_code == 401 and "assinatura" in text:
        return (
            "o segredo do nó Code do n8n é diferente de MENSAGEIRO_E2E_SECRET; copie de novo "
            "(inteiro, com o whsec_)"
        )
    if status_code == 401 and "timestamp" in text:
        return "relógio do servidor do mensageiro ou do n8n fora de hora (confira NTP)"
    if status_code == 404:
        return (
            "o webhook não está registrado no n8n: publique/ative o fluxo e use a URL de "
            "produção (/webhook/...). A /webhook-test/ só responde com o editor aberto"
        )
    if status_code == 403:
        return (
            "algo na frente do n8n recusou (Cloudflare Access, WAF, regra de IP). Libere o "
            "caminho /webhook/ para o IP do servidor do mensageiro"
        )
    if status_code is not None and 300 <= status_code < 400:
        return "o n8n redirecionou (http → https?); use a URL final, com https (D-07)"
    if status_code is not None and status_code >= 500 and "falha controlada" not in text:
        return "erro no fluxo do n8n: abra Executions no n8n e veja o nó que falhou"
    if "timeout" in text.lower():
        return (
            "o n8n não respondeu a tempo: o nó Webhook precisa estar em 'Using Respond to "
            "Webhook node' e o fluxo, ativo"
        )
    if any(word in text for word in ("ConnectError", "DNS", "Name or service", "refused")):
        return (
            "o mensageiro não alcança o n8n: confira a URL pública, o DNS e se o n8n está no ar "
            "(de dentro do servidor do mensageiro: curl -I <url>)"
        )
    if error:
        return "veja o detalhe da chave no painel do mensageiro (tentativas e resposta)"
    return None


# ---------------------------------------------------------------- cenários
@dataclass
class Scenario:
    name: str
    states: list[str]
    query: str = ""
    delivery: dict[str, Any] = field(default_factory=dict)
    expect_situation: str = "delivered"


def scenario(name: str) -> Scenario:
    if name == "simples":
        return Scenario(name, ["pendente"])
    if name == "sequencia":
        return Scenario(name, ["pendente", "executando", "entregue"])
    if name == "sensivel":
        return Scenario(name, ["falhou"], f"verify_code={VERIFY_CODE}")
    if name == "retentativa":
        return Scenario(name, ["executando"], "falhar=2", {"retry_schedule": [2]})
    if name == "gone":
        return Scenario(name, ["executando"], "status=410", expect_situation="expired:gone")
    raise ValueError(f"cenário desconhecido: {name} (use {', '.join(SCENARIOS)})")


def order_for(cfg: Config, run: str, sc: Scenario, user_id: str, status: str, n: int) -> dict:
    url = cfg.n8n_url + (("&" if "?" in cfg.n8n_url else "?") + sc.query if sc.query else "")
    return {
        "id": f"e2e-{run}-{sc.name}",
        "user_id": user_id,
        "task_status": status,
        # Versão por data (D-46), um segundo a mais por estado: a ordem é a da lista.
        "updated_at": datetime.now(TZ).replace(tzinfo=None) + timedelta(seconds=n),
        "integration_id": f"e2e-{run}",
        "court_acronym": "E2E",
        "cnj_number": "0000000-00.0000.0.00.0000",
        "signer_adv_cpf": CPF,
        "img_confirm_url": "",
        "img_error_url": "",
        "last_result_msg": "teste de ponta a ponta" if status == "falhou" else None,
        "client_prefs": {"webhook_url": url, "webhook_verify_code": VERIFY_CODE},
    }


def key_for(user_id: str, run: str, name: str) -> str:
    return f"{user_id}:e2e-{run}-{name}"


# ---------------------------------------------------------------- execução
class E2E:
    def __init__(
        self,
        cfg: Config,
        http: httpx.Client | None = None,
        n8n: httpx.Client | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.cfg = cfg
        self.http = http or httpx.Client(
            base_url=cfg.mensageiro_url.rstrip("/"),
            headers={"authorization": f"Bearer {cfg.token}"},
            timeout=cfg.timeout,
        )
        self.n8n = n8n or httpx.Client(timeout=cfg.timeout)
        self.sleep = sleep

    # ------------------------------------------------------------ verificações iniciais
    def check_mensageiro(self, report: Report) -> bool:
        try:
            resp = self.http.get("/v1/info")
        except httpx.HTTPError as exc:
            report.step(
                "mensageiro",
                False,
                f"sem resposta de {self.cfg.mensageiro_url}: {type(exc).__name__}: {exc}",
                "confira MENSAGEIRO_URL e se o serviço está no ar (GET /health)",
            )
            return False
        if resp.status_code != 200:
            hints = {
                401: "token errado: use publisher da aplicação ou token global de MENSAGEIRO_API_TOKENS",
                403: "IP do FlaskHub banido ou token só de leitura; veja a aba Bloqueios (D-58)",
            }
            report.step(
                "mensageiro",
                False,
                f"GET /v1/info respondeu {resp.status_code}: {resp.text[:200]}",
                hints.get(resp.status_code, "veja o log do mensageiro"),
            )
            return False
        report.info = resp.json()
        blocked = report.info.get("block_private_destinations")
        report.step(
            "mensageiro",
            True,
            f"versão {report.info.get('version')}, banco {report.info.get('backend')}, "
            f"user_id de teste {report.info.get('test_user_id')}, destinos internos "
            f"{'bloqueados' if blocked else 'liberados' if blocked is False else '?'}",
        )
        return True

    def check_n8n(self, report: Report) -> bool:
        try:
            resp = self.n8n.get(self.cfg.log_url, params={"run": report.run})
        except httpx.HTTPError as exc:
            report.step(
                "n8n",
                False,
                f"sem resposta de {self.cfg.log_url}: {type(exc).__name__}: {exc}",
                "o FlaskHub não alcança o n8n; confira MENSAGEIRO_E2E_N8N_URL",
            )
            return False
        if resp.status_code != 200:
            report.step(
                "n8n",
                False,
                f"GET {self.cfg.log_url} respondeu {resp.status_code}",
                hint_for(None, resp.status_code, resp.text[:200])
                or "importe e ative o fluxo examples/n8n/mensageiro-e2e.json",
            )
            return False
        report.step("n8n", True, f"fluxo de teste ativo ({self.cfg.log_url})")
        return True

    # ------------------------------------------------------------ envio
    def publish(self, report: Report, names: list[str]) -> dict[str, Scenario]:
        user_id = str(report.info.get("test_user_id") or "teste-mensageiro")
        sent: dict[str, Scenario] = {}
        for name in names:
            sc = scenario(name)
            results = []
            for n, status in enumerate(sc.states):
                built = build_put(order_for(self.cfg, report.run, sc, user_id, status, n))
                assert built is not None
                key, body = built
                body["secret"] = self.cfg.secret
                body["delivery"] = {
                    "success_status_codes": SUCCESS_CODES,
                    "ttl_seconds": 300,  # nada de teste fica retentando por dias
                    **sc.delivery,
                }
                try:
                    resp = self.http.put(f"/v1/webhooks/{quote(key, safe=':')}", json=body)
                except httpx.HTTPError as exc:
                    results.append(f"{status}: {type(exc).__name__}: {exc}")
                    continue
                if resp.status_code in (200, 201, 202):
                    results.append(f"{status}: {resp.status_code}")
                else:
                    data = _json(resp)
                    results.append(f"{status}: {resp.status_code} {data.get('message', '')}")
            ok = all(r.split(": ")[1][:3] in ("200", "201", "202") for r in results)
            hint = None if ok else hint_for(" ".join(results), None, None)
            if not ok and hint is None:
                hint = "o mensageiro recusou o PUT; a mensagem acima diz o motivo"
            report.step(f"publicar {name}", ok, "; ".join(results), hint)
            sent[name] = sc
        return sent

    # ------------------------------------------------------------ espera e avaliação
    def wait(self, keys: list[str], seconds: float) -> dict[str, dict[str, Any]]:
        deadline = time.monotonic() + seconds
        state: dict[str, dict[str, Any]] = {}
        while True:
            for key in keys:
                resp = self.http.get(f"/v1/webhooks/{quote(key, safe=':')}")
                state[key] = resp.json() if resp.status_code == 200 else {"erro": resp.status_code}
            pending = [k for k in keys if state[k].get("status") not in FINISHED]
            if not pending or time.monotonic() >= deadline:
                return state
            self.sleep(1.0)

    def received(self, run: str) -> list[dict[str, Any]]:
        try:
            resp = self.n8n.get(self.cfg.log_url, params={"run": run})
            return list(resp.json().get("itens", [])) if resp.status_code == 200 else []
        except (httpx.HTTPError, ValueError):
            return []

    def evaluate(
        self,
        report: Report,
        scenarios: dict[str, Scenario],
        state: dict[str, dict[str, Any]] | None = None,
    ) -> None:
        user_id = str(report.info.get("test_user_id") or "teste-mensageiro")
        keys = {name: key_for(user_id, report.run, name) for name in scenarios}
        state = {**self.wait(list(keys.values()), 0), **(state or {})}
        log = self.received(report.run)
        version = _version(report.info.get("version"))
        for name, sc in scenarios.items():
            key = keys[name]
            w = state.get(key, {})
            got = [r for r in log if r.get("chave") == key]
            report.scenarios.append(self.judge(name, sc, key, w, got, version))

    def judge(
        self,
        name: str,
        sc: Scenario,
        key: str,
        w: dict[str, Any],
        got: list[dict[str, Any]],
        version: tuple[int, ...],
    ) -> dict[str, Any]:
        problems: list[str] = []
        warnings: list[str] = []  # o registro do n8n é informativo: não reprova
        hints: list[str] = []
        attempts = w.get("attempt_log") or []
        situation = w.get("situation")
        out: dict[str, Any] = {
            "cenario": name,
            "chave": key,
            "situacao": situation,
            "tentativas": w.get("attempts", 0),
            "painel": f"{self.cfg.mensageiro_url.rstrip('/')}/dashboard#key={quote(key)}",
            "n8n": [
                {k: r.get(k) for k in ("revisao", "tentativa", "resposta", "assinatura", "ordem")}
                | {"task_status": r.get("task_status")}
                for r in got
            ],
        }
        if w.get("finished_at") and w.get("revision_created_at"):
            out["segundos_ate_terminar"] = round(
                (w["finished_at"] - w["revision_created_at"]) / 1000, 1
            )
        if "erro" in w:
            problems.append(f"GET da chave respondeu {w['erro']} (o PUT foi aceito?)")
        expected = sc.expect_situation
        if expected == "expired:gone" and version and version < (1, 2):
            expected = situation or expected  # antes da 1.2.0 o 410 era retentado
            problems.append("mensageiro anterior à 1.2.0: 410 não encerra na hora (D-59)")
        if situation != expected and "erro" not in w:
            problems.append(f"situação {situation}, esperado {expected}")
            last = max(attempts, key=lambda a: a.get("attempt") or 0) if attempts else {}
            if not attempts and w.get("status") == "pending":
                hints.append(
                    "nenhuma tentativa ainda: o worker está rodando? Teste com POST /v1/smoke "
                    "(D-52) e veja o alerta 'canary'"
                )
            hint = hint_for(
                last.get("error") or w.get("last_error"),
                last.get("status_code") or w.get("last_status_code"),
                last.get("response_excerpt"),
            )
            if hint:
                hints.append(hint)
            if last.get("response_excerpt"):
                out["ultima_resposta_do_n8n"] = last["response_excerpt"][:300]
        bad_signature = [r for r in got if r.get("assinatura") not in ("ok", None)]
        if bad_signature:
            problems.append(f"n8n recusou a assinatura {len(bad_signature)} vez(es)")
        if any(str(r.get("ordem", "ok")).startswith("fora de ordem") for r in got):
            problems.append("n8n viu um estado mais velho depois de um mais novo (ver campo n8n)")
        if any(str(r.get("ordem", "ok")).startswith("repetida") for r in got):
            warnings.append("n8n recebeu de novo um webhook-id já aceito (replay ou reentrega)")
        if any(r.get("corpo") not in (None, "bruto") for r in got):
            hints.append("ligue a opção Raw Body no nó Webhook do n8n")
        if situation == "delivered" and not got:
            warnings.append(
                "o n8n respondeu 200 (então conferiu a assinatura), mas não está no registro: "
                "execuções simultâneas podem sobrescrever o registro, ou a URL é de outro fluxo"
            )
        accepted = [r for r in got if r.get("resposta") == 200]
        if name == "sequencia" and accepted and accepted[-1].get("task_status") != "entregue":
            problems.append(f"último estado no n8n: {accepted[-1].get('task_status')}")
        if name == "sensivel":
            masked = (w.get("payload") or {}).get("verify_code")
            if masked == VERIFY_CODE:
                problems.append("verify_code aparece real no mensageiro (devia estar mascarado)")
            # Entregue = o n8n conferiu o valor real (?verify_code=..., senão responde 422).
        if name == "retentativa" and situation == "delivered" and out["tentativas"] < 3:
            problems.append(f"entregue com {out['tentativas']} tentativa(s), esperado 3")
        out["ok"] = not [p for p in problems if "anterior à 1.2.0" not in p]
        if problems:
            out["problemas"] = problems
        if warnings:
            out["avisos"] = warnings
        if hints:
            out["dicas"] = list(dict.fromkeys(hints))
        return out

    # ------------------------------------------------------------ entrada
    def run(
        self,
        names: list[str] | None = None,
        wait_seconds: float = 60.0,
        run: str | None = None,
    ) -> dict[str, Any]:
        report = Report(run or new_run())
        chosen = list(names or SCENARIOS)
        for name in chosen:
            scenario(name)  # valida antes de publicar qualquer coisa
        if self.check_mensageiro(report) and self.check_n8n(report):
            # Um cenário por vez: o registro do n8n (static data) perde entradas com execuções
            # simultâneas, e o relatório fica mais fácil de ler.
            user_id = str(report.info.get("test_user_id") or "teste-mensageiro")
            deadline = time.monotonic() + wait_seconds
            sent: dict[str, Scenario] = {}
            state: dict[str, dict[str, Any]] = {}
            for name in chosen:
                sent.update(self.publish(report, [name]))
                key = key_for(user_id, report.run, name)
                state.update(self.wait([key], max(0.0, deadline - time.monotonic())))
            self.evaluate(report, sent, state)
        return report.as_dict()

    def check(self, run: str, names: list[str] | None = None) -> dict[str, Any]:
        """Reavalia um teste já publicado (ex.: depois do timeout da rota), sem publicar nada."""
        report = Report(run)
        if self.check_mensageiro(report):
            chosen = {name: scenario(name) for name in names or SCENARIOS}
            self.evaluate(report, chosen)
        return report.as_dict()


# ---------------------------------------------------------------- rota do FlaskHub (sem Flask)
ROUTE_WAIT_SECONDS = 20.0  # abaixo do timeout do gunicorn (30 s); o resto, pelo GET


def handle_post(cfg: Config, body: dict[str, Any] | None, e2e: E2E | None = None) -> tuple:
    """``POST /admin/mensageiro/e2e``: publica e espera até ``esperar`` segundos (máx. 25).
    Corpo opcional: ``{"cenarios": ["simples", ...], "esperar": 20}``. Responde ``200`` se
    passou, ``502`` se algo falhou (monitores podem chamar a rota) e ``400`` se o corpo é
    inválido."""
    body = body or {}
    names = body.get("cenarios") or list(SCENARIOS)
    try:
        wait = min(float(body.get("esperar", ROUTE_WAIT_SECONDS)), 25.0)
        for name in names:
            scenario(name)
    except (TypeError, ValueError) as exc:
        return {"erro": str(exc)}, 400
    report = (e2e or E2E(cfg)).run(names, wait)
    report["texto"] = summary(report)
    report["reavaliar"] = f"GET .../admin/mensageiro/e2e/{report['run']}"
    return report, 200 if report["ok"] else 502


def handle_get(cfg: Config, run: str, names: list[str] | None = None, e2e: E2E | None = None):
    """``GET /admin/mensageiro/e2e/<run>``: reavalia um teste, sem publicar nada."""
    if not run.isalnum() or len(run) > 32:
        return {"erro": "run inválido"}, 400
    try:
        for name in names or []:
            scenario(name)
    except ValueError as exc:
        return {"erro": str(exc)}, 400
    report = (e2e or E2E(cfg)).check(run, names or None)
    report["texto"] = summary(report)
    return report, 200 if report["ok"] else 502


def _json(resp: httpx.Response) -> dict[str, Any]:
    try:
        data = resp.json()
    except ValueError:
        return {"message": resp.text[:200]}
    return data if isinstance(data, dict) else {"message": str(data)[:200]}


def _version(value: Any) -> tuple[int, ...]:
    try:
        return tuple(int(p) for p in str(value).split("-")[0].split(".")[:3])
    except ValueError:
        return ()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--gerar-segredo", action="store_true", help="imprime um whsec_ novo")
    parser.add_argument("--cenarios", default=",".join(SCENARIOS))
    parser.add_argument("--esperar", type=float, default=60.0, help="segundos de espera")
    parser.add_argument("--run", help="reavalia um teste já publicado, sem publicar")
    parser.add_argument("--json", action="store_true", help="relatório em JSON")
    args = parser.parse_args(argv)
    if args.gerar_segredo:
        print(new_secret())
        return 0
    try:
        cfg = Config.from_env()
    except ValueError as exc:
        print(f"erro: {exc}", file=sys.stderr)
        return 2
    names = [n.strip() for n in args.cenarios.split(",") if n.strip()]
    e2e = E2E(cfg)
    report = e2e.check(args.run, names) if args.run else e2e.run(names, args.esperar)
    print(json.dumps(report, indent=2, ensure_ascii=False) if args.json else summary(report))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
