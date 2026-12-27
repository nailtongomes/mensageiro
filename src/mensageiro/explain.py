"""Situação de um pedido numa frase (D-86): por que ainda não chegou, ou como terminou.

Junta o que está espalhado pelo detalhe (situação, última resposta, próxima tentativa, saúde do
destino, pausa, worker) na resposta que quem abre o pedido procura. ``code`` é estável, para
programas e agentes; ``text`` é para pessoas e pode mudar de redação.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from .errorclass import error_class
from .texts import plural

# Vencida há menos que isto ainda está no ritmo normal da fila.
QUEUE_GRACE_MS = 5_000

_CAUSES = {
    "timeout": "o destino não respondeu a tempo",
    "bloqueado": "o endereço é de rede interna e foi bloqueado",
    "dns": "o endereço do destino não foi encontrado (DNS)",
    "tls": "o certificado do destino não foi aceito (TLS)",
    "conexao": "não foi possível conectar ao destino",
    "http_3xx": "o destino redirecionou, e redirecionamento não é seguido",
    "http_410": "o destino disse que o endereço não existe mais",
    "http_429": "o destino pediu para reduzir o ritmo",
    "http_5xx": "o destino falhou ao processar",
    "http_outro": "o destino respondeu com um código que não conta como sucesso",
    "outro": "o envio falhou",
}
_STATUS_CAUSES = {
    401: "o destino recusou a credencial",
    403: "o destino recusou o acesso",
    404: "o endereço não existe no destino",
    413: "o destino achou o conteúdo grande demais",
    422: "o destino recusou o conteúdo",
}


def duration(ms: int) -> str:
    """``95_000`` -> ``"1 min"``; ``7_500_000`` -> ``"2 h 5 min"``."""
    seconds = max(0, ms) // 1000
    if seconds < 60:
        return f"{seconds} s"
    minutes = seconds // 60
    if minutes < 60:
        return f"{minutes} min"
    hours, minutes = divmod(minutes, 60)
    if hours < 48:
        return f"{hours} h {minutes} min" if minutes and hours < 10 else f"{hours} h"
    return plural(hours // 24, "dia", "dias")


def cause(status_code: int | None, error: str | None) -> str:
    """O que a última falha quer dizer, com o código HTTP quando houve resposta."""
    kind = error_class(status_code, error or "sem detalhe") or "outro"
    text = _STATUS_CAUSES.get(status_code or 0) or _CAUSES.get(kind)
    if text is None:  # http_4xx sem texto próprio
        text = "o destino recusou o pedido"
    return f"{text} (HTTP {status_code})" if status_code is not None else text


def _finished(d: Mapping[str, Any], now: int) -> tuple[str, str]:
    ago = f"há {duration(now - (d['finished_at'] or now))}"
    tries = plural(d["attempts"], "tentativa", "tentativas")
    if d["status"] == "delivered":
        code = f" (HTTP {d['last_status_code']})" if d["last_status_code"] else ""
        return "delivered", f"Entregue {ago}, em {tries}{code}."
    reason = d["finish_reason"]
    failed = d["last_error"] or d["last_status_code"]
    last = f" Última falha: {cause(d['last_status_code'], d['last_error'])}." if failed else ""
    if d["status"] == "expired":
        if reason == "gone":
            return "gone", f"Encerrado {ago}: {cause(410, 'HTTP 410')}. Não será tentado de novo."
        if reason == "undecryptable":
            return "undecryptable", (
                f"Encerrado {ago}: o secret não pôde ser decifrado com as chaves configuradas."
            )
        if reason == "max_attempts":
            return "max_attempts", f"Desistiu {ago}, no limite de {tries}.{last}"
        if not d["attempts"]:
            return "expired", f"O prazo acabou {ago} sem nenhuma tentativa registrada."
        return "expired", f"O prazo acabou {ago}, depois de {tries}.{last}"
    if reason == "exported":
        return "exported", f"Exportado {ago}: outro sistema assumiu o envio."
    verb = "Abortado em lote" if reason == "aborted" else "Cancelado"
    return str(reason or "cancelled"), f"{verb} {ago}. Não será enviado."


def explain(
    d: Mapping[str, Any],
    now: int,
    *,
    host_state: Mapping[str, Any] | None = None,
    pause: Mapping[str, Any] | None = None,
    worker_alive: bool = True,
) -> dict[str, str]:
    """``d``: o detalhe do pedido (``Repository.get``). ``host_state``: o destino em
    ``HostHealth.snapshot``. ``pause``: motivo e data de retorno do destino pausado."""
    code, text = _explain(d, now, host_state, pause, worker_alive)
    return {"code": code, "text": text}


def _explain(
    d: Mapping[str, Any],
    now: int,
    host_state: Mapping[str, Any] | None,
    pause: Mapping[str, Any] | None,
    worker_alive: bool,
) -> tuple[str, str]:
    if d["status"] != "pending":
        return _finished(d, now)
    if d["paused"]:
        pause = pause or {}
        why = f" ({pause['reason']})" if pause.get("reason") else ""
        until = pause.get("until")
        back = (
            f"volta sozinho em {duration(until - now)}"
            if until and until > now
            else "sai quando o destino for retomado"
        )
        return "destination_paused", f"Destino pausado{why}: o envio {back}. O prazo não corre."
    if d["in_flight"]:
        return "sending", "Sendo enviado agora."
    if not worker_alive:
        return "worker_down", "Nenhum worker ativo: nada está sendo enviado. Veja os alertas."

    failed = d["attempts"] > 0
    next_at = d["next_attempt_at"] or now
    if host_state:
        test = max(host_state.get("next_test_at") or 0, now)
        when = f"próximo teste em {duration(test - now)}" if test > now else "novo teste a seguir"
        own = f" Neste pedido: {cause(d['last_status_code'], d['last_error'])}." if failed else ""
        return "destination_failing", (
            f"O destino {d['host']} está falhando há {duration(now - host_state['since'])}; "
            f"{when}. "
            f"Quando ele voltar, os pedidos que esperam saem em seguida.{own}"
        )
    late = now - next_at
    if failed:
        tries = plural(d["attempts"], "tentativa", "tentativas")
        when = f"próxima em {duration(-late)}" if late < 0 else "próxima a seguir"
        why = cause(d["last_status_code"], d["last_error"])
        return "retrying", f"Ainda não entregue: {why}. {tries} até agora; {when}."
    if late < 0:
        return "scheduled", f"Primeiro envio em {duration(-late)}."
    if late <= QUEUE_GRACE_MS:
        return "queued", "Na fila; o envio é o próximo passo."
    return "queued_late", f"Na fila há {duration(late)}, esperando uma vaga de envio."
