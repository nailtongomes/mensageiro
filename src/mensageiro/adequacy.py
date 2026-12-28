"""Roteiro de adequação executável contra uma URL (issue #15, D-50).

Roda as sequências que o FlaskHub (ou outra origem) usa de verdade, com destinos ``test://`` sob
o ``user_id`` de teste, e confere o resultado pela API pública. Não depende do código da origem:
serve para o CI dela (contra o container como sidecar) e para conferir produção.

    mensageiro adequacy --url https://mensageiro.exemplo.com --token $TOKEN \
        [--ingest-token $INGEST] [--check-bad-token] [--json]

Saída 0: tudo conforme. Saída 1: alguma sequência falhou (o motivo sai em cada linha). Avisos de
configuração (ex.: ``VERSION_TIE`` diferente de ``replace``) não mudam a saída, a não ser com
``--strict``.
"""

from __future__ import annotations

import json
import secrets
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime, timedelta, timezone
from typing import Any

import httpx

BRT = timezone(timedelta(hours=-3))
EXPECTED_SUCCESS_CODES = [200, 201, 202, 204]
SENSITIVE = ["verify_code", "data.signer_adv_cpf", "data.order"]


class Failed(Exception):
    """Uma conferência da sequência não bateu."""


@dataclass
class Check:
    id: str
    title: str
    ok: bool | None  # None = pulada
    detail: str = ""
    seconds: float = 0.0


@dataclass
class Report:
    url: str
    server: dict[str, Any] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)
    checks: list[Check] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return all(c.ok is not False for c in self.checks)

    def as_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "url": self.url,
            "server": self.server,
            "warnings": self.warnings,
            "checks": [asdict(c) for c in self.checks],
        }

    def text(self) -> str:
        lines = [f"Adequação contra {self.url} (mensageiro {self.server.get('version', '?')})"]
        for w in self.warnings:
            lines.append(f"  AVISO  {w}")
        for c in self.checks:
            mark = "ok   " if c.ok else ("pulado" if c.ok is None else "FALHOU")
            lines.append(f"  {mark} {c.id}  {c.title} ({c.seconds:.1f}s)")
            if c.detail and c.ok is not True:
                lines.append(f"         {c.detail}")
        passed = sum(1 for c in self.checks if c.ok)
        failed = sum(1 for c in self.checks if c.ok is False)
        lines.append(
            f"Resultado: {passed} ok, {failed} falharam -> {'OK' if self.ok else 'FALHOU'}"
        )
        return "\n".join(lines)


class Adequacy:
    def __init__(
        self,
        client: httpx.Client,
        token: str,
        ingest_token: str | None = None,
        check_bad_token: bool = False,
        wait_seconds: float = 30.0,
        base_url: str = "",
    ) -> None:
        self.http = client
        self.headers = {"authorization": f"Bearer {token}"}
        self.ingest_token = ingest_token
        self.check_bad_token = check_bad_token
        self.wait_seconds = wait_seconds
        self.report = Report(base_url or str(client.base_url))
        self.run = datetime.now(UTC).strftime("%Y%m%d%H%M%S") + secrets.token_hex(2)
        self.user = "teste-mensageiro"
        # Datas da origem: hora local com fuso (-03:00), como o FlaskHub manda.
        self.t0 = datetime.now(BRT).replace(microsecond=0)

    # ------------------------------------------------------------ helpers
    def ts(self, seconds: int) -> str:
        return (self.t0 + timedelta(seconds=seconds)).isoformat()

    def key(self, letter: str, n: int = 0) -> str:
        suffix = f"-{n}" if n else ""
        return f"{self.user}:adq-{self.run}-{letter.lower()}{suffix}"

    def body(
        self,
        status: str,
        t: int,
        terminal: bool = False,
        url: str = "test://ok",
        extra: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        data: dict[str, Any] = {
            "id": 123,
            "task_status": status,
            "updated_at": self.ts(t),
            "signer_adv_cpf": "000.000.000-00",
            **(extra or {}),
        }
        return {
            "url": url,
            "user_id": self.user,
            "source_version": self.ts(t),
            "terminal": terminal,
            "event": f"order.{status}",
            "labels": {"origem": "adequacao", "execucao": self.run},
            "sensitive_paths": SENSITIVE,
            "payload": {
                "status": "success",
                "message": f"Pedido {status}.",
                "verify_code": "adequacao",
                "data": data,
            },
        }

    def put(self, key: str, body: dict[str, Any]) -> httpx.Response:
        return self.http.put(f"/v1/webhooks/{key}", json=body, headers=self.headers)

    def batch(self, items: list[dict[str, Any]]) -> dict[str, Any]:
        r = self.http.post("/v1/webhooks:batch", json={"items": items}, headers=self.headers)
        expect(r.status_code == 200, f"lote: HTTP {r.status_code} {r.text[:200]}")
        return dict(r.json())

    def get(self, key: str) -> dict[str, Any]:
        r = self.http.get(f"/v1/webhooks/{key}", params={"attempts": 20}, headers=self.headers)
        expect(r.status_code == 200, f"GET {key}: HTTP {r.status_code}")
        return dict(r.json())

    def wait(
        self, key: str, until: Callable[[dict[str, Any]], bool] | None = None
    ) -> dict[str, Any]:
        """Espera a chave sair de pendente (ou ``until`` valer)."""
        deadline = time.monotonic() + self.wait_seconds
        data = self.get(key)
        while time.monotonic() < deadline:
            if until(data) if until else data["status"] != "pending" and not data["in_flight"]:
                return data
            time.sleep(0.2)
            data = self.get(key)
        raise Failed(
            f"{key}: sem desfecho em {self.wait_seconds:.0f}s (status {data['status']}, "
            f"{data['attempts']} tentativas). O worker está rodando?"
        )

    def code(self, r: httpx.Response, *expected: int) -> dict[str, Any]:
        expect(
            r.status_code in expected,
            f"esperado HTTP {'/'.join(map(str, expected))}, veio {r.status_code}: {r.text[:300]}",
        )
        return dict(r.json()) if r.content else {}

    # ------------------------------------------------------------ execução
    def run_all(self) -> Report:
        self.check_server()
        sequences: list[tuple[str, str, Callable[[], str]]] = [
            ("A", "pendente → executando → entregue num bloco: só o entregue sai", self.seq_a),
            (
                "B",
                "entregue chega com o executando em voo: em ordem, nunca em paralelo",
                self.seq_b,
            ),
            ("C", "executando com data menor depois do entregue: não muda a chave", self.seq_c),
            ("D", "executando no mesmo segundo do entregue: ignorado (terminal)", self.seq_d),
            ("E", "empate de data com conteúdo diferente: vence o último (replace)", self.seq_e),
            ("F", "complemento do entregue (PDF) com data igual e maior: aceito", self.seq_f),
            ("G", "falhou e depois pendente reativado: falhou não fecha a chave", self.seq_g),
            ("H", "cancelado (terminal) com pendente não entregue: só o cancelado sai", self.seq_h),
            ("I", "DELETE de uma chave pendente: cancelada, nada entregue", self.seq_i),
            ("J", "lote de 100 chaves: 100 resultados na ordem, todos entregues", self.seq_j),
            ("K", "rota de ingestão: versão menor e item inválido resolvidos (200)", self.seq_k),
            ("L", "mesmo PUT repetido: sem efeito e sem reenvio", self.seq_l),
        ]
        for letter, title, fn in sequences:
            t0 = time.monotonic()
            check = Check(letter, title, True)
            try:
                result = fn()
                if result.startswith("pulado"):
                    check.ok, check.detail = None, result
                else:
                    check.detail = result
            except Failed as exc:
                check.ok, check.detail = False, str(exc)
            except httpx.HTTPError as exc:
                check.ok, check.detail = False, f"erro de rede: {exc}"
            check.seconds = time.monotonic() - t0
            self.report.checks.append(check)
        return self.report

    def check_server(self) -> None:
        r = self.http.get("/v1/info", headers=self.headers)
        if r.status_code != 200:
            raise SystemExit(f"GET /v1/info: HTTP {r.status_code} {r.text[:200]}")
        info = dict(r.json())
        self.report.server = info
        self.user = info.get("test_user_id") or self.user
        w = self.report.warnings
        if not info.get("test_destinations"):
            raise SystemExit("o servidor está com MENSAGEIRO_TEST_DESTINATIONS=false")
        if info.get("version_tie") != "replace":
            w.append(
                f"MENSAGEIRO_VERSION_TIE={info.get('version_tie')}: o helper mínimo conta com "
                "replace (empate no mesmo segundo vira 409 e o estado mais novo se perde)"
            )
        if not set(EXPECTED_SUCCESS_CODES) <= set(info.get("success_status_codes") or []):
            w.append(
                f"MENSAGEIRO_SUCCESS_STATUS_CODES={info.get('success_status_codes')}: o esperado "
                "para os receptores do FlaskHub é 200,201,202,204"
            )
        if not info.get("ingest_enabled"):
            w.append("MENSAGEIRO_INGEST_TOKENS vazio: a fila legada não tem por onde entregar")

    # ------------------------------------------------------------ sequências
    def seq_a(self) -> str:
        key = self.key("A")
        out = self.batch(
            [
                {"key": key, **self.body("pendente", 0)},
                {"key": key, **self.body("executando", 1)},
                {"key": key, **self.body("entregue", 2, terminal=True)},
            ]
        )
        expect(
            [r["status_code"] for r in out["results"]] == [201, 200, 200], f"lote: {out['counts']}"
        )
        data = self.wait(key)
        expect(data["status"] == "delivered", f"status {data['status']}")
        expect(data["event"] == "order.entregue" and data["terminal"], "não terminou em entregue")
        sent = {a["revision"] for a in data["attempt_log"]}
        expect(
            sent == {data["revision"]}, f"revisões enviadas {sorted(sent)}; esperado só a última"
        )
        old = {r["outcome"] for r in data["revisions"] if r["revision"] < data["revision"]}
        expect(old <= {"superseded"}, f"revisões anteriores: {old}")
        return f"revisão {data['revision']} entregue; anteriores superseded"

    def seq_b(self) -> str:
        key = self.key("B")
        url = "test://delay/2000"
        self.code(self.put(key, self.body("executando", 1, url=url)), 201)
        self.wait(key, lambda d: d["in_flight"])
        self.code(self.put(key, self.body("entregue", 2, terminal=True, url=url)), 200)
        data = self.wait(key, lambda d: d["status"] != "pending" and not d["in_flight"])
        expect(data["status"] == "delivered", f"status {data['status']}")
        log = sorted(data["attempt_log"], key=lambda a: a["started_at"])
        revs = [a["revision"] for a in log if a["success"]]
        expect(revs == [1, 2], f"entregas por revisão: {revs}; esperado [1, 2]")
        first, second = log[0], log[-1]
        gap = second["started_at"] - (first["started_at"] + first["duration_ms"])
        expect(gap >= -50, f"a revisão 2 saiu {-gap} ms antes de a 1 terminar (em paralelo)")
        return f"executando e entregue em ordem (intervalo {gap} ms)"

    def seq_c(self) -> str:
        key = self.key("C")
        self.code(self.put(key, self.body("entregue", 2, terminal=True)), 201)
        # Chave fechada: o fechamento vem antes da versão (D-10, D-50). Um estado diferente
        # com data menor vira ignorado (terminal), registrado para revisão; para a origem,
        # 409 e 200 ignorado encerram do mesmo jeito.
        out = self.code(self.put(key, self.body("executando", 1)), 200, 409)
        expect(
            "ignored" not in out or (out["ignored"] and out["reason"] == "terminal"),
            f"resposta {out}",
        )
        data = self.get(key)
        expect(data["event"] == "order.entregue" and data["revision"] == 1, "a chave mudou")
        return "recusado (ignorado por terminal) e continua entregue"

    def seq_d(self) -> str:
        key = self.key("D")
        self.code(self.put(key, self.body("entregue", 2, terminal=True)), 201)
        out = self.code(self.put(key, self.body("executando", 2)), 200)
        expect(out.get("ignored") and out.get("reason") == "terminal", f"resposta {out}")
        return f"ignorado (terminal), ignored_id {out.get('ignored_id')}"

    def seq_e(self) -> str:
        key = self.key("E")
        self.code(self.put(key, self.body("executando", 1)), 201)
        out = self.code(self.put(key, self.body("pendente", 1)), 200, 409)
        expect(
            out.get("changed") is True,
            "empate recusado: configure MENSAGEIRO_VERSION_TIE=replace no servidor",
        )
        data = self.wait(key)
        expect(data["event"] == "order.pendente" and data["revision"] == 2, "pendente não venceu")
        return "nova revisão (version_tie); vence pendente"

    def seq_f(self) -> str:
        key = self.key("F")
        self.code(self.put(key, self.body("entregue", 2, terminal=True)), 201)
        pdf = {"receipt_pdf_url": "https://exemplo.invalid/recibo.pdf"}
        out = self.code(self.put(key, self.body("entregue", 2, terminal=True, extra=pdf)), 200)
        expect(out.get("changed") is True, f"mesma data: {out}")
        pdf2 = {"receipt_pdf_url": "https://exemplo.invalid/recibo-v2.pdf"}
        out = self.code(self.put(key, self.body("entregue", 3, terminal=True, extra=pdf2)), 200)
        expect(out.get("changed") is True and out.get("revision") == 3, f"data maior: {out}")
        data = self.wait(key)
        expect(data["status"] == "delivered", f"status {data['status']}")
        return "complemento aceito com data igual e maior"

    def seq_g(self) -> str:
        key = self.key("G")
        self.code(self.put(key, self.body("falhou", 3)), 201)
        self.wait(key)
        out = self.code(self.put(key, self.body("pendente", 4)), 200)
        expect(out.get("changed") is True and not out.get("ignored"), f"reativação: {out}")
        data = self.wait(key)
        expect(data["status"] == "delivered" and data["event"] == "order.pendente", "não entregue")
        return "falhou entregue e pendente reativado entregue"

    def seq_h(self) -> str:
        key = self.key("H")
        self.batch(
            [
                {"key": key, **self.body("pendente", 1)},
                {"key": key, **self.body("cancelado", 2, terminal=True)},
            ]
        )
        data = self.wait(key)
        sent = {a["revision"] for a in data["attempt_log"] if a["success"]}
        expect(data["event"] == "order.cancelado" and sent == {2}, f"entregues: {sorted(sent)}")
        return "só o cancelado entregue"

    def seq_i(self) -> str:
        key = self.key("I")
        body = self.body("pendente", 1, url="test://status/503")
        body["delivery"] = {"retry_schedule": [600]}
        self.code(self.put(key, body), 201)
        self.code(self.http.delete(f"/v1/webhooks/{key}", headers=self.headers), 200)
        data = self.wait(key)
        expect(data["status"] == "cancelled", f"status {data['status']}")
        expect(not any(a["success"] for a in data["attempt_log"]), "houve entrega com sucesso")
        return "cancelada sem entrega"

    def seq_j(self) -> str:
        keys = [self.key("J", n) for n in range(1, 101)]
        out = self.batch([{"key": k, **self.body("pausado", 1)} for k in keys])
        got = [r["key"] for r in out["results"]]
        expect(got == keys, "resultados fora da ordem dos itens")
        expect(out["counts"] == {"201": 100}, f"códigos {out['counts']}")
        prefix = self.key("J", 0) + "-"
        deadline = time.monotonic() + self.wait_seconds
        delivered = 0
        while time.monotonic() < deadline:
            r = self.http.get(
                "/v1/webhooks",
                params={"key_prefix": prefix, "status": "delivered", "limit": 200},
                headers=self.headers,
            )
            delivered = len(self.code(r, 200)["items"])
            if delivered == 100:
                return "100 entregues"
            time.sleep(0.3)
        raise Failed(f"{delivered}/100 entregues em {self.wait_seconds:.0f}s")

    def seq_k(self) -> str:
        if not self.ingest_token:
            return "pulado: sem --ingest-token"
        key = self.key("K")
        self.code(self.put(key, self.body("executando", 2)), 201)
        older = {"key": key, **self.body("executando", 1)}
        invalid = {"key": self.key("K", 1), "user_id": self.user, "payload": {"x": 1}}
        r = self.http.post(f"/v1/ingest/{self.ingest_token}", json={"items": [older, invalid]})
        out = self.code(r, 200)
        outcomes = [i["outcome"] for i in out["results"]]
        expect(outcomes == ["stale", "invalid"], f"resultados {outcomes}")
        detail = "versão menor e inválido resolvidos com 200"
        if self.check_bad_token:
            bad = self.http.post("/v1/ingest/token-errado-adequacao", json={"items": [older]})
            expect(bad.status_code == 401, f"token errado: HTTP {bad.status_code}")
            detail += "; token errado 401"
        else:
            detail += "; token errado não testado (conta para o banimento; --check-bad-token)"
        return detail

    def seq_l(self) -> str:
        key = self.key("L")
        body = self.body("executando", 1)
        self.code(self.put(key, body), 201)
        self.wait(key)
        out = self.code(self.put(key, body), 200)
        expect(out.get("changed") is False, f"repetição criou revisão: {out}")
        time.sleep(1.5)  # tempo para um reenvio indevido aparecer
        data = self.get(key)
        expect(data["revision"] == 1 and len(data["attempt_log"]) == 1, "houve reenvio")
        return "repetição sem efeito"


def expect(condition: object, message: str) -> None:
    if not condition:
        raise Failed(message)


def main(args: Any) -> int:
    with httpx.Client(base_url=args.url.rstrip("/"), timeout=30) as client:
        report = Adequacy(
            client,
            args.token,
            ingest_token=args.ingest_token,
            check_bad_token=args.check_bad_token,
            wait_seconds=args.wait,
            base_url=args.url,
        ).run_all()
    if args.json:
        print(json.dumps(report.as_dict(), indent=2, ensure_ascii=False))
    else:
        print(report.text())
    if not report.ok:
        return 1
    return 1 if args.strict and report.warnings else 0
