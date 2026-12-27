"""Linha de comando: ``mensageiro serve|api|worker|migrate|maintenance|...``."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import logging
import os
import signal
import socket
import sqlite3
import sys
import time
from typing import Any

from . import __version__
from .config import Settings


def _setup_logging(level: str) -> None:
    logging.basicConfig(
        level=level.upper(),
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
        stream=sys.stdout,
    )
    # httpx registraria cada URL de destino em INFO; alembic repete o contexto a cada /ready.
    for noisy in ("httpx", "httpcore", "alembic"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


def _startup_problem(exc: BaseException, settings: Settings | None = None) -> str | None:
    """Falha de partida que quem opera resolve: o que aconteceu e o que fazer, numa frase. O
    resto (defeito) continua saindo com o traceback."""
    from pydantic import ValidationError
    from pydantic_settings import SettingsError
    from sqlalchemy.exc import OperationalError

    from .api.errors import error_text
    from .config import ConfigError
    from .db import corruption

    if isinstance(exc, ValidationError) and exc.title == "Settings":
        lines = []
        for error in exc.errors():
            name = "MENSAGEIRO_" + str(error["loc"][0]).upper() if error["loc"] else "configuração"
            lines.append(f"{name}: {error_text(error)}")  # sem o valor: pode ser um token
        return "configuração inválida: " + "; ".join(lines)
    if isinstance(exc, (ConfigError, SettingsError)):
        return f"configuração inválida: {exc}"
    damaged = corruption(exc)
    if damaged and settings is not None:
        from .backup import latest_backup

        copy = latest_backup(settings.backup_path)
        return f"o banco SQLite está corrompido ({damaged}). " + (
            f"Com o serviço parado, rode `mensageiro restore` para conferir o último backup "
            f"({copy}) e ver o que seria restaurado."
            if copy
            else f"Não há backup automático em {settings.backup_path}: guarde uma cópia do "
            "arquivo antes de qualquer tentativa de conserto."
        )
    if isinstance(exc, OperationalError):
        return f"banco indisponível: {str(exc.orig).strip().splitlines()[0][:300]}"
    return None


def _require_tokens(settings: Settings) -> None:
    if not settings.api_tokens:
        sys.exit("MENSAGEIRO_API_TOKENS não definido: configure ao menos um token para a API.")


def _run_http(settings: Settings, run_worker: bool) -> None:
    import uvicorn

    from . import recycle

    _require_tokens(settings)
    options = _uvicorn_options(settings)
    if settings.api_workers > 1 and not run_worker:
        # Vários processos: migra uma vez aqui e cada processo monta seus serviços.
        from .db import Database
        from .services import wait_and_migrate

        if settings.auto_migrate:
            db = Database(settings)
            wait_and_migrate(db, settings)  # espera o banco subir (STARTUP_DB_WAIT_SECONDS)
            db.dispose()
        os.environ["MENSAGEIRO_AUTO_MIGRATE"] = "false"
        # D-71: cada processo recicla sozinho, e o supervisor do uvicorn sobe outro no lugar.
        uvicorn.run(
            "mensageiro.api.app:app_from_env",
            factory=True,
            workers=settings.api_workers,
            limit_max_requests=settings.max_requests or None,
            limit_max_requests_jitter=settings.max_requests_jitter,
            **options,
        )
        return
    if settings.api_workers > 1:
        logging.getLogger(__name__).warning(
            "MENSAGEIRO_API_WORKERS só vale no modo api; serve usa um processo"
        )
    listen_fd = os.environ.get(recycle.LISTEN_FD_ENV)
    if listen_fd is not None:  # filho do supervisor: a porta já está aberta
        sock = socket.socket(fileno=int(listen_fd))
        _serve_http(settings, run_worker, options, sock)
        return
    if not recycle.enabled(settings):
        _serve_http(settings, run_worker, options)
        return
    # D-71: abre a porta e vira o supervisor (só biblioteca padrão, ~12 MiB), que fica com ela
    # e sobe um filho por vez; cada filho atende até reciclar. O PID continua o mesmo (o 1 no
    # Docker recebe o SIGTERM e repassa ao filho).
    try:
        sock = uvicorn.Config("mensageiro.api.app:app_from_env", **options).bind_socket()
    except SystemExit as exc:
        sys.exit(
            f"não foi possível abrir a porta {settings.port} em {settings.host}: outro processo a "
            "usa, ou falta permissão. Mude MENSAGEIRO_PORT ou pare o outro processo."
            if exc.code
            else 0
        )
    sys.stdout.flush()
    mode = "serve" if run_worker else "api"
    supervisor = ["-m", "mensageiro.recycle", str(sock.fileno()), mode, settings.log_level]
    os.execv(sys.executable, [sys.executable, *supervisor])  # noqa: S606


def _uvicorn_options(settings: Settings) -> dict[str, Any]:
    limit = settings.http_limit_concurrency
    if limit is None:
        # Teto alto: recusar pedido de envio é o pior resultado. Acima disso, 503 e o cliente
        # tenta de novo; abaixo, os PUTs esperam a vez ou vão para o spool.
        limit = 1024
    return {
        "host": settings.host,
        "port": settings.port,
        "log_level": settings.log_level,
        "limit_concurrency": limit,
        "proxy_headers": True,
        "forwarded_allow_ips": ",".join(settings.forwarded_allow_ips),  # D-61
        "access_log": False,
        # Orçamento do desligamento (o compose dá 30 s até o SIGKILL): a espera das conexões
        # HTTP e o dreno do worker correm juntos, cada um com SHUTDOWN_GRACE_SECONDS (20 s), e
        # depois vem o fechamento (ingestão, spool: até 5 s). Antes era grace + 5 só para o HTTP
        # e, depois dele, até grace para o worker: 45 s, e o contêiner morria com 137.
        "timeout_graceful_shutdown": max(1, int(settings.shutdown_grace_seconds)),
        # Keep-alive acima do ocioso do proxy (Caddy: 60 s em deploy/): sem 502 por conexão
        # reaproveitada que o uvicorn fechou.
        "timeout_keep_alive": settings.http_keepalive_seconds,
        # Cabeçalhos maiores que isto (requisição incompleta acumulando) derrubam a conexão
        # (implementação h11; o padrão do h11 é 16 KiB).
        "h11_max_incomplete_event_size": HEADER_MAX_BYTES,
    }


def _serve_http(
    settings: Settings, run_worker: bool, options: dict[str, Any], sock: Any = None
) -> None:
    """Monta a app e atende. Com ``sock`` (porta herdada do supervisor), é o processo filho
    que recicla (D-71)."""
    import uvicorn

    from . import recycle
    from .api.app import create_app
    from .services import build_services

    # Lidos e retirados: não são configuração, e um processo criado por este não deve herdá-los.
    watch_fd = os.environ.pop(recycle.WATCH_FD_ENV, None)
    restart_reason = os.environ.pop(recycle.RESTART_REASON_ENV, None)
    try:
        target = create_app(build_services(settings), run_worker=run_worker)
    except Exception as exc:
        if sock is None:
            raise
        problem = _startup_problem(exc, settings)
        logger = logging.getLogger(__name__)
        if problem:
            logger.error("falha na partida: %s", problem)
        else:
            logger.exception("falha na partida do processo")
        sys.exit(recycle.STARTUP_FAILURE)  # o supervisor não tenta de novo em laço
    config = uvicorn.Config(target, **options)
    hook = target.state.begin_shutdown
    server = _server_class()(config, hook)
    if sock is not None:
        server.max_requests = recycle.with_jitter(
            settings.max_requests, settings.max_requests_jitter
        )
        server.recycler = recycle.Recycler(
            settings, target.state.metrics, server.begin_recycle, target.state.recycle_blocker
        )
        server.recycler.start_rss_watch()
        server.app_state = target.state
        server.parent_pid = os.getppid()
    server.heartbeat = recycle.Heartbeat(
        settings.watchdog_seconds, int(watch_fd) if watch_fd is not None else None
    )
    # O desligamento e a reciclagem têm prazo próprio (dreno, ingestão, spool), com folga.
    server.exit_silence = settings.shutdown_grace_seconds + EXIT_SILENCE_MARGIN_SECONDS
    server.heartbeat.start()
    if restart_reason:
        target.state.record_restart(restart_reason)
    recycle.freeze_heap(settings)  # app e serviços montados: o que vem daqui é por requisição
    if sock is None:
        server.run()
    else:
        server.run(sockets=[sock])
    if not server.started:
        sys.exit(recycle.STARTUP_FAILURE)  # como no uvicorn.run


HEADER_MAX_BYTES = 32 * 1024
# Reciclagem (D-71): espera máxima para as conexões abertas fecharem antes de sair.
RECYCLE_DRAIN_SECONDS = 5.0
# Vigia (D-86): folga além de SHUTDOWN_GRACE_SECONDS para o processo terminar de sair.
EXIT_SILENCE_MARGIN_SECONDS = 40.0


def _server_class() -> type:
    import uvicorn

    class Server(uvicorn.Server):
        """Servidor do uvicorn que avisa a aplicação assim que chega o sinal de parada.

        O uvicorn só chama o lifespan (onde o worker parava) depois de esperar as conexões
        HTTP; até lá o worker do ``serve`` continuava reservando entregas. Com o aviso, o worker
        para de reservar na hora e drena em paralelo com as conexões.

        No processo filho do supervisor (D-71), também recicla: depois de ``max_requests``
        requisições (contadas pelo uvicorn) ou quando o ``recycler`` pede (teto de RSS). A
        reciclagem para de aceitar conexões (a porta segue aberta no pai e as novas esperam na
        fila do kernel), avisa o worker como no sinal e responde ``Connection: close`` nas
        conexões abertas, até elas fecharem ou ``RECYCLE_DRAIN_SECONDS``. Só então sai como no
        SIGTERM, mas com código 0, e o supervisor sobe outro. Fechar de cara uma conexão ociosa
        (o que o uvicorn faz no sinal) derrubava o pedido que o cliente mandasse nela no mesmo
        instante."""

        def __init__(self, config: Any, on_exit: Any = None) -> None:
            super().__init__(config)
            self.on_exit = on_exit
            self.max_requests: int | None = None
            self.recycler: Any = None
            self.app_state: Any = None
            self.recycle_requested = False
            self._drain_started: float | None = None
            self.parent_pid: int | None = None
            self.heartbeat: Any = None
            self.exit_silence = 0.0

        def handle_exit(self, sig: int, frame: Any) -> None:
            super().handle_exit(sig, frame)
            if self.on_exit is not None:
                with contextlib.suppress(Exception):  # manipulador de sinal: nunca levanta
                    self.on_exit()

        def begin_recycle(self) -> None:
            """Disparo da reciclagem (laço de eventos ou thread do RSS): o resto vem no tick."""
            self.recycle_requested = True
            if self.on_exit is not None:
                with contextlib.suppress(Exception):
                    self.on_exit()

        async def on_tick(self, counter: int) -> bool:
            should_exit = await super().on_tick(counter)
            if self.heartbeat is not None and (should_exit or counter % 10 == 0):
                self.heartbeat.beat(self.exit_silence if should_exit else None)
            if should_exit:
                return True
            if (
                self.parent_pid is not None
                and counter % 10 == 0
                and os.getppid() != self.parent_pid
                and not self.should_exit
            ):
                # O supervisor morreu (kill -9): sem ele, ninguém repassa o SIGTERM nem segura
                # a porta, e uma nova instância acharia a porta ocupada ou abriria o mesmo
                # SQLite junto com este processo. Para de forma ordenada (D-71).
                logging.getLogger(__name__).warning(
                    "supervisor [%d] terminou; encerrando o processo filho", self.parent_pid
                )
                self.parent_pid = None
                self.handle_exit(signal.SIGTERM, None)
                return self.should_exit
            limit, total = self.max_requests, self.server_state.total_requests
            if limit is not None and total >= limit and self.recycler is not None:
                self.recycler.request("requests", f"reciclando o processo após {total} requisições")
            if not self.recycle_requested:
                return False
            now = time.monotonic()
            if self._drain_started is None:
                self._drain_started = now
                for server in self.servers:
                    server.close()
                if self.app_state is not None:
                    self.app_state.close_connections = True
            if not self.server_state.connections or now - self._drain_started > (
                RECYCLE_DRAIN_SECONDS
            ):
                self.should_exit = True
                if self.heartbeat is not None:
                    self.heartbeat.beat(self.exit_silence)
            return self.should_exit

    return Server


def _run_worker(settings: Settings) -> None:
    from . import recycle
    from .services import build_services
    from .worker import Worker

    services = build_services(settings)
    worker = Worker(
        services.repo,
        services.maintenance,
        services.metrics,
        mode="worker",
        alerts_sync=services.alerts.sync_and_notify,
        alerts_outage=services.alerts.database_unreachable,
        max_deliveries=recycle.with_jitter(
            settings.worker_max_deliveries, settings.worker_max_deliveries_jitter
        ),
    )

    async def main() -> None:
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(sig, worker.stop)
        # D-71: reciclar é parar como no SIGTERM (drena e sai com 0); o Docker sobe outro.
        worker.recycler = recycle.Recycler(
            settings,
            services.metrics,
            lambda: loop.call_soon_threadsafe(worker.stop),
            lambda: "o worker não alcança o banco" if worker.db_failing else None,
        )
        worker.recycler.start_rss_watch()
        recycle.freeze_heap(settings)
        heartbeat = recycle.Heartbeat(settings.watchdog_seconds)
        heartbeat.start()

        async def beat() -> None:
            while True:
                heartbeat.beat(
                    settings.shutdown_grace_seconds + EXIT_SILENCE_MARGIN_SECONDS
                    if worker.stopping
                    else None
                )
                await asyncio.sleep(1)

        beating = asyncio.create_task(beat())
        try:
            await worker.run()
        finally:
            beating.cancel()

    asyncio.run(main())
    services.db.fold_wal()


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="mensageiro", description="Fila de webhooks por chave")
    parser.add_argument("--version", action="version", version=__version__)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("serve", help="API + worker no mesmo processo (instalação simples)")
    sub.add_parser("api", help="somente API")
    sub.add_parser("worker", help="somente processamento de entregas e manutenção")
    mig = sub.add_parser("migrate", help="aplica migrations")
    mig.add_argument("--revision", default="head")
    sub.add_parser("maintenance", help="executa uma rodada de manutenção/prune agora")
    sub.add_parser("gen-key", help="gera uma chave de criptografia (MENSAGEIRO_ENCRYPTION_KEYS)")
    sub.add_parser("gen-token", help="gera um token aleatório para MENSAGEIRO_API_TOKENS")
    sub.add_parser(
        "reencrypt-secrets", help="recifra todos os secrets com a primeira chave configurada"
    )
    trun = sub.add_parser(
        "test-run", help="cria cenários de teste (test://) para ver no painel (D-45)"
    )
    trun.add_argument("--user-id", help="user_id de teste (padrão: MENSAGEIRO_TEST_USER_ID)")
    bkp = sub.add_parser(
        "backup", help="cópia online do SQLite, conferida com integrity_check (PostgreSQL: pg_dump)"
    )
    bkp.add_argument("arquivo", help="arquivo de destino (ex.: /backup/mensageiro-2026-12-05.db)")
    bkp.add_argument("--force", action="store_true", help="sobrescreve o arquivo se existir")
    rst = sub.add_parser(
        "restore", help="troca o banco SQLite por um backup conferido (com o serviço parado)"
    )
    rst.add_argument("arquivo", nargs="?", help="cópia a usar (padrão: o último backup)")
    rst.add_argument("--sim", action="store_true", help="restaura; sem isto, só mostra o que faria")
    adq = sub.add_parser(
        "adequacy",
        help="roteiro de adequação (sequências A a L) contra uma URL: sidecar ou produção",
    )
    adq.add_argument("--url", required=True, help="ex.: https://mensageiro.exemplo.com")
    adq.add_argument("--token", default=os.environ.get("MENSAGEIRO_TOKEN"), help="token completo")
    adq.add_argument(
        "--ingest-token",
        default=os.environ.get("MENSAGEIRO_INGEST_TOKEN"),
        help="token de ingestão (sequência K)",
    )
    adq.add_argument(
        "--check-bad-token",
        action="store_true",
        help="testa também token de ingestão errado (conta para o banimento do seu IP)",
    )
    adq.add_argument("--wait", type=float, default=30.0, help="espera máxima por entrega (s)")
    adq.add_argument("--json", action="store_true", help="saída em JSON")
    adq.add_argument("--strict", action="store_true", help="avisos de configuração também falham")
    sub.add_parser("bans", help="lista os IPs banidos por token inválido")
    anl = sub.add_parser(
        "analysis-link", help="mostra o link de análise de hoje (D-74; precisa estar ligado)"
    )
    anl.add_argument(
        "--rotate", action="store_true", help="troca o link de hoje (auditado como cli)"
    )
    unb = sub.add_parser("unban", help="remove o banimento de um IP (auditado como cli)")
    unb.add_argument("ip")
    demo = sub.add_parser(
        "demo", help="servidor de demonstração com dados fictícios (sem rede, banco descartável)"
    )
    demo.add_argument("--token", default="demo", help="token do painel (padrão: demo)")
    demo.add_argument(
        "--keep", action="store_true", help="reaproveita o banco de uma demo anterior"
    )
    args = parser.parse_args(argv)

    if args.command == "adequacy":
        from .adequacy import main as adequacy_main

        if not args.token:
            sys.exit("informe --token (ou MENSAGEIRO_TOKEN)")
        sys.exit(adequacy_main(args))
    if args.command == "demo":
        from .demo import run_demo

        run_demo(token=args.token, keep=args.keep)
        return

    if args.command == "gen-key":
        from cryptography.fernet import Fernet

        print(Fernet.generate_key().decode())
        return
    if args.command == "gen-token":
        import secrets

        print(secrets.token_urlsafe(32))
        return

    settings: Settings | None = None
    try:
        settings = Settings()
        _setup_logging(settings.log_level)
        _run_command(args, settings)
    except Exception as exc:
        problem = _startup_problem(exc, settings)
        if problem is None:
            raise
        sys.exit(problem)


def _run_command(args: argparse.Namespace, settings: Settings) -> None:
    if args.command == "serve":
        _run_http(settings, run_worker=True)
    elif args.command == "api":
        _run_http(settings, run_worker=False)
    elif args.command == "worker":
        _run_worker(settings)
    elif args.command == "migrate":
        from .db import Database, migrate

        migrate(Database(settings), args.revision)
    elif args.command == "maintenance":
        from .services import build_services

        services = build_services(settings)
        result = services.maintenance.run_once()
        result["sqlite"] = (
            services.maintenance.sqlite_maintenance(force=True) if services.db.is_sqlite else None
        )
        affected = sum(v for v in result.values() if isinstance(v, int) and not isinstance(v, bool))
        services.repo.audit("cli", "maintenance", None, affected, json.dumps(result, default=str))
        print(json.dumps(result, indent=2))
        if result.get("errors"):
            sys.exit("manutenção incompleta: " + ", ".join(result["errors"]))
    elif args.command == "test-run":
        from .services import build_services
        from .testrun import run_id, scenario_requests, summary

        services = build_services(settings)
        user_id = args.user_id or settings.test_user_id
        run = run_id(services.repo.clock.now_ms())
        requests = scenario_requests(user_id, run)
        for outcome in services.repo.put_many(requests):
            if isinstance(outcome, Exception):
                raise SystemExit(f"falha ao criar cenário: {outcome}")
        services.repo.audit("cli", "test_run", user_id, len(requests), run)
        print(json.dumps(summary(user_id, run, requests), indent=2, ensure_ascii=False))
    elif args.command == "analysis-link":
        from .services import build_services

        services = build_services(settings)
        analysis = services.analysis
        if analysis is None or not analysis.enabled:
            sys.exit("link de análise desligado: defina MENSAGEIRO_ANALYSIS_LINK=true")
        if args.rotate:
            analysis.rotate("cli")
        info = analysis.link_info(settings.public_url or "")
        print(info["url"] if settings.public_url else info["path"])
        if not settings.public_url:
            print("(defina MENSAGEIRO_PUBLIC_URL para ver o endereço completo)", file=sys.stderr)
        from datetime import UTC, datetime

        until = datetime.fromtimestamp(info["expires_at"] / 1000, UTC)
        print(f"vale até {until:%Y-%m-%d %H:%M} UTC", file=sys.stderr)
    elif args.command in ("bans", "unban"):
        from .services import build_services

        services = build_services(settings)
        if args.command == "bans":
            print(json.dumps(services.bans.list(), indent=2, ensure_ascii=False))
        elif services.bans.unban(args.ip, "cli"):
            wait = settings.auth_ban_refresh_seconds
            print(f"banimento de {args.ip} removido (vale em até {wait:g}s no servidor)")
        else:
            sys.exit(f"{args.ip} não está banido")
    elif args.command == "backup":
        from pathlib import Path

        from .backup import backup_sqlite
        from .db import Database

        db = Database(settings)
        source = db.sqlite_path()
        db.dispose()
        if source is None:
            raise SystemExit(
                "backup só para SQLite em arquivo; no PostgreSQL use pg_dump (e guarde também "
                "MENSAGEIRO_ENCRYPTION_KEYS)."
            )
        try:
            result = backup_sqlite(source, Path(args.arquivo), overwrite=args.force)
        except (OSError, ValueError, RuntimeError, sqlite3.Error) as exc:
            raise SystemExit(f"backup falhou: {exc}") from exc
        print(json.dumps(result, indent=2, ensure_ascii=False))
    elif args.command == "restore":
        _restore(settings, args.arquivo, args.sim)
    elif args.command == "reencrypt-secrets":
        from sqlalchemy import select, update

        from .schema import destinations, ignored, webhooks
        from .services import build_services

        services = build_services(settings)
        box = services.repo.box

        def again(value: str | None) -> str | None:
            return box.reencrypt(value) if value else None

        count = 0
        with services.db.write() as conn:
            for wid, cur, prev, sens in conn.execute(
                select(
                    webhooks.c.id,
                    webhooks.c.secret_enc,
                    webhooks.c.secret_prev_enc,
                    webhooks.c.sensitive_enc,
                )
            ).all():
                conn.execute(
                    update(webhooks)
                    .where(webhooks.c.id == wid)
                    .values(
                        secret_enc=box.reencrypt(cur),
                        secret_prev_enc=again(prev),
                        sensitive_enc=again(sens),
                    )
                )
                count += 1
            for did, cur, prev in conn.execute(
                select(
                    destinations.c.id, destinations.c.secret_enc, destinations.c.secret_prev_enc
                ).where(destinations.c.secret_enc.is_not(None))
            ).all():
                conn.execute(
                    update(destinations)
                    .where(destinations.c.id == did)
                    .values(secret_enc=again(cur), secret_prev_enc=again(prev))
                )
                count += 1
            # Pedidos ignorados guardam o secret opcional e os campos protegidos do pedido.
            for iid, sec, sens in conn.execute(
                select(ignored.c.id, ignored.c.secret_enc, ignored.c.sensitive_enc).where(
                    (ignored.c.secret_enc.is_not(None)) | (ignored.c.sensitive_enc.is_not(None))
                )
            ).all():
                conn.execute(
                    update(ignored)
                    .where(ignored.c.id == iid)
                    .values(secret_enc=again(sec), sensitive_enc=again(sens))
                )
        services.repo.audit("cli", "reencrypt_secrets", None, count, None)
        print(f"{count} secrets recifrados")


def _restore(settings: Settings, arquivo: str | None, apply: bool) -> None:
    from pathlib import Path

    from .backup import latest_backup, restore_sqlite
    from .db import Database, known_revisions

    db = Database(settings)
    target = db.sqlite_path()
    db.dispose()
    if target is None:
        sys.exit("restore só para SQLite em arquivo; no PostgreSQL use pg_restore ou psql.")
    copy = Path(arquivo) if arquivo else latest_backup(settings.backup_path)
    if copy is None:
        sys.exit(f"nenhum backup em {settings.backup_path}; informe o arquivo.")
    try:
        result = restore_sqlite(
            target, copy, settings.backup_path, known_revisions(settings), apply
        )
    except (OSError, ValueError, sqlite3.Error) as exc:
        sys.exit(f"restauração não feita: {exc}")
    print(json.dumps(result, indent=2, ensure_ascii=False))
    if not apply:
        print(
            "\nNada foi alterado. O que mudou depois de last_change não está nesta cópia: pedidos "
            "aceitos depois dela somem, e os que ela tem como pendentes saem de novo, com o mesmo "
            "webhook-id. Para restaurar, repita com --sim.",
            file=sys.stderr,
        )


if __name__ == "__main__":
    main()
