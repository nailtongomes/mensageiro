"""Mensagens de erro da API em português (D-75).

O FastAPI e o Starlette geram textos em inglês em dois lugares: o ``422`` de validação (pydantic)
e os erros de rota (``404``/``405`` sem texto próprio). Aqui eles viram português, sem mudar o
formato: o ``422`` ganha ``error`` e ``message`` e mantém ``detail`` com a lista do FastAPI (só o
``msg`` de cada item é traduzido; D-53: ``/v1`` só ganha campos).
"""

from __future__ import annotations

import difflib
import unicodedata
from collections.abc import Iterable, Mapping
from http import HTTPStatus
from typing import Any

# Texto padrão do Starlette quando a exceção não tem mensagem própria (rota inexistente,
# método errado...). As exceções do próprio mensageiro já vêm em português.
HTTP_MESSAGES = {
    400: "requisição inválida",
    401: "não autenticado",
    403: "sem permissão",
    404: "não encontrado",
    405: "método não permitido nesta rota",
    406: "formato de resposta não aceito",
    408: "tempo esgotado para receber a requisição",
    409: "conflito",
    413: "corpo grande demais",
    415: "tipo de conteúdo não aceito",
    422: "dados inválidos",
    429: "requisições demais; tente mais tarde",
    500: "erro interno",
    503: "serviço indisponível",
}

# Tipo do erro do pydantic -> texto. ``{nome}`` vem do ``ctx`` do erro.
_MESSAGES = {
    "missing": "campo obrigatório",
    "extra_forbidden": "campo não aceito",
    "string_type": "deve ser texto",
    "string_too_short": "texto curto demais (mínimo {min_length})",
    "string_too_long": "texto longo demais (máximo {max_length})",
    "string_pattern_mismatch": "formato inválido",
    "int_type": "deve ser um número inteiro",
    "int_parsing": "deve ser um número inteiro",
    "int_from_float": "deve ser um número inteiro",
    "float_type": "deve ser um número",
    "float_parsing": "deve ser um número",
    "bool_type": "deve ser verdadeiro ou falso",
    "bool_parsing": "deve ser verdadeiro ou falso",
    "dict_type": "deve ser um objeto JSON",
    "model_type": "deve ser um objeto JSON",
    "model_attributes_type": "deve ser um objeto JSON",
    "list_type": "deve ser uma lista",
    "too_short": "itens de menos (mínimo {min_length})",
    "too_long": "itens demais (máximo {max_length})",
    "greater_than": "deve ser maior que {gt}",
    "greater_than_equal": "deve ser maior ou igual a {ge}",
    "less_than": "deve ser menor que {lt}",
    "less_than_equal": "deve ser menor ou igual a {le}",
    "literal_error": "valor não aceito; use {expected}",
    "enum": "valor não aceito; use {expected}",
    "json_invalid": "JSON inválido",
    "json_type": "deve ser JSON",
    "url_parsing": "URL inválida",
    "url_type": "deve ser uma URL",
    "url_scheme": "esquema de URL não aceito",
    "datetime_parsing": "data e hora inválidas",
    "datetime_type": "deve ser data e hora",
    "uuid_parsing": "UUID inválido",
    "none_required": "deve ser nulo",
    "string_unicode": "texto com UTF-8 inválido",
    "dict_attributes_type": "deve ser um objeto JSON",
    "multiple_of": "deve ser múltiplo de {multiple_of}",
}

# Erros do ``json`` do Python que o FastAPI repassa no ``ctx`` do ``json_invalid``.
_JSON_ERRORS = {
    "Expecting value": "valor esperado",
    "Expecting property name enclosed in double quotes": (
        "nome de campo entre aspas duplas esperado"
    ),
    "Expecting ',' delimiter": "vírgula esperada",
    "Expecting ':' delimiter": "dois-pontos esperados",
    "Extra data": "conteúdo depois do fim do JSON",
    "Unterminated string starting at": "texto sem aspas de fechamento",
    "Invalid control character at": "caractere de controle dentro de texto",
    "Invalid \\escape": "escape inválido",
}

KEY_FORMAT = "formato inválido; use letras, números, ponto, hífen, _ e : (sem barra nem espaço)"

_PLACES = {"query": "parâmetro", "path": "caminho", "header": "cabeçalho", "cookie": "cookie"}


def http_message(status_code: int, detail: Any) -> str:
    """Texto do erro HTTP: o do mensageiro, ou o padrão do Starlette em português."""
    if isinstance(detail, str):
        try:
            default = HTTPStatus(status_code).phrase
        except ValueError:
            default = None
        if detail and detail != default:
            return detail
    elif detail is not None:
        return str(detail)
    return HTTP_MESSAGES.get(status_code, f"erro HTTP {status_code}")


def _ctx(error: Mapping[str, Any]) -> dict[str, Any]:
    ctx = dict(error.get("ctx") or {})
    for name in ("expected",):
        if isinstance(ctx.get(name), str):
            # "'a', 'b' or 'c'" (pydantic) -> "'a', 'b' ou 'c'"
            ctx[name] = ctx[name].replace(" or ", " ou ")
    return ctx


def error_text(error: Mapping[str, Any]) -> str:
    """Texto em português de um erro do pydantic."""
    kind = str(error.get("type") or "")
    if kind == "string_pattern_mismatch" and tuple(error.get("loc") or ())[-1:] == ("key",):
        return KEY_FORMAT
    if kind in ("value_error", "assertion_error"):
        # Validação do próprio mensageiro: o texto já é nosso, sem o prefixo do pydantic.
        msg = str(error.get("msg") or "")
        for prefix in ("Value error, ", "Assertion failed, "):
            if msg.startswith(prefix):
                return msg[len(prefix) :]
        return msg or "valor inválido"
    template = _MESSAGES.get(kind)
    if template is None:
        return f"valor inválido ({kind})" if kind else "valor inválido"
    try:
        return template.format(**_ctx(error))
    except (KeyError, IndexError, ValueError):
        # Sem o ctx (o lote omite): o texto sem o número, ou um genérico.
        base = template.split(" (")[0].split(";")[0]
        return "valor fora da faixa" if "{" in base else base


def _where(loc: Iterable[Any]) -> str:
    parts = list(loc)
    place = ""
    if parts and parts[0] in ("body", "query", "path", "header", "cookie"):
        place = str(parts.pop(0))
    field = ".".join(str(p) for p in parts if not isinstance(p, int) or place != "body")
    if place == "body":
        return field or "corpo"
    label = _PLACES.get(place, "")
    return f"{label} {field}".strip() if field else label


def _translated(error: Mapping[str, Any]) -> dict[str, Any]:
    out = {**error, "msg": error_text(error)}
    ctx = error.get("ctx")
    if error.get("type") == "json_invalid" and isinstance(ctx, Mapping):
        raw = str(ctx.get("error") or "")
        out["ctx"] = {**ctx, "error": _JSON_ERRORS.get(raw, "erro de sintaxe")}
    return out


def translate(errors: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Os itens do ``detail`` com ``msg`` em português; o resto como veio."""
    return [_translated(e) for e in errors]


def validation_message(errors: Iterable[Mapping[str, Any]], limit: int = 5) -> str:
    """Resumo de uma linha: ``"parâmetro since: campo obrigatório; url: deve ser texto"``."""
    items = list(errors)
    parts = []
    for e in items[:limit]:
        where = _where(e.get("loc") or ())
        text = error_text(e)
        # Validação própria já cita o campo ("source_version: use um inteiro..."): sem repetir.
        parts.append(f"{where}: {text}" if where and not text.startswith(where) else text)
    if len(items) > limit:
        parts.append(f"e mais {len(items) - limit}")
    return "; ".join(parts) or HTTP_MESSAGES[422]


LINK_PATHS = ("/share/", "/analysis/", "/assinatura")


def not_found_action(path: str, matched: bool) -> str:
    """O que conferir num 404, conforme o que foi pedido (D-86)."""
    if path.startswith(LINK_PATHS):
        return "Confira a validade do link: ele pode ter sido trocado ou revogado."
    if matched:
        return str(recovery(404)["next_action"])
    if path.startswith("/v1/webhooks/") and "/" in path.removeprefix("/v1/webhooks/").strip("/"):
        return "A chave não aceita barra (/), nem como %2F: troque por : ou hífen."
    return "Essa rota não existe. A lista completa está em /docs."


def not_allowed_action(method: str, path: str, allowed: list[str]) -> str:
    """O método que a rota aceita, num 405."""
    if method == "POST" and (path == "/v1/webhooks" or path.startswith("/v1/webhooks/")):
        return "Para criar ou substituir um webhook, use PUT /v1/webhooks/{chave}."
    return f"Esta rota aceita {' ou '.join(allowed)}." if allowed else "Confira o método."


def wrong_content_type(errors: Iterable[Mapping[str, Any]], content_type: str) -> str | None:
    """O corpo é JSON, mas veio sem o cabeçalho que diz isso (``curl -d`` manda outro)."""
    if "json" in content_type.lower():
        return None
    if not any(tuple(e.get("loc") or ()) == ("body",) for e in errors):
        return None
    got = f"recebido: {content_type.split(';')[0][:60]}" if content_type else "não veio nenhum"
    return f"corpo: falta o cabeçalho Content-Type: application/json ({got})"


def unknown_parameters(given: Iterable[str], accepted: Iterable[str]) -> str | None:
    """``"parâmetro desconhecido: dryrun (quis dizer dry_run?)"``, ou ``None``."""
    names = sorted(accepted)
    plain = {n.replace("_", ""): n for n in names}
    parts = []
    for name in dict.fromkeys(given):
        if name in names:
            continue
        flat = name.lower().replace("_", "").replace("-", "")
        close = [plain[flat]] if flat in plain else difflib.get_close_matches(name, names, n=1)
        shown = name[:60]
        parts.append(f"{shown} (quis dizer {close[0]}?)" if close else shown)
    if not parts:
        return None
    label = "parâmetro desconhecido" if len(parts) == 1 else "parâmetros desconhecidos"
    return f"{label}: {', '.join(parts)}"


def header_text(text: str) -> str:
    """Texto para um cabeçalho: sem acentos e só ASCII imprimível. O nome do parâmetro vem de
    fora, e uma quebra de linha nele viraria outro cabeçalho."""
    plain = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode()
    return "".join(c for c in plain if c.isprintable())


def recovery(status: int) -> dict[str, object]:
    """Orientação aditiva; retryable refere-se a repetir a mesma requisição à API."""
    instructions = {
        401: "Confira o token e o cabeçalho Authorization antes de repetir.",
        403: "Use uma credencial com permissão para esta operação.",
        404: "Confira o identificador e a aplicação (X-Mensageiro-Source-Id).",
        409: "Leia a versão atual e reconcilie o estado antes de reenviar.",
        429: "Aguarde o Retry-After antes de repetir com recuo.",
        503: "Aguarde o Retry-After, quando presente, e repita com recuo.",
    }
    return {
        "retryable": status in (408, 429, 503),
        "next_action": instructions.get(status, "Confira os campos e a documentação da operação."),
    }
