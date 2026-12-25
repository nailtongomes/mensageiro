"""1.16.0 (D-85): secret de assinatura por destino, link de uso único e conferência."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
import shutil
import subprocess
import sys
import threading
import time
from importlib import resources

import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient
from sqlalchemy import select, update
from standardwebhooks.webhooks import Webhook, WebhookVerificationError

from mensageiro import cli
from mensageiro.api.app import create_app
from mensageiro.crypto import SecretBox, generate_secret, is_valid_secret, sign, signature_header
from mensageiro.headers import delivery_headers
from mensageiro.repository import Filters
from mensageiro.schema import audit_log, destinations, secret_links
from mensageiro.signing import LinkGone, diagnose, read_headers

from .conftest import TOKEN, put
from .test_destinos_114 import HOST, URL, create, settings_overrides

__all__ = ["settings_overrides"]
OWN = "whsec_" + base64.b64encode(b"p" * 32).decode()


@pytest.fixture
def anon(services):
    with TestClient(create_app(services)) as c:
        yield c


def secret_path(ident, extra=""):
    return f"/v1/destinations/{ident}/secret{extra}"


def signed(client, pattern=HOST, headers=(), **body):
    """Cadastra o destino e gera o secret; devolve (id, resposta)."""
    out = create(client, pattern, headers=list(headers))
    r = client.post(secret_path(out["id"]), json=body)
    assert r.status_code == 200, r.text
    return out["id"], r.json()


def sent(claim):
    """Cabeçalhos do envio, com o relógio real (a biblioteca confere o horário)."""
    return delivery_headers(
        secrets=claim.secrets,
        message_id=claim.message_id,
        timestamp=int(time.time()),
        body=claim.body,
        key=claim.key,
        revision=claim.revision,
        attempt=1,
        source_version=None,
        replay_of_revision=None,
        event=None,
        extra=claim.extra_headers,
    )


def valid(secret, claim):
    try:
        Webhook(secret).verify(claim.body, sent(claim))
    except WebhookVerificationError:
        return False
    return True


def link(client, ident, **body):
    r = client.post(secret_path(ident, "/link"), json=body or None)
    assert r.status_code == 201, r.text
    return r.json()


# ------------------------------------------------------------------ envio


def test_one_secret_validates_every_order_and_the_old_one_still_works(client, services):
    put(services.repo, "antes", url=URL)  # já estava na fila
    ident, out = signed(client)
    assert is_valid_secret(out["secret"]) and out["previous"] is None and out["link"] is None
    put(services.repo, "a", url=URL)
    put(services.repo, "b", url=URL, secret=OWN)
    put(services.repo, "outro", url="https://outro.example/x")
    claims = {c.key: c for c in services.repo.claim(10)}
    for key in ("antes", "a", "b"):
        assert valid(out["secret"], claims[key])
        assert valid(services.repo.get_secret(key)["secret"], claims[key])
    assert valid(OWN, claims["b"])
    assert not valid(out["secret"], claims["outro"]) and len(claims["outro"].secrets) == 1
    assert client.get("/v1/destinations").json()["items"][0]["signed"] is True
    assert client.get(secret_path(ident)).json()["secret"] == out["secret"]


def test_nothing_changes_without_a_destination_secret(client, services):
    create(client, HOST)
    put(services.repo, "a", url=URL)
    (claim,) = services.repo.claim(10)
    assert claim.secrets == [services.repo.get_secret("a")["secret"]]


def test_rotation_signs_with_both_until_the_grace_ends(client, services, clock):
    ident, first = signed(client)
    second = client.post(secret_path(ident), json={"grace_seconds": 3600}).json()
    assert second["secret"] != first["secret"]
    assert second["previous"]["secret"] == first["secret"]
    put(services.repo, "a", url=URL)
    (claim,) = services.repo.claim(10)
    assert valid(first["secret"], claim) and valid(second["secret"], claim)
    clock.advance(3601)
    assert client.get(secret_path(ident)).json()["previous"] is None
    put(services.repo, "b", url=URL)
    claim = next(c for c in services.repo.claim(10) if c.key == "b")
    assert not valid(first["secret"], claim) and valid(second["secret"], claim)


def test_same_secret_again_changes_nothing(client):
    ident, _ = signed(client, secret=OWN)
    link(client, ident)
    again = client.post(secret_path(ident), json={"secret": OWN}).json()
    assert again["secret"] == OWN and again["previous"] is None and again["link"]
    assert client.post(secret_path(ident), json={"secret": "abc"}).status_code == 422


def test_zero_grace_and_removal(client, services):
    ident, first = signed(client)
    assert client.post(secret_path(ident), json={"grace_seconds": 0}).json()["previous"] is None
    link(client, ident)
    assert client.delete(secret_path(ident)).status_code == 204
    assert client.delete(secret_path(ident)).status_code == 404
    now = client.get(secret_path(ident)).json()
    assert now["secret"] is None and now["link"] is None
    put(services.repo, "a", url=URL)
    (claim,) = services.repo.claim(10)
    assert len(claim.secrets) == 1 and not valid(first["secret"], claim)


def test_most_specific_secret_wins_and_headers_do_not_hide_it(client, services):
    _, host = signed(client)
    _, path = signed(client, f"{HOST}/cliente-a/*")
    create(client, f"{HOST}/cliente-b/*")  # só cabeçalhos: continua com o secret do host
    put(services.repo, "a", url=f"https://{HOST}/cliente-a/1")
    put(services.repo, "b", url=f"https://{HOST}/cliente-b/1")
    claims = {c.key: c for c in services.repo.claim(10)}
    assert valid(path["secret"], claims["a"]) and not valid(host["secret"], claims["a"])
    assert valid(host["secret"], claims["b"]) and claims["b"].extra_headers


def test_export_and_probe_use_it(client, services):
    ident, out = signed(client)
    put(services.repo, "a", url=URL)
    (item,) = services.repo.export(Filters(), 10, include_secret=True)["items"]
    assert item["secret"] == out["secret"]
    Webhook(out["secret"]).verify(item["body"], item["headers"])
    claim = services.maintenance.destinations.probe(ident, None)
    assert valid(out["secret"], claim)


def test_registered_header_cannot_replace_the_signature(client):
    clash = [{"name": "Webhook-Signature", "value": "x"}]
    out = create(client, HOST, headers=clash)
    r = client.post(secret_path(out["id"]))
    assert r.status_code == 400 and "Webhook-Signature" in r.json()["message"]
    ident, _ = signed(client, f"{HOST}/a/*")
    r = client.put(f"/v1/destinations/{ident}", json={"pattern": f"{HOST}/a/*", "headers": clash})
    assert r.status_code == 400


def test_undecryptable_destination_secret_does_not_stop_the_queue(client, services):
    signed(client)
    put(services.repo, "a", url=URL)
    other = SecretBox(["A" * 43 + "="]).encrypt(OWN)
    with services.db.write() as conn:
        conn.execute(update(destinations).values(secret_enc=other))
    (claim,) = services.repo.claim(10)
    assert claim.secrets == [services.repo.get_secret("a")["secret"]]


def test_only_the_full_token_reads_it(client, anon, services):
    ident, _ = signed(client)
    for path in ("", "/link", "/check"):
        assert anon.post(secret_path(ident, path), json={}).status_code == 401
    assert anon.get(secret_path(ident)).status_code == 401
    r = client.post("/v1/sources", json={"slug": "dois", "name": "Dois"})
    scope = {"X-Mensageiro-Source-Id": str(r.json()["id"])}
    assert client.get(secret_path(ident), headers=scope).status_code == 404
    assert "whsec_" not in client.get("/v1/destinations").text
    assert "whsec_" not in client.get("/v1/audit").text


def test_stored_encrypted(client, services):
    ident, out = signed(client)
    client.post(secret_path(ident))
    with services.db.read() as conn:
        row = conn.execute(select(destinations)).mappings().one()
    assert out["secret"] not in str(dict(row))
    assert services.repo.box.decrypt(row["secret_prev_enc"]) == out["secret"]


# ------------------------------------------------------------------ link de uso único


def test_link_shows_the_secret_once(client, anon, services, clock):
    ident, out = signed(client, f"{HOST}/hook?token=abc*")
    data = link(client, ident)
    path, token = data["url"].split("#")
    assert path.endswith("/assinatura") and token == data["token"]
    page = anon.get("/assinatura")  # abrir a página (ou uma prévia dela) não gasta o link
    assert page.status_code == 200 and "whsec_9" not in page.text
    assert page.headers["cache-control"] == "no-store"
    assert "frame-ancestors 'none'" in page.headers["content-security-policy"]
    assert client.get(secret_path(ident)).json()["link"]["used_at"] is None
    r = anon.post("/assinatura/abrir", json={"token": token})
    assert r.status_code == 200 and r.headers["cache-control"] == "no-store"
    assert r.json()["secret"] == out["secret"]
    assert r.json()["destination"] == f"{HOST}/hook"  # sem a query, que pode ter um token
    again = anon.post("/assinatura/abrir", json={"token": token})
    assert again.status_code == 410 and "secret" not in again.json()
    assert again.json()["used_at"] and "avise quem enviou" in again.json()["message"]
    assert client.get(secret_path(ident)).json()["link"]["used_at"]
    with services.db.read() as conn:
        assert token not in str(conn.execute(select(secret_links)).all())
        actions = set(conn.execute(select(audit_log.c.action)).scalars())
    assert {"destination_secret_create", "secret_link_create", "secret_link_open"} <= actions


def test_link_expires_is_replaced_and_revoked(client, anon, clock):
    ident, _ = signed(client)

    def status(token):
        return anon.post("/assinatura/abrir", json={"token": token}).status_code

    old = link(client, ident)["token"]
    new = link(client, ident, hours=1)
    assert new["replaced"] is True and status(old) == 404
    clock.advance(3601)
    assert status(new["token"]) == 410
    rotated = link(client, ident)["token"]
    client.post(secret_path(ident))  # trocar o secret derruba o link que ainda não foi aberto
    assert status(rotated) == 404
    revoked = link(client, ident)["token"]
    assert client.delete(secret_path(ident, "/link")).status_code == 204
    assert client.delete(secret_path(ident, "/link")).status_code == 404
    assert status(revoked) == 404 and status("sec_nada") == 404
    assert client.post(secret_path(ident, "/link"), json={"hours": 169}).status_code == 422
    link(client, ident)
    assert client.delete(f"/v1/destinations/{ident}").status_code == 204


def test_link_needs_a_secret(client):
    out = create(client, HOST)
    assert client.post(secret_path(out["id"], "/link")).status_code == 400


def test_two_people_opening_at_once_only_one_gets_it(client, services):
    ident, _ = signed(client)
    token = link(client, ident)["token"]
    signing = services.maintenance.destinations.signing
    got, gone = [], []
    gate = threading.Barrier(6)

    def go():
        gate.wait()
        try:
            got.append(signing.open_link(token, None))
        except LinkGone:
            gone.append(1)

    threads = [threading.Thread(target=go) for _ in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(got) == 1 and len(gone) == 5


# ------------------------------------------------------------------ conferência


def lines(headers):
    return "\n".join(f"{k}: {v}" for k, v in headers.items())


def test_check_by_the_panel_and_by_the_link(client, anon, services, clock):
    put(services.repo, "antes", url=URL)
    (before,) = services.repo.claim(1)
    ident, _ = signed(client)
    token = link(client, ident)["token"]
    put(services.repo, "a", url=URL)
    (claim,) = services.repo.claim(10)
    body = {"headers": lines(sent(claim)), "body": claim.body.decode()}
    ours = client.post(secret_path(ident, "/check"), json=body)
    assert ours.status_code == 200 and ours.json()["ok"] is True
    by_link = {"token": token, **body}
    assert anon.post("/assinatura/conferir", json=by_link).status_code == 400  # ainda não aberto
    anon.post("/assinatura/abrir", json={"token": token})
    assert anon.post("/assinatura/conferir", json=by_link).json()["ok"] is True
    # Envio anterior ao secret: assinado só com o da chave.
    r = client.post(
        secret_path(ident, "/check"),
        json={"headers": lines(sent(before)), "body": before.body.decode()},
    ).json()
    assert r["ok"] is False and r["notes"][0]["code"] == "before_secret"
    clock.advance(73 * 3600)
    assert anon.post("/assinatura/conferir", json=by_link).status_code == 410


BODY = '{"pedido":1,"nome":"João","url":"https://x.com/a"}'
NOW = 1_800_000_000


def check(body=BODY, *, secrets=(OWN,), now=NOW, computed=None, drop=None, own=None, **changes):
    headers = {
        "webhook-id": "msg_1",
        "webhook-timestamp": str(NOW),
        "webhook-signature": signature_header(list(secrets), "msg_1", NOW, BODY.encode()),
        **changes,
    }
    headers.pop(drop, None)
    return diagnose(headers, body, current=OWN, previous=OLD, own=own, now=now, computed=computed)


OLD = "whsec_" + base64.b64encode(b"v" * 32).decode()


def codes(result):
    return [n["code"] for n in result["notes"]]


def test_diagnosis_of_what_arrived():
    assert check() == {"ok": True, "notes": []}
    r = check(secrets=(OLD,))
    assert r["ok"] is True and codes(r) == ["previous_secret"]
    r = check(secrets=(generate_secret(),))
    assert r["ok"] is False and codes(r) == ["mismatch"]
    assert codes(check(drop="webhook-timestamp")) == ["missing_header"]
    assert codes(check(**{"webhook-signature": "abc"})) == ["bad_signature_header"]
    r = check(now=NOW + 7200)
    assert r["ok"] is True and codes(r) == ["timestamp_gap"] and "2 hora(s)" in str(r)
    assert codes(check(**{"webhook-timestamp": "ontem"})) == ["mismatch", "bad_timestamp"]


@pytest.mark.parametrize(
    "changed",
    [
        BODY + "\n",
        json.dumps(json.loads(BODY)),
        json.dumps(json.loads(BODY), indent=2, ensure_ascii=False),
        BODY.replace("/", "\\/"),
        json.dumps(BODY),
    ],
)
def test_diagnosis_recognizes_a_changed_body(changed):
    r = check(changed)
    assert r["ok"] is False and codes(r) == ["body_changed"]


def test_diagnosis_of_the_client_code():
    key, message = base64.b64decode(OWN[6:]), f"msg_1.{NOW}.{BODY}".encode()

    def mac(k, m):
        return hmac.new(k, m, hashlib.sha256)

    def b64(k, m):
        return base64.b64encode(mac(k, m).digest()).decode()

    def says(computed, body=BODY):
        note = check(body, computed=computed)["notes"][-1]
        return note["code"], note["message"]

    assert says(sign(OWN, "msg_1", NOW, BODY.encode()))[0] == "computed_ok"
    assert says(f" '{b64(key, message)}' ")[0] == "computed_ok"
    for computed, text in (
        (b64(OWN.encode(), message), "com whsec_"),
        (b64(OWN[6:].encode(), message), "não decodificou"),
        (b64(key, BODY.encode()), "só o corpo"),
        (b64(key, f"{NOW}.{BODY}".encode()), "sem o id"),
        (mac(key, message).hexdigest().upper(), "hexadecimal"),
        (b64(key, message).rstrip("="), "perdeu o ="),
    ):
        code, message_ = says(computed)
        assert code == "computed_wrong" and text in message_, (text, message_)
    both = says(mac(OWN.encode(), BODY.encode()).hexdigest())[1]
    assert "whsec_" in both and "só o corpo" in both and "hexadecimal" in both
    pretty = json.dumps(json.loads(BODY), indent=2)
    code, message_ = says(b64(key, f"msg_1.{NOW}.{pretty}".encode()), pretty)
    assert code == "computed_wrong" and "corpo diferente" in message_
    assert says("nada")[0] == "computed_unknown" and says("ação")[0] == "computed_unknown"


@pytest.mark.parametrize(
    "text",
    [
        "Webhook-Id: msg_1\r\nWebhook-Timestamp: 17\r\nWebhook-Signature: v1,a= v1,b/+=\r\n",
        '{"webhook-id":"msg_1","webhook-timestamp":"17","webhook-signature":"v1,a= v1,b/+="}',
        "{'webhook-id': ['msg_1'], 'webhook-timestamp': 17, 'webhook-signature': 'v1,a= v1,b/+='}",
        "[HTTP_WEBHOOK_ID] => msg_1\n[HTTP_WEBHOOK_TIMESTAMP] => 17\n"
        "[HTTP_WEBHOOK_SIGNATURE] => v1,a= v1,b/+=",
        "curl -H 'webhook-id: msg_1' -H 'webhook-timestamp: 17' "
        '-H "webhook-signature: v1,a= v1,b/+="',
    ],
)
def test_reads_headers_in_the_usual_formats(text):
    assert read_headers(text) == {
        "webhook-id": "msg_1",
        "webhook-timestamp": "17",
        "webhook-signature": "v1,a= v1,b/+=",
    }


def test_empty_header_does_not_take_the_next_line():
    assert read_headers("webhook-id:\nwebhook-timestamp: 17") == {"webhook-timestamp": "17"}


# ------------------------------------------------------------------ instruções


def example(language):
    guide = resources.files("mensageiro").joinpath("assinatura.md").read_text("utf-8")
    return re.search(rf"```{language}\n(.*?)```", guide, re.S)[1]


RUNNERS = {
    "python": (
        sys.executable,
        "import json, sys\nd = json.load(sys.stdin)\n"
        "print(json.dumps([assinatura_valida(s, h, b.encode()) for s, h, b in d]))",
    ),
    "javascript": (
        "node",
        'const d = JSON.parse(require("fs").readFileSync(0));\n'
        "const r = d.map(([s, h, b]) => assinaturaValida(s, h, Buffer.from(b)));\n"
        "console.log(JSON.stringify(r));",
    ),
    "php": (
        "php",
        "$d = json_decode(file_get_contents('php://stdin'), true);\n"
        "echo json_encode(array_map(function ($x) { $s = []; foreach ($x[1] as $k => $v) "
        "{ $s['HTTP_' . strtoupper(str_replace('-', '_', $k))] = $v; } "
        "return assinatura_valida($x[0], $s, $x[2]); }, $d));",
    ),
}


@pytest.mark.parametrize("language", list(RUNNERS))
def test_examples_in_the_guide_work(language, tmp_path):
    program, tail = RUNNERS[language]
    if shutil.which(program) is None:
        pytest.skip(f"sem {program}")
    now = int(time.time())

    def case(secret=OWN, body=BODY, at=now, signers=(OLD, OWN)):
        signature = signature_header(list(signers), "msg_1", at, BODY.encode())
        headers = {
            "webhook-id": "msg_1",
            "webhook-timestamp": str(at),
            "webhook-signature": signature,
        }
        return [secret, headers, body]

    cases = [
        case(),
        case(secret=OLD),
        case(secret=generate_secret()),
        case(body=BODY + " "),
        case(at=now - 900),
        [OWN, {"webhook-id": "msg_1"}, BODY],
        [OWN, {"webhook-id": "m", "webhook-timestamp": "²", "webhook-signature": "x"}, BODY],
        [OWN, {"webhook-id": "m", "webhook-timestamp": str(now), "webhook-signature": "x"}, BODY],
    ]
    source = tmp_path / "exemplo"
    start = "<?php\n" if language == "php" else ""
    source.write_text(start + example(language) + "\n" + tail, encoding="utf-8")
    run = subprocess.run(
        [program, str(source)], input=json.dumps(cases), capture_output=True, text=True, timeout=30
    )
    assert run.returncode == 0, run.stderr
    assert json.loads(run.stdout) == [True, True, False, False, False, False, False, False]


def test_guide_is_public_and_announced(client, anon):
    r = anon.get("/assinatura.md")
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/markdown")
    assert client.get("/v1/info").json()["signature_guide"] == "/assinatura.md"


# ------------------------------------------------------------------ secret ignorado no PUT


def test_put_says_when_the_secret_was_ignored(client, services):
    body = {"url": "https://a.example/x", "payload": {"n": 1}}

    def send(**extra):
        return client.put("/v1/webhooks/a", json={**body, **extra}).json()

    assert send()["warnings"] == []
    stored = services.repo.get_secret("a")["secret"]
    out = send(secret=OWN)
    assert out["changed"] is False and "secret ignorado" in out["warnings"][0]
    assert services.repo.get_secret("a")["secret"] == stored
    assert send(secret=stored)["warnings"] == [] and send()["warnings"] == []
    assert send(secret=OWN, payload={"n": 2})["warnings"] == []
    assert services.repo.get_secret("a")["secret"] == OWN
    items = {"items": [{"key": "a", **body, "payload": {"n": 2}, "secret": stored}]}
    (result,) = client.post("/v1/webhooks:batch", json=items).json()["results"]
    assert "secret ignorado" in result["warnings"][0]


def test_token_is_the_only_credential_in_the_page(anon):
    page = anon.get("/assinatura").text
    assert TOKEN not in page and "location.hash" in page


def test_reencrypt_covers_destination_secrets(client, services, monkeypatch, capsys):
    ident, out = signed(client)
    client.post(secret_path(ident))
    s = services.settings
    new_key = Fernet.generate_key().decode()
    monkeypatch.setenv("MENSAGEIRO_DATABASE_URL", s.database_url)
    monkeypatch.setenv("MENSAGEIRO_DATA_DIR", str(s.data_dir))
    monkeypatch.setenv("MENSAGEIRO_ENCRYPTION_KEYS", ",".join([new_key, *s.encryption_keys]))
    monkeypatch.setenv("MENSAGEIRO_API_TOKENS", TOKEN)
    cli.main(["reencrypt-secrets"])
    capsys.readouterr()
    only_new = SecretBox([new_key])
    with services.db.read() as conn:
        row = conn.execute(select(destinations)).mappings().one()
    assert is_valid_secret(only_new.decrypt(row["secret_enc"]))
    assert only_new.decrypt(row["secret_prev_enc"]) == out["secret"]
