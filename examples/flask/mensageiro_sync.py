"""Integração sugerida de um app Flask + SQLAlchemy (MySQL) com o mensageiro.

Ideia: o Flask não guarda fila de transições. Ele guarda **uma marca por pedido** dizendo
"a versão N deste pedido ainda não foi confirmada pelo mensageiro". O job reconstrói o
payload atual e publica de novo. A marca só sai se a versão confirmada ainda for a atual.

Requisitos: Flask-SQLAlchemy e httpx (ou requests). Adapte nomes de modelos e campos.

Fluxo:
    with db.session.begin():
        order.task_status = "entregue"
        order.status_version += 1            # mesma transação
        mark_pending(order)                   # marca durável, mesma transação
    publish_now(order.id)                     # melhor esforço, logo após o commit

    # e periodicamente (cron, APScheduler, Celery beat, `flask mensageiro-sync`):
    sync_pending()
"""

from __future__ import annotations

import logging
import os
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
from flask import Flask
from flask_sqlalchemy import SQLAlchemy
from sqlalchemy import BigInteger, DateTime, Integer, String, Text, delete, select
from sqlalchemy.orm import Mapped, mapped_column

log = logging.getLogger(__name__)
db = SQLAlchemy()

MENSAGEIRO_URL = os.environ.get("MENSAGEIRO_URL", "https://webhooks.seudominio.com")
MENSAGEIRO_TOKEN = os.environ.get("MENSAGEIRO_TOKEN", "")
TIMEOUT = httpx.Timeout(5.0, connect=2.0)


# ---------------------------------------------------------------- modelos
class Order(db.Model):  # type: ignore[name-defined,misc]
    """Seu modelo existente. Só precisa de um contador de versão do status."""

    __tablename__ = "orders"
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    user_id: Mapped[int] = mapped_column(BigInteger)
    task_status: Mapped[str] = mapped_column(String(32))
    callback_url: Mapped[str] = mapped_column(Text)
    # Incrementado na mesma transação de cada mudança de estado relevante.
    status_version: Mapped[int] = mapped_column(BigInteger, default=0)


class WebhookSync(db.Model):  # type: ignore[name-defined,misc]
    """Marca durável: no máximo uma linha por pedido."""

    __tablename__ = "webhook_sync"
    order_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    version: Mapped[int] = mapped_column(BigInteger)  # versão que precisa ser confirmada
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=lambda: datetime.now(UTC))


# ---------------------------------------------------------------- escrita
def mark_pending(order: Order) -> None:
    """Chame dentro da transação que alterou o pedido (upsert: a última versão vence)."""
    mark = db.session.get(WebhookSync, order.id)
    if mark is None:
        db.session.add(WebhookSync(order_id=order.id, version=order.status_version))
    elif order.status_version > mark.version:
        mark.version = order.status_version
        mark.updated_at = datetime.now(UTC)


# Estados finais do pedido: depois deles, reenvios atrasados de estados anteriores são
# ignorados pelo mensageiro (e ficam registrados, com opção de liberar).
TERMINAL_STATUSES = {"entregue", "cancelado"}


def build_payload(order: Order) -> dict[str, Any]:
    """Sempre a partir do estado atual: estados intermediários não importam."""
    return {
        "order_id": str(order.id),
        "task_status": order.task_status,
        "version": order.status_version,
    }


# ---------------------------------------------------------------- publicação
def publish(order_id: int) -> bool:
    """Publica o estado atual do pedido. True se o mensageiro confirmou a versão atual."""
    order = db.session.get(Order, order_id)
    if order is None:
        db.session.execute(delete(WebhookSync).where(WebhookSync.order_id == order_id))
        db.session.commit()
        return True
    version = order.status_version
    body = {
        "url": order.callback_url,
        "payload": build_payload(order),
        "source_version": version,
        "event": f"order.{order.task_status}",
        "user_id": str(order.user_id),
        "terminal": order.task_status in TERMINAL_STATUSES,
    }
    try:
        resp = httpx.put(
            f"{MENSAGEIRO_URL}/v1/webhooks/{order.user_id}:{order.id}",
            json=body,
            headers={"authorization": f"Bearer {MENSAGEIRO_TOKEN}"},
            timeout=TIMEOUT,
        )
    except httpx.HTTPError as exc:
        _record_failure(order_id, f"{type(exc).__name__}: {exc}")
        return False

    if resp.status_code in (200, 201, 202):
        # 202 = aceito no spool local do mensageiro (banco dele indisponível): já é durável.
        # 200 com "ignored": a chave já está em estado terminal; o mensageiro guardou o pedido
        # com o motivo (painel › Ignorados). Não há o que reenviar daqui.
        confirmed = version
    elif resp.status_code == 409:
        # O mensageiro já tem versão igual ou maior: nada a reenviar daqui.
        # 409 com versão igual significa conteúdo diferente na mesma versão: o pedido mudou
        # sem incrementar status_version. Isso é bug no app; a marca fica para investigação.
        current = resp.json().get("current_source_version")
        if current is None or current <= version:
            _record_failure(order_id, f"409: {resp.text[:200]}")
            return False
        confirmed = current
    else:
        _record_failure(order_id, f"HTTP {resp.status_code}: {resp.text[:200]}")
        return False

    # Remove a marca só se ninguém mudou o pedido depois da versão confirmada.
    db.session.execute(
        delete(WebhookSync).where(
            WebhookSync.order_id == order_id, WebhookSync.version <= confirmed
        )
    )
    db.session.commit()
    return True


def publish_now(order_id: int) -> None:
    """Tentativa imediata após o commit. Se falhar, o job resolve depois."""
    try:
        publish(order_id)
    except Exception:  # nunca quebre a requisição do usuário por causa disso
        db.session.rollback()
        log.exception("publicação imediata falhou; ficará para o job")


def _record_failure(order_id: int, error: str) -> None:
    mark = db.session.get(WebhookSync, order_id)
    if mark is not None:
        mark.attempts += 1
        mark.last_error = error[:1000]
        mark.updated_at = datetime.now(UTC)
        db.session.commit()
    log.warning("mensageiro indisponível para order %s: %s", order_id, error)


def sync_pending(min_age_seconds: int = 30, batch: int = 500) -> int:
    """Republica pedidos com marca pendente. Rode a cada minuto."""
    cutoff = datetime.now(UTC) - timedelta(seconds=min_age_seconds)
    ids = db.session.scalars(
        select(WebhookSync.order_id)
        .where(WebhookSync.updated_at <= cutoff)
        .order_by(WebhookSync.updated_at)
        .limit(batch)
    ).all()
    done = 0
    for order_id in ids:
        if publish(order_id):
            done += 1
    return done


def init_app(app: Flask) -> None:
    @app.cli.command("mensageiro-sync")
    def _sync() -> None:
        """Republica pedidos cuja última versão ainda não foi aceita pelo mensageiro."""
        print(f"{sync_pending()} pedidos sincronizados")
