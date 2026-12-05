# Instruções para agentes

- Antes de mudar qualquer comportamento, leia `docs/decisoes.md`. Se a mudança contraria uma
  decisão, proponha um item novo que a substitua; não altere o comportamento em silêncio.
- Documentação e mensagens em português.
- Mudança de esquema: só com migration Alembic nova em `src/mensageiro/migrations/versions/`
  (o teste `test_schema_matches_migrations` precisa passar).
- Antes de abrir PR: `uv run ruff format src tests bench scripts`, `uv run ruff check src tests
  bench scripts`, `uv run mypy` e `uv run pytest` (de preferência também com
  `MENSAGEIRO_TEST_DATABASES=sqlite,postgres`).
- Mudou o painel? Rode `uv run python scripts/screenshots.py /tmp/prints` e confira os prints.
- Não edite `docs/benchmarks.md` com números que não foram medidos.
