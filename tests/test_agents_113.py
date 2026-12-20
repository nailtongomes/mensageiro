from .test_supervision import PATH, SUMMARY, auth, supervisor


def test_swagger_bearer(client):
    schema = client.get("/openapi.json").json()
    scheme = schema["components"]["securitySchemes"]["Bearer"]
    assert scheme["type"] == "http" and scheme["scheme"] == "bearer"
    for path, methods in schema["paths"].items():
        for operation in methods.values():
            assert not any(
                p["in"] == "header" and p["name"].lower() == "authorization"
                for p in operation.get("parameters", [])
            )
            if path == "/v1/ingest/{token}":
                assert not operation.get("security")
            elif path.startswith("/v1/") or path == "/metrics":
                assert operation.get("security") == [{"Bearer": []}], path
    for path in ("/ready", "/health"):
        assert not schema["paths"][path]["get"].get("security")
    assert client.get(SUMMARY, headers=auth(supervisor(client, 1))).status_code == 200
    assert client.get(PATH, headers={"authorization": "Basic bad"}).status_code == 401


def test_supervisor_source_recovery(client):
    response = client.post(PATH, json={"name": "teste", "source_id": 999})
    assert response.status_code == 404
    assert "/v1/sources" in response.json()["next_action"]
    assert "link compartilhado" not in response.text
    assert "30 consultas por minuto" in client.get("/agents.md").text


def test_public_metrics_openapi(services):
    from fastapi.testclient import TestClient

    from mensageiro.api.app import create_app

    services.settings.metrics_public = True
    with TestClient(create_app(services)) as anon:
        schema = anon.get("/openapi.json").json()
        assert not schema["paths"]["/metrics"]["get"].get("security")
        assert anon.get("/metrics").status_code == 200
        assert anon.get(PATH).status_code == 401
