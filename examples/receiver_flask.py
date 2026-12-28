"""Exemplo de RECEPTOR (quem recebe os webhooks): verificar, deduplicar, não regredir.

pip install flask standardwebhooks
"""

from __future__ import annotations

import os

from flask import Flask, abort, request
from standardwebhooks.webhooks import Webhook, WebhookVerificationError

app = Flask(__name__)
# Secret do destino (painel, aba Destinos), o da chave (GET /v1/webhooks/{key}/secret) ou o seu,
# enviado no campo "secret" do PUT.
SECRET = os.environ["WEBHOOK_SECRET"]

seen_messages: set[str] = set()  # em produção: tabela com índice único / TTL
last_version: dict[str, int] = {}  # em produção: coluna no seu modelo


@app.post("/callback")
def callback() -> tuple[str, int]:
    try:
        payload = Webhook(SECRET).verify(request.get_data(), dict(request.headers))
    except WebhookVerificationError:
        abort(400)

    message_id = request.headers["webhook-id"]
    if message_id in seen_messages:
        return "", 200  # retentativa de algo já processado: confirme de novo

    order_id = payload["order_id"]
    version = int(request.headers.get("x-mensageiro-source-version", "0"))
    if version < last_version.get(order_id, -1):
        # Uma versão anterior que estava em trânsito chegou depois: ignore, mas confirme.
        return "", 200

    # ... gravar payload["task_status"] no banco ou na fila; o trabalho demorado (e-mail, PDF,
    # outra API) fica para depois da resposta, que tem 10 s de prazo ...
    last_version[order_id] = version
    seen_messages.add(message_id)
    return "", 200  # qualquer 2xx confirma, e o confirmado não é reenviado
