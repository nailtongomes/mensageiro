"""Política de entrega: padrões do servidor + sobrescritas por chave, dentro de limites."""

from __future__ import annotations

import json
import random
from dataclasses import asdict, dataclass

from pydantic import BaseModel, ConfigDict, Field, field_validator

from .config import Settings


class DeliveryOverrides(BaseModel):
    """Campo ``delivery`` do PUT. Tudo opcional; o que faltar vem da configuração do servidor."""

    model_config = ConfigDict(extra="forbid")

    success_status_codes: list[int] | None = Field(default=None, min_length=1, max_length=20)
    retry_schedule: list[int] | None = Field(default=None, min_length=1, max_length=50)
    max_interval: int | None = Field(default=None, ge=1)
    max_attempts: int | None = Field(default=None, ge=1, le=10_000)
    ttl_seconds: int | None = Field(default=None, ge=60)
    timeout_seconds: float | None = Field(default=None, gt=0)
    jitter: float | None = Field(default=None, ge=0, le=1)
    # Entrega ordenada por chave (D-47): nunca dois envios simultâneos da mesma chave. Padrão
    # ligado; ``false`` volta ao comportamento antigo (a revisão nova sai mesmo com a anterior
    # ainda em voo).
    ordered: bool | None = None

    @field_validator("success_status_codes")
    @classmethod
    def _codes(cls, value: list[int] | None) -> list[int] | None:
        if value is not None and any(c < 100 or c > 599 for c in value):
            raise ValueError("códigos de status devem estar entre 100 e 599")
        return value

    def to_json(self) -> str | None:
        data = self.model_dump(exclude_none=True)
        return json.dumps(data, separators=(",", ":"), sort_keys=True) if data else None


@dataclass(frozen=True)
class Policy:
    success_status_codes: tuple[int, ...]
    retry_schedule: tuple[int, ...]
    max_interval: int
    max_attempts: int | None
    ttl_seconds: int
    timeout_seconds: float
    jitter: float
    ordered: bool = True

    def as_dict(self) -> dict[str, object]:
        data = asdict(self)
        data["success_status_codes"] = list(self.success_status_codes)
        data["retry_schedule"] = list(self.retry_schedule)
        return data


def validate_overrides(overrides: DeliveryOverrides, settings: Settings) -> list[str]:
    """Retorna erros quando a sobrescrita ultrapassa os limites do servidor."""
    errors: list[str] = []
    if overrides.ttl_seconds is not None and overrides.ttl_seconds > settings.max_ttl_seconds:
        errors.append(f"ttl_seconds máximo é {settings.max_ttl_seconds}")
    if (
        overrides.timeout_seconds is not None
        and overrides.timeout_seconds > settings.max_timeout_seconds
    ):
        errors.append(f"timeout_seconds máximo é {settings.max_timeout_seconds}")
    if (
        overrides.retry_schedule is not None
        and min(overrides.retry_schedule) < settings.min_retry_interval
    ):
        errors.append(f"intervalos de retry devem ser >= {settings.min_retry_interval}s")
    if overrides.max_interval is not None and overrides.max_interval < settings.min_retry_interval:
        errors.append(f"max_interval deve ser >= {settings.min_retry_interval}s")
    return errors


def resolve(policy_json: str | None, settings: Settings) -> Policy:
    data: dict[str, object] = json.loads(policy_json) if policy_json else {}

    def pick(name: str, default: object) -> object:
        value = data.get(name)
        return default if value is None else value

    schedule = pick("retry_schedule", settings.retry_schedule)
    codes = pick("success_status_codes", settings.success_status_codes)
    assert isinstance(schedule, list) and isinstance(codes, list)
    max_attempts = pick("max_attempts", settings.max_attempts)
    return Policy(
        success_status_codes=tuple(int(c) for c in codes),
        retry_schedule=tuple(int(s) for s in schedule),
        max_interval=int(pick("max_interval", settings.retry_max_interval)),  # type: ignore[call-overload]
        max_attempts=None if max_attempts is None else int(max_attempts),  # type: ignore[call-overload]
        ttl_seconds=int(pick("ttl_seconds", settings.ttl_seconds)),  # type: ignore[call-overload]
        timeout_seconds=min(
            float(pick("timeout_seconds", settings.timeout_seconds)),  # type: ignore[arg-type]
            settings.max_timeout_seconds,
        ),
        jitter=float(pick("jitter", settings.retry_jitter)),  # type: ignore[arg-type]
        ordered=bool(pick("ordered", True)),
    )


def backoff_seconds(policy: Policy, failures: int, rng: random.Random | None = None) -> float:
    """Espera após a ``failures``-ésima falha consecutiva (1 = primeira falha).

    Usa o cronograma; depois do último item repete o último. Limita por ``max_interval``
    e aplica variação aleatória de ±jitter para distribuir as tentativas.
    """
    index = min(max(failures, 1), len(policy.retry_schedule)) - 1
    base = min(float(policy.retry_schedule[index]), float(policy.max_interval))
    if policy.jitter <= 0:
        return base
    r = rng or random
    factor = 1 + r.uniform(-policy.jitter, policy.jitter)
    return max(0.0, min(base * factor, float(policy.max_interval) * (1 + policy.jitter)))
