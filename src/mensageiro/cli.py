"""Linha de comando: ``mensageiro serve|api|worker|migrate|maintenance|...``."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import logging
import os
import signal
import sqlite3
import sys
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


def _require_tokens(settings: Settings) -> None:
    if not settings.api_tokens:
        sys.exit("MENSAGEIRO_API_TOKENS não definido: configure ao menos um token para a API.")


def _run_http(settings: Settings, run_worker: bool) -> None:
    import uvicorn

    from .api.app import create_app
    from .services import build_services

    _require_tokens(settings)
    limit = settings.http_limit_concurrency
    if limit is None:
        # Teto alto: recusar pedido de envio é o pior resultado. Acima disso, 503 e o cliente
        # tenta de novo; abaixo, os PUTs esperam a vez ou vão para o spool.
        limit = 1024
    target: object
    workers = None
    if settings.api_workers > 1 and not run_worker:
        # Vários processos: migra uma vez aqui e cada processo monta seus serviços.
        from .db import Database
        from .services import wait_and_migrate

        if settings.auto_migrate:
            db = Database(settings)
            wait_and_migrate(db, settings)  # espera o banco subir (STARTUP_DB_WAIT_SECONDS)
            db.dispose()
        os.environ["MENSAGEIRO_AUTO_MIGRATE"] = "false"
        target, workers = "mensageiro.api.app:app_from_env", settings.api_workers
    else:
        if settings.api_workers > 1:
            logging.getLogger(__name__).warning(
                "MENSAGEIRO_API_WORKERS só vale no modo api; serve usa um processo"
            )
        target = create_app(build_services(settings), run_worker=run_worker)
    options: dict[str, Any] = {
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
    if workers is not None:
        uvicorn.run(target, factory=True, workers=workers, **options)
        return
    config = uvicorn.Config(target, **options)
    hook = getattr(getattr(target, "state", None), "begin_shutdown", None)
    server = _server_class()(config, hook)
    server.run()
    if not server.started:
        sys.exit(3)  # STARTUP_FAILURE, como no uvicorn.run


HEADER_MAX_BYTES = 32 * 1024


def _server_class() -> type:
    import uvicorn

    class Server(uvicorn.Server):
        """Servidor do uvicorn que avisa a aplicação assim que chega o sinal de parada.

        O uvicorn só chama o lifespan (onde o worker parava) depois de esperar as conexões
        HTTP; até lá o worker do ``serve`` continuava reservando entregas. Com o aviso, o worker
        para de reservar na hora e drena em paralelo com as conexões."""

        def __init__(self, config: Any, on_exit: Any = None) -> None:
            super().__init__(config)
            self.on_exit = on_exit

        def handle_exit(self, sig: int, frame: Any) -> None:
            super().handle_exit(sig, frame)
            if self.on_exit is not None:
                with contextlib.suppress(Exception):  # manipulador de sinal: nunca levanta
                    self.on_exit()

    return Server


def _run_worker(settings: Settings) -> None:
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
    )

    async def main() -> None:
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(sig, worker.stop)
        await worker.run()

    asyncio.run(main())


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

    settings = Settings()
    _setup_logging(settings.log_level)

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
    elif args.command == "reencrypt-secrets":
        from sqlalchemy import select, update

        from .schema import ignored, webhooks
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


if __name__ == "__main__":
    main()
