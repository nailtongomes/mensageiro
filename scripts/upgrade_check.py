"""Popula (versão anterior) ou verifica (versão atual) um banco pela API HTTP pública.

Usa só o contrato HTTP, que deve se manter estável entre versões.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request

PORT = 18090
TOKEN = "upgrade-token"
KEYS = [f"upgrade:{i}" for i in range(20)]


def call(method: str, path: str, body: dict | None = None, token: str = TOKEN) -> tuple[int, dict]:
    req = urllib.request.Request(
        f"http://127.0.0.1:{PORT}{path}",
        method=method,
        data=json.dumps(body).encode() if body is not None else None,
        headers={"authorization": f"Bearer {token}", "content-type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read() or b"{}")
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read() or b"{}")


def start(project: str) -> subprocess.Popen[bytes]:
    env = {
        **os.environ,
        "MENSAGEIRO_API_TOKENS": TOKEN,
        "MENSAGEIRO_INGEST_TOKENS": "upgrade-ingest-contract",
        "MENSAGEIRO_ANALYSIS_LINK": "true",
        "MENSAGEIRO_PORT": str(PORT),
        "MENSAGEIRO_HOST": "127.0.0.1",
    }
    proc = subprocess.Popen(
        ["uv", "run", "--project", project, "--no-dev", "mensageiro", "api"],
        env=env,
    )
    for _ in range(120):
        try:
            if call("GET", "/ready")[0] == 200:
                return proc
        except (urllib.error.URLError, ConnectionError):
            pass
        time.sleep(0.5)
    proc.terminate()
    raise SystemExit("API não ficou pronta")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--phase", choices=["seed", "verify"], required=True)
    parser.add_argument("--project", required=True)
    args = parser.parse_args()
    proc = start(args.project)
    try:
        batch = {
            "items": [
                {
                    "key": "upgrade:batch",
                    "url": "https://example.com/cb",
                    "payload": {"i": 1},
                    "source_version": 1,
                }
            ]
        }
        ingest = {"items": [dict(batch["items"][0], key="upgrade:ingest")]}
        if args.phase == "seed":
            assert call("POST", "/v1/webhooks:batch", batch)[1]["results"][0]["status_code"] == 201
            assert (
                call("POST", "/v1/ingest/upgrade-ingest-contract", ingest)[1]["results"][0][
                    "outcome"
                ]
                == "applied"
            )
            managed = None
            if call("GET", "/v1/sources")[0] == 200:
                managed = call("POST", "/v1/sources/1/tokens", {"name": "anterior"})[1]["token"]
            for i, key in enumerate(KEYS):
                status, _ = call(
                    "PUT",
                    f"/v1/webhooks/{key}",
                    {"url": "https://example.com/cb", "payload": {"i": i}, "source_version": 1},
                )
                assert status == 201, status
            call("DELETE", f"/v1/webhooks/{KEYS[0]}")
            share = call("POST", "/v1/shares/42")[1]["path"]
            message = call("GET", f"/v1/webhooks/{KEYS[3]}")[1]["message_id"]
            with open(os.path.join(os.environ["MENSAGEIRO_DATA_DIR"], "links.json"), "w") as f:
                json.dump([share, message, managed], f)
            secret = call("GET", f"/v1/webhooks/{KEYS[1]}/secret")[1]["secret"]
            with open(os.path.join(os.environ["MENSAGEIRO_DATA_DIR"], "secret.txt"), "w") as fh:
                fh.write(secret)
        else:
            for i, key in enumerate(KEYS):
                status, data = call("GET", f"/v1/webhooks/{key}")
                assert status == 200 and data["payload"] == {"i": i}, (status, data)
            assert call("GET", f"/v1/webhooks/{KEYS[0]}")[1]["status"] == "cancelled"
            with open(os.path.join(os.environ["MENSAGEIRO_DATA_DIR"], "secret.txt")) as fh:
                assert call("GET", f"/v1/webhooks/{KEYS[1]}/secret")[1]["secret"] == fh.read()
            status, data = call(
                "PUT",
                f"/v1/webhooks/{KEYS[2]}",
                {"url": "https://example.com/cb", "payload": {"i": "novo"}, "source_version": 2},
            )
            assert status == 200 and data["revision"] == 2, data
            status, _ = call(
                "PUT",
                f"/v1/webhooks/{KEYS[3]}",
                {"url": "https://example.com/cb", "payload": {"i": 3}, "source_version": 1},
            )
            assert status == 200
            assert call("GET", "/v1/stats/summary")[0] == 200
            with open(os.path.join(os.environ["MENSAGEIRO_DATA_DIR"], "links.json")) as f:
                share, message, managed = json.load(f)
            if managed:
                assert (
                    call("GET", f"/v1/webhooks/{KEYS[3]}", token=managed)[1]["message_id"]
                    == message
                )
            assert call("POST", "/v1/webhooks:batch", batch)[1]["results"][0]["status_code"] == 200
            assert (
                call("POST", "/v1/ingest/upgrade-ingest-contract", ingest)[1]["results"][0][
                    "outcome"
                ]
                == "unchanged"
            )
            assert call("GET", "/v1/sources")[1]["items"][0]["max_silence_minutes"] == 0
            assert call("GET", share + "/data")[0] == 200
            token = call("POST", "/v1/sources/1/tokens", {"name": "FlaskHub"})[1]["token"]
            status, data = call(
                "PUT",
                f"/v1/webhooks/{KEYS[3]}",
                {"url": "https://example.com/cb", "payload": {"i": 3}, "source_version": 1},
                token,
            )
            assert status == 200 and not data["changed"] and data["message_id"] == message
            assert len(call("GET", f"/v1/webhooks/{KEYS[2]}", token=token)[1]["revisions"]) == 2
        print(f"{args.phase}: OK")
    finally:
        proc.terminate()
        proc.wait(timeout=30)


if __name__ == "__main__":
    sys.exit(main())
