"""Reciclagem do processo e teto de memória (D-71).

Rede de segurança contra acúmulo de memória (fragmentação, caches que só crescem): o processo
sai de forma ordenada depois de N requisições (API) ou N tentativas de entrega (modo
``worker``), com um sorteio de 0 a JITTER somado para que vários processos não reciclem juntos,
ou quando a memória residente (RSS) passa de ``MAX_RSS_MIB``.

- ``serve`` e ``api`` com um processo rodam sob um supervisor mínimo (:func:`supervise`): a
  CLI abre a porta e vira o supervisor (``exec``), que cria o filho que atende. Quando o filho
  sai, o supervisor cria outro **só depois** de o anterior terminar (no SQLite, um único worker
  e um único dono do spool por vez). A porta continua aberta no supervisor durante a troca: as
  conexões novas esperam na fila do kernel em vez de receber "connection refused".
- ``api`` com vários processos usa o supervisor do próprio uvicorn (``limit_max_requests``).
- ``worker`` sai com código 0 e o Docker sobe outro (``restart: unless-stopped``).

O supervisor também vigia o filho (D-86): um processo vivo que parou de responder (laço de
eventos preso, processo suspenso) é encerrado, e outro sobe no lugar.

Este módulo só importa a biblioteca padrão: o processo pai do supervisor fica leve.
"""

from __future__ import annotations

import contextlib
import faulthandler
import gc
import logging
import os
import random
import select
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .config import Settings
    from .metrics import Metrics

log = logging.getLogger("mensageiro.recycle")  # também quando roda com -m

# Mesmo código do uvicorn: falha na partida (app, banco, porta). O pai não tenta de novo.
STARTUP_FAILURE = 3
RSS_CHECK_SECONDS = 30.0
# O teto de RSS só vale depois de um tempo no ar: um teto abaixo do que o processo usa logo
# depois da partida reciclaria em laço, sem dar tempo de atender nada.
RSS_MIN_UPTIME_SECONDS = 60.0
# Filho que sai antes disto (sem ser falha de partida) espera um pouco antes de subir outro.
CHILD_MIN_LIFE_SECONDS = 5.0

# Vigia (D-86). O filho escreve no pipe quantos segundos pode ficar calado; se passar disso, o
# supervisor o encerra. O motivo do reinício vai para o filho seguinte, que o põe na auditoria.
WATCH_FD_ENV = "MENSAGEIRO_WATCH_FD"
RESTART_REASON_ENV = "MENSAGEIRO_RESTART_REASON"
WATCH_POLL_SECONDS = 1.0
# Depois de pedir as pilhas das threads (SIGUSR1), espera a escrita no log antes do SIGKILL.
STUCK_DUMP_SECONDS = 1.0
STUCK_EXIT = 70


def read_rss_bytes() -> int | None:
    """Memória residente deste processo, de ``/proc/self/statm``. ``None`` fora do Linux."""
    try:
        with open("/proc/self/statm", "rb") as f:
            resident_pages = int(f.read().split()[1])
        return resident_pages * os.sysconf("SC_PAGE_SIZE")
    except (OSError, ValueError, IndexError):
        return None


def with_jitter(limit: int, jitter: int, rng: random.Random | None = None) -> int | None:
    """Limite efetivo deste processo: ``limit`` + sorteio de 0 a ``jitter``. 0 desliga (None)."""
    if limit <= 0:
        return None
    return limit + (rng or random).randint(0, max(0, jitter))


def enabled(settings: Settings) -> bool:
    """A API recicla (por requisições ou por RSS)? Sem nenhum dos dois, roda num processo só,
    como antes da 1.4.0."""
    return settings.max_requests > 0 or settings.max_rss_mib > 0


def freeze_heap(settings: Settings) -> None:
    """``gc.freeze()``: tira da coleta os objetos criados até aqui (módulos, app, serviços),
    que vivem até o fim do processo. O coletor deixa de percorrê-los a cada coleta da geração
    mais velha (menos CPU e menos páginas tocadas à toa)."""
    if settings.gc_freeze:
        gc.collect()
        gc.freeze()


class Recycler:
    """Decide e dispara a reciclagem deste processo. Um por processo.

    ``trigger`` para o processo de forma ordenada (o mesmo caminho do SIGTERM: para de
    reservar entregas, drena, fecha o spool e sai). ``blocker`` devolve um motivo para adiar
    (ex.: banco fora: um processo novo esperaria o banco na partida em vez de aceitar pedidos
    pelo spool, D-04)."""

    def __init__(
        self,
        settings: Settings,
        metrics: Metrics | None,
        trigger: Callable[[], object],
        blocker: Callable[[], str | None] | None = None,
    ) -> None:
        self.metrics = metrics
        self.trigger = trigger
        self.blocker = blocker
        self.max_rss = settings.max_rss_mib * 1024**2 if settings.max_rss_mib > 0 else None
        self.reason: str | None = None
        self.started = time.monotonic()
        self._deferred: str | None = None
        self._lock = threading.Lock()
        self._watch: threading.Thread | None = None

    @property
    def recycling(self) -> bool:
        return self.reason is not None

    def request(self, reason: str, message: str, warning: bool = False) -> bool:
        """Pede a reciclagem (``reason``: requests, deliveries ou rss). Devolve se disparou.
        Repetir depois de disparar não faz nada; adiada, vale pedir de novo depois."""
        with self._lock:
            if self.reason is not None:
                return False
            blocked = self.blocker() if self.blocker is not None else None
            if blocked:
                if blocked != self._deferred:
                    log.warning("reciclagem adiada (%s): %s", reason, blocked)
                    self._deferred = blocked
                return False
            self._deferred = None
            self.reason = reason
        log.log(logging.WARNING if warning else logging.INFO, "%s", message)
        if self.metrics is not None:
            self.metrics.recycles.labels(reason=reason).inc()
        self.trigger()
        return True

    def check_rss(self) -> bool:
        """Uma conferência do teto de RSS; devolve se disparou a reciclagem."""
        if self.max_rss is None or self.reason is not None:
            return False
        if time.monotonic() - self.started < RSS_MIN_UPTIME_SECONDS:
            return False
        rss = read_rss_bytes()
        if rss is None or rss <= self.max_rss:
            return False
        return self.request(
            "rss",
            f"reciclando o processo: RSS de {rss / 1024**2:.0f} MiB acima de MAX_RSS_MIB "
            f"({self.max_rss // 1024**2} MiB)",
            warning=True,
        )

    def start_rss_watch(self, interval: float = RSS_CHECK_SECONDS) -> None:
        """Confere o RSS a cada ``interval`` segundos numa thread própria (fora do laço de
        eventos, que pode estar ocupado). Fora do Linux, ou com o teto desligado, não faz nada."""
        if self.max_rss is None or read_rss_bytes() is None or self._watch is not None:
            return

        def loop() -> None:
            while self.reason is None:
                time.sleep(interval)
                try:
                    self.check_rss()
                except Exception:  # a conferência nunca derruba o processo
                    log.exception("falha ao conferir o RSS do processo")

        self._watch = threading.Thread(target=loop, name="mensageiro-rss", daemon=True)
        self._watch.start()


class Heartbeat:
    """Batimento do laço de eventos (D-86). ``beat(n)``: "se eu ficar mais de ``n`` segundos sem
    bater, estou travado". Com supervisor, quem confere é ele, pelo pipe. Sem supervisor (modo
    ``worker``, ou reciclagem desligada), uma thread deste processo confere e o encerra, para o
    Docker subir outro.

    O silêncio é contado em conferências de um segundo, e não pelo relógio: um contêiner ou uma
    VM em pausa para os dois lados, e a volta não pode parecer travamento."""

    def __init__(self, seconds: float, fd: int | None = None) -> None:
        self.seconds = seconds
        self.fd = fd
        self._allowed: float | None = None  # sem batimento ainda: partida (migration, banco)
        self._beats = 0
        self._watch: threading.Thread | None = None

    @property
    def enabled(self) -> bool:
        return self.seconds > 0

    def beat(self, seconds: float | None = None) -> None:
        if not self.enabled:
            return
        allowed = max(self.seconds, seconds or 0)
        self._allowed = allowed
        self._beats += 1
        if self.fd is not None:
            # Pipe cheio (supervisor parado) ou fechado: o batimento nunca atrapalha o serviço.
            with contextlib.suppress(OSError):
                os.write(self.fd, b"%d\n" % int(allowed))

    def start(self, on_stuck: Callable[[], object] | None = None) -> None:
        if not self.enabled:
            return
        if self.fd is not None:
            os.set_blocking(self.fd, False)
            with contextlib.suppress(AttributeError, ValueError, OSError, RuntimeError):
                faulthandler.register(signal.SIGUSR1, all_threads=True)
            return
        if self._watch is not None:
            return

        def loop() -> None:
            seen, silent = -1, 0.0
            while True:
                time.sleep(WATCH_POLL_SECONDS)
                silent = 0.0 if self._beats != seen else silent + WATCH_POLL_SECONDS
                seen = self._beats
                if self._allowed is not None and silent > self._allowed:
                    (on_stuck or _exit_stuck)()
                    return

        self._watch = threading.Thread(target=loop, name="mensageiro-vigia", daemon=True)
        self._watch.start()


def _exit_stuck() -> None:
    log.error("o processo parou de responder; encerrando para subir outro (D-86)")
    with contextlib.suppress(Exception):
        faulthandler.dump_traceback(all_threads=True)
    os._exit(STUCK_EXIT)


def _wait_child(
    child: subprocess.Popen[bytes], watch: int, stopping: Callable[[], bool]
) -> tuple[int, bool]:
    """Espera o filho sair. Devolve o código e se foi preciso encerrá-lo por estar travado."""
    allowed: float | None = None
    silent = 0.0
    data = b""
    poll: float = WATCH_POLL_SECONDS
    while True:
        try:
            ready, _, _ = select.select([watch], [], [], poll)
        except InterruptedError:  # pragma: no cover - o Python refaz a chamada (PEP 475)
            continue
        if ready:
            chunk = os.read(watch, 4096)
            if not chunk:  # o filho saiu (o pipe fechou)
                return child.wait(), False
            *lines, data = (data + chunk).split(b"\n")
            if lines and lines[-1].isdigit():
                allowed, silent = float(lines[-1]), 0.0
            continue
        code = child.poll()
        if code is not None:
            return code, False
        silent += poll
        if allowed is None or silent <= allowed:
            continue
        log.error(
            "processo filho [%d] sem responder há %.0f s%s; encerrando",
            child.pid,
            silent,
            " no desligamento" if stopping() else "",
        )
        with contextlib.suppress(ProcessLookupError):
            child.send_signal(signal.SIGUSR1)  # as pilhas das threads vão para o log
            time.sleep(STUCK_DUMP_SECONDS)
            child.kill()
        return child.wait(), True


def supervise(
    command: list[str], env: dict[str, str] | None = None, pass_fds: tuple[int, ...] = ()
) -> int:
    """Roda ``command`` num processo filho e sobe outro quando ele sai (reciclagem ou queda).

    A porta já está aberta (``pass_fds``) e fica aberta aqui enquanto não há filho: as conexões
    esperam na fila do kernel. Um filho novo só nasce depois que o anterior terminou.
    SIGTERM/SIGINT vão para o filho (desligamento ordenado, D-69) e o supervisor sai depois
    dele, sem subir outro. Falha na partida do filho (código 3) encerra o supervisor com o
    mesmo código: o Docker reinicia o contêiner. Filho que para de bater é encerrado (D-86).

    Cada filho é um interpretador novo, e não um ``fork``: o pai copiado pelo ``fork`` levava
    junto pydantic, uvicorn e a CLI (~38 MiB), e essas páginas deixam de ser compartilhadas à
    medida que o filho escreve nelas (medido: +21 MiB de PSS em 12 min). Este processo só
    importa a biblioteca padrão."""
    stopping = False
    current: subprocess.Popen[bytes] | None = None

    def on_signal(sig: int, _frame: Any) -> None:
        nonlocal stopping
        stopping = True
        # Sem consultar o estado do filho aqui (waitpid dentro do manipulador disputaria com o
        # wait); se ele já saiu, o kill não encontra o processo.
        if current is not None:
            with contextlib.suppress(ProcessLookupError):
                os.kill(current.pid, signal.SIGTERM)

    handled = (signal.SIGTERM, signal.SIGINT)
    previous = {sig: signal.signal(sig, on_signal) for sig in handled}
    quick_exits = 0
    reason: str | None = None
    base = dict(os.environ if env is None else env)
    base.pop(RESTART_REASON_ENV, None)
    try:
        while not stopping:
            started = time.monotonic()
            watch, beat = os.pipe()
            child_env = {**base, WATCH_FD_ENV: str(beat)}
            if reason is not None:
                child_env[RESTART_REASON_ENV] = reason
            try:
                current = subprocess.Popen(  # noqa: S603
                    command, env=child_env, pass_fds=(*pass_fds, beat)
                )
            except BaseException:
                os.close(watch)
                raise
            finally:
                os.close(beat)
            if stopping:  # o sinal chegou durante a criação do filho
                on_signal(signal.SIGTERM, None)
            log.info("processo filho [%d] iniciado", current.pid)
            try:
                code, stuck = _wait_child(current, watch, lambda: stopping)
            finally:
                os.close(watch)
            if stopping:
                break
            if code == STARTUP_FAILURE:
                log.error("processo filho [%d] falhou na partida; encerrando", current.pid)
                return STARTUP_FAILURE
            if code == 0:
                log.info("processo filho [%d] reciclado; subindo outro", current.pid)
                quick_exits = 0
                reason = None
                continue
            reason = "travado" if stuck else f"código {code}"
            log.error(
                "processo filho [%d] terminou com código %s; subindo outro", current.pid, code
            )
            quick_exits = (
                quick_exits + 1 if time.monotonic() - started < CHILD_MIN_LIFE_SECONDS else 0
            )
            if quick_exits:
                time.sleep(min(2.0**quick_exits, 30.0))
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)
    return 0


LISTEN_FD_ENV = "MENSAGEIRO_LISTEN_FD"


def main(argv: list[str] | None = None) -> None:
    """``python -m mensageiro.recycle <fd> <serve|api> <nível de log>``: o supervisor. A CLI
    abre a porta e troca de processo (``exec``) para este, que fica com o PID (o 1 no Docker)."""
    fd_text, mode, level = (argv if argv is not None else sys.argv[1:])[:3]
    logging.basicConfig(
        level=level.upper(),
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
        stream=sys.stdout,
    )
    fd = int(fd_text)
    env = {**os.environ, LISTEN_FD_ENV: str(fd)}
    command = [sys.executable, "-m", "mensageiro", mode]
    sys.exit(supervise(command, env=env, pass_fds=(fd,)))


if __name__ == "__main__":
    main()
