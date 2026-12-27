"""Criptografia de secrets em repouso e assinatura Standard Webhooks."""

from __future__ import annotations

import base64
import hashlib
import hmac
import logging
import os
import secrets
from pathlib import Path

from cryptography.fernet import Fernet, InvalidToken, MultiFernet

from .config import ConfigError, Settings

log = logging.getLogger(__name__)

SECRET_PREFIX = "whsec_"  # noqa: S105 - prefixo do formato, não um segredo


class SecretBox:
    """Criptografa secrets com Fernet. A primeira chave cifra; todas decifram (rotação)."""

    def __init__(self, keys: list[str]) -> None:
        if not keys:
            raise ValueError("nenhuma chave de criptografia configurada")
        fernets = []
        for i, key in enumerate(keys, 1):
            try:
                fernets.append(Fernet(key.encode()))
            except ValueError:  # nunca mostra a chave
                raise ConfigError(
                    f"MENSAGEIRO_ENCRYPTION_KEYS (ou o arquivo encryption.key): a {i}ª chave "
                    "é inválida. Gere uma com `mensageiro gen-key`; se o banco já tem dados, use a "
                    "chave de antes, senão os secrets gravados não abrem."
                ) from None
        self._fernet = MultiFernet(fernets)

    def encrypt(self, plaintext: str) -> str:
        return self._fernet.encrypt(plaintext.encode()).decode()

    def decrypt(self, token: str) -> str:
        try:
            return self._fernet.decrypt(token.encode()).decode()
        except InvalidToken as exc:  # pragma: no cover - configuração errada
            raise RuntimeError(
                "não foi possível decifrar secret: chave de criptografia errada?"
            ) from exc

    def reencrypt(self, token: str) -> str:
        """Recifra com a chave primária (usado após trocar a chave mestra)."""
        return self._fernet.rotate(token.encode()).decode()


def load_encryption_keys(settings: Settings) -> list[str]:
    if settings.encryption_keys:
        return settings.encryption_keys
    path = Path(settings.data_dir) / "encryption.key"
    if path.exists():
        return [path.read_text().strip()]
    path.parent.mkdir(parents=True, exist_ok=True)
    key = Fernet.generate_key().decode()
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as fh:
        fh.write(key + "\n")
    log.warning(
        "MENSAGEIRO_ENCRYPTION_KEYS não definido: chave gerada em %s. "
        "Faça backup dela junto com o banco; sem ela os secrets não podem ser lidos.",
        path,
    )
    return [key]


def generate_secret() -> str:
    return SECRET_PREFIX + base64.b64encode(secrets.token_bytes(32)).decode()


def is_valid_secret(value: str) -> bool:
    if not value.startswith(SECRET_PREFIX):
        return False
    try:
        raw = base64.b64decode(value[len(SECRET_PREFIX) :], validate=True)
    except ValueError:
        return False
    return 24 <= len(raw) <= 64


def _secret_bytes(secret: str) -> bytes:
    return base64.b64decode(secret.removeprefix(SECRET_PREFIX))


def sign(secret: str, message_id: str, timestamp: int, body: bytes) -> str:
    to_sign = f"{message_id}.{timestamp}.".encode() + body
    digest = hmac.new(_secret_bytes(secret), to_sign, hashlib.sha256).digest()
    return "v1," + base64.b64encode(digest).decode()


def signature_header(secrets_: list[str], message_id: str, timestamp: int, body: bytes) -> str:
    """Várias assinaturas separadas por espaço (permitido pela especificação)."""
    return " ".join(sign(s, message_id, timestamp, body) for s in secrets_)


def new_message_id() -> str:
    return "msg_" + secrets.token_hex(12)


def new_token() -> str:
    return secrets.token_hex(16)
