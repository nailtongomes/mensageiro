"""Rota do FlaskHub para o teste de ponta a ponta (FlaskHub → mensageiro → n8n).

Registre no app do FlaskHub:

    from .e2e_blueprint import bp as mensageiro_e2e  # ao lado de e2e.py e mensageiro_client.py
    app.register_blueprint(mensageiro_e2e)

e chame (só administrador):

    curl -X POST https://flaskhub.exemplo.com/admin/mensageiro/e2e \\
         -H "X-E2E-Token: $MENSAGEIRO_E2E_ADMIN_TOKEN" -H "content-type: application/json" \\
         -d '{"cenarios": ["simples", "sequencia"]}'

Variáveis (as mesmas do cliente, mais as do teste): ``MENSAGEIRO_URL``, ``MENSAGEIRO_TOKEN``,
``MENSAGEIRO_E2E_N8N_URL``, ``MENSAGEIRO_E2E_SECRET`` e ``MENSAGEIRO_E2E_ADMIN_TOKEN``.
Troque ``_admin_only`` pelo decorator de administrador do FlaskHub, se preferir.
"""

from __future__ import annotations

import hmac
import logging
import os
from functools import wraps
from typing import Any

from flask import Blueprint, jsonify, request

try:
    from .e2e import Config, handle_get, handle_post
except ImportError:
    from e2e import Config, handle_get, handle_post  # type: ignore[no-redef]

log = logging.getLogger(__name__)
bp = Blueprint("mensageiro_e2e", __name__, url_prefix="/admin/mensageiro/e2e")


def _admin_only(view: Any) -> Any:
    @wraps(view)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        expected = os.environ.get("MENSAGEIRO_E2E_ADMIN_TOKEN", "")
        given = request.headers.get("X-E2E-Token", "")
        if not expected or not hmac.compare_digest(given.encode(), expected.encode()):
            return jsonify({"erro": "não autorizado"}), 403
        return view(*args, **kwargs)

    return wrapper


def _config() -> Config | tuple[Any, int]:
    try:
        return Config.from_env()
    except ValueError as exc:
        return jsonify({"erro": str(exc)}), 500


@bp.post("")
@_admin_only
def run_e2e() -> Any:
    cfg = _config()
    if not isinstance(cfg, Config):
        return cfg
    report, status = handle_post(cfg, request.get_json(silent=True))
    if "run" in report:
        (log.info if status == 200 else log.error)("mensageiro e2e\n%s", report["texto"])
    return jsonify(report), status


@bp.get("/<run>")
@_admin_only
def check_e2e(run: str) -> Any:
    cfg = _config()
    if not isinstance(cfg, Config):
        return cfg
    names = [n for n in request.args.get("cenarios", "").split(",") if n] or None
    report, status = handle_get(cfg, run, names)
    return jsonify(report), status
