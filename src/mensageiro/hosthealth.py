"""Saúde por destino no worker (D-72).

Um destino (host da URL) que falha no nível do servidor (sem resposta: timeout, conexão
recusada, DNS, TLS, destino bloqueado; ou ``5xx`` e ``429``) fica **degradado**:

- recebe um envio por vez (em vez de ``PER_HOST_CONCURRENCY``);
- espera um recuo antes do envio seguinte, que dobra a cada falha seguida (de
  ``HOST_BACKOFF_SECONDS`` até ``HOST_BACKOFF_MAX_SECONDS``): quanto mais tempo falhando, menos
  vezes ele é tentado. ``Retry-After`` de um ``429`` ou ``503`` alonga o recuo, até o teto;
- o conjunto dos degradados usa no máximo ``DEGRADED_HOSTS_SHARE`` das vagas de envio.

As entregas pendentes desse destino são reagendadas para o fim do recuo (sem gastar tentativa) e
as dos outros destinos, pedidos novos incluídos, passam na frente. A primeira resposta normal
(``2xx``, ``3xx`` ou ``4xx`` que não seja ``429``) devolve o destino ao normal na hora. Um ``404``
ou ``400`` diz respeito a uma URL ou a um payload, não ao servidor: não degrada o destino.

Destino ainda sem resposta neste processo recebe um envio por vez até a primeira: sem isso, um
destino que trava segurava ``PER_HOST_CONCURRENCY`` vagas até o timeout antes de se saber dele.

Quando um destino volta (ou responde pela primeira vez neste processo), as entregas que falharam
por causa dele são antecipadas (D-86): pela agenda de cada chave, podiam esperar até 6 h com o
destino já no ar. Ver ``take_recovery``.

O estado fica em memória, por processo do worker (zera ao reiniciar ou reciclar, D-71); o
reagendamento fica no banco.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from dataclasses import dataclass
from email.utils import parsedate_to_datetime
from typing import Any

log = logging.getLogger(__name__)

# Destino sem nenhuma observação há este tempo sai da memória. Um degradado com entregas
# pendentes é testado pelo menos a cada HOST_BACKOFF_MAX_SECONDS.
IDLE_FORGET_MS = 3_600_000

# Volta do destino (D-86): espera mínima entre duas antecipações do mesmo destino. Dobra enquanto
# ele continua oscilando, até o teto: num servidor em que uma rota responde e outra falha sempre,
# a rota ruim não pode ganhar uma tentativa extra a cada resposta boa da outra.
RECOVERY_WAIT_MS = 300_000
RECOVERY_WAIT_MAX_MS = 6 * 3_600_000

# Fila grande de um destino fora do ar (D-87): espalhada por no máximo este tempo, o mesmo teto
# da espera entre as tentativas de uma chave.
SPREAD_MAX_MS = 6 * 3_600_000


@dataclass
class _Failing:
    failures: int  # falhas seguidas
    since: int  # início da sequência (ms)
    until: int = 0  # antes disto, o destino degradado não recebe envio (ms)
    last: int = 0  # última observação (ms)


def host_failed(status_code: int | None, success: bool) -> bool:
    """A tentativa indica problema no servidor do destino (e não numa URL ou num payload)?"""
    if success:
        return False
    return status_code is None or status_code >= 500 or status_code == 429


def parse_retry_after(value: str | None, now_s: float) -> float | None:
    """``Retry-After`` em segundos (número ou data HTTP). ``None`` se ausente ou inválido."""
    if not value:
        return None
    value = value.strip()
    if value.isdigit():
        return float(value)
    try:
        when = parsedate_to_datetime(value)
    except (TypeError, ValueError, IndexError):
        return None
    if when is None or when.tzinfo is None:
        return None
    return max(0.0, when.timestamp() - now_s)


class HostHealth:
    """Estado dos destinos no laço do worker (sem lock: só o laço mexe)."""

    def __init__(
        self,
        degrade_after: int,
        backoff_seconds: float,
        backoff_max_seconds: float,
        share: float,
        concurrency: int,
        per_host: int,
    ) -> None:
        self.degrade_after = degrade_after
        self.backoff_ms = int(backoff_seconds * 1000)
        self.backoff_max_ms = int(max(backoff_seconds, backoff_max_seconds) * 1000)
        self.per_host = per_host
        # Vagas de envio que os degradados podem ocupar juntos.
        self.cap = max(1, int(concurrency * share))
        self._ok: dict[str, int] = {}  # respondeu normalmente (última vez, ms)
        self._failing: dict[str, _Failing] = {}
        self._recovered: set[str] = set()  # voltaram e ainda não tiveram a fila antecipada
        self._recovery: dict[str, tuple[int, int]] = {}  # última antecipação e espera (ms)
        self._last_forget = 0
        self.degraded_total = 0  # destinos degradados agora (métrica)

    @property
    def enabled(self) -> bool:
        return self.degrade_after > 0

    def degraded(self, host: str) -> bool:
        state = self._failing.get(host)
        return state is not None and state.failures >= self.degrade_after

    def restricted(self, host: str) -> bool:
        """Destino sem resposta normal recente (novo ou falhando): reserva sem vez volta ao
        banco em vez de esperar na fila local."""
        return self.enabled and host not in self._ok

    def trust(self, host: str, now: int) -> None:
        """Destino fora da conta (``test://``, D-45): vale como saudável."""
        self._ok[host] = now

    def room(self, host: str, now: int, in_flight: Mapping[str, int]) -> bool:
        """Um envio novo para ``host`` pode começar agora?"""
        sending = in_flight.get(host, 0)
        if not self.enabled or host in self._ok:
            return sending < self.per_host
        state = self._failing.get(host)
        if state is None:
            return sending == 0  # ainda sem resposta neste processo: um por vez
        if state.failures < self.degrade_after:
            return sending < self.per_host
        if sending or now < state.until:
            return False
        return self._busy(in_flight) < self.cap

    def _busy(self, in_flight: Mapping[str, int]) -> int:
        return sum(in_flight.get(h, 0) for h in self._failing if self.degraded(h))

    def exclusions(self, now: int, in_flight: Mapping[str, int]) -> set[str]:
        """Destinos que a próxima reserva deve pular: degradados sem vez agora e destinos novos
        que já têm o seu envio em andamento."""
        if not self.enabled:
            return set()
        out = {
            h
            for h, c in in_flight.items()
            if c > 0 and h not in self._ok and h not in self._failing
        }
        degraded = [(h, s) for h, s in self._failing.items() if s.failures >= self.degrade_after]
        if degraded:
            if sum(in_flight.get(h, 0) for h, _ in degraded) >= self.cap:
                out.update(h for h, _ in degraded)
            else:
                out.update(h for h, s in degraded if in_flight.get(h, 0) > 0 or now < s.until)
        return out

    def observe(
        self,
        host: str,
        status_code: int | None,
        success: bool,
        now: int,
        retry_after: float | None = None,
    ) -> int | None:
        """Registra o resultado de um envio para ``host``. Devolve o fim do recuo (ms) se o
        destino está degradado depois deste resultado, para reagendar as pendentes dele."""
        if not self.enabled:
            return None
        if not host_failed(status_code, success):
            state = self._failing.pop(host, None)
            if state is not None or host not in self._ok:
                self._recovered.add(host)
            self._ok[host] = now
            if state is not None and state.failures >= self.degrade_after:
                self.degraded_total -= 1
                log.info(
                    "destino %s normalizado após %d falhas seguidas em %.0f s",
                    host,
                    state.failures,
                    (now - state.since) / 1000,
                )
            return None
        self._ok.pop(host, None)
        self._recovered.discard(host)
        state = self._failing.get(host)
        if state is None:
            state = self._failing[host] = _Failing(failures=0, since=now)
        state.failures += 1
        state.last = now
        level = state.failures - self.degrade_after
        if level < 0:
            return None
        delay = min(self.backoff_ms * 2 ** min(level, 30), self.backoff_max_ms)
        if retry_after is not None:
            delay = max(delay, min(int(retry_after * 1000), self.backoff_max_ms))
        state.until = max(state.until, now + delay)
        if level == 0:
            self.degraded_total += 1
            log.warning(
                "destino %s degradado (%s): um envio por vez, próximo em %.0f s",
                host,
                f"HTTP {status_code}" if status_code is not None else "sem resposta",
                delay / 1000,
            )
        return state.until

    def outage_ms(self, host: str, now: int) -> int:
        """Há quanto tempo o destino falha, até ``SPREAD_MAX_MS``: por quanto tempo a fila dele
        pode ser espalhada (D-87)."""
        state = self._failing.get(host)
        return 0 if state is None else min(max(0, now - state.since), SPREAD_MAX_MS)

    def take_recovery(self, host: str, now: int) -> bool:
        """``host`` voltou e é hora de antecipar as entregas dele? Cedo demais desde a última
        antecipação, fica marcado, e uma resposta normal mais adiante pergunta de novo."""
        if host not in self._recovered:
            return False
        last, wait = self._recovery.get(host, (0, 0))
        if wait and now - last < wait:
            return False
        self._recovered.discard(host)
        oscillating = wait and now - last < 2 * wait
        wait = min(2 * wait, RECOVERY_WAIT_MAX_MS) if oscillating else RECOVERY_WAIT_MS
        self._recovery[host] = (now, wait)
        return True

    def snapshot(self) -> list[dict[str, Any]]:
        """Destinos degradados agora, para o painel e o link de análise. Chamado de outra
        thread (rota da API): copia o dicionário de uma vez e tolera uma mudança no meio."""
        try:
            items = list(self._failing.items())
        except RuntimeError:
            return []
        out = [
            {"host": h, "failures": s.failures, "since": s.since, "next_test_at": s.until or None}
            for h, s in items
            if s.failures >= self.degrade_after and self.enabled
        ]
        return sorted(out, key=lambda x: x["since"])

    def reset(self, host: str | None = None) -> None:
        """Esquece as falhas de ``host`` (ou de todos): o próximo envio sai sem esperar o recuo,
        um por vez até a primeira resposta, como num destino novo."""
        hosts = [host] if host is not None else list(self._failing)
        for h in hosts:
            state = self._failing.pop(h, None)
            if state is not None and state.failures >= self.degrade_after:
                self.degraded_total -= 1

    def forget_idle(self, now: int) -> bool:
        """Tira da memória destinos sem observação há ``IDLE_FORGET_MS`` (confere a cada
        minuto). Devolve se conferiu."""
        if now - self._last_forget < 60_000:
            return False
        self._last_forget = now
        for host in [h for h, t in self._ok.items() if now - t > IDLE_FORGET_MS]:
            del self._ok[host]
            self._recovered.discard(host)
        for host in [h for h, (t, w) in self._recovery.items() if now - t > 2 * w]:
            del self._recovery[host]
        for host in [h for h, s in self._failing.items() if now - s.last > IDLE_FORGET_MS]:
            if self._failing.pop(host).failures >= self.degrade_after:
                self.degraded_total -= 1
        return True
