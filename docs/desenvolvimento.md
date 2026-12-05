# Desenvolvimento, CI e release

## Ambiente local

```bash
uv sync                                   # dependências (inclui dev)
uv run pytest                             # testes em SQLite
MENSAGEIRO_TEST_DATABASES=sqlite,postgres \
MENSAGEIRO_TEST_PG_URL=postgresql+psycopg://mensageiro:mensageiro@localhost/mensageiro_test \
uv run pytest                             # mesmos testes nos dois bancos
uv run ruff format . && uv run ruff check . && uv run mypy
```

Servidor local:

```bash
MENSAGEIRO_API_TOKENS=dev uv run mensageiro serve
```

## O que os testes cobrem

| Arquivo | Comportamento |
|---|---|
| `test_overwrite.py` | Sobrescrita, hash canônico, regras de `source_version`, PUT após cancelamento, labels e secret preservados, PUTs concorrentes na mesma chave e em chave nova |
| `test_race_and_recovery.py` | A corrida central (confirmação da revisão 4 com a 5 pendente), cancelamento durante envio, expiração de reserva, reservas concorrentes sem duplicidade, invariante sob escrita e entrega concorrentes |
| `test_delivery.py` | Worker real com transporte simulado: assinatura verificada com a biblioteca oficial Standard Webhooks, `webhook-id` estável nas tentativas e novo por revisão, só 200 confirma, códigos por chave, erros de rede, timeout total, TTL, `max_attempts`, retry, replay, rotação com dupla assinatura, limite por destino, backoff com jitter |
| `test_maintenance.py` | Pendente nunca podada por idade, expiração (inclusive pulando quem está em trânsito), limites por chave, compactação, janela de deduplicação, prune incremental, checkpoint SQLite |
| `test_api.py` | Contrato HTTP, validação, limites de tamanho, autenticação, filtros, paginação, agrupamentos, resumo, alertas e notificações, métricas, `bulk/retry`, hosts permitidos |
| `test_migrations.py` | Migrations correspondem ao esquema declarado e são idempotentes |

## CI em cada PR (`.github/workflows/ci.yml`)

- Formatação (`ruff format --check`), lint (`ruff check`) e tipos (`mypy --strict`).
- Testes completos em SQLite e em PostgreSQL 16 (matriz).
- `pip-audit` nas dependências de produção e `gitleaks` no histórico.
- Build da imagem, smoke test (sobe o container, entrega um webhook e confere a assinatura) e
  varredura Trivy (CRITICAL/HIGH com correção disponível).
- Benchmark rápido com tolerância alta, só para pegar regressões grosseiras.

Para tornar os checks obrigatórios: Settings › Branches › regra para `main` › "Require status
checks to pass", marcando os jobs do `ci`.

## Release (`.github/workflows/release.yml`)

Disparado por uma tag `vX.Y.Z` (ou `vX.Y.Z-rc.N` para pré-release):

1. Roda o CI completo.
2. **Teste de atualização:** a versão anterior (tag anterior) cria e popula o banco pela API; a
   versão nova migra e verifica dados, secrets e novas revisões, em SQLite e PostgreSQL.
3. **Benchmark contra baseline** (`bench/baseline-ci.json`), com tolerância de 50% no runner
   compartilhado.
4. Publica `ghcr.io/nailtongomes/mensageiro` para amd64 e arm64, com SBOM, provenance
   (`mode=max`) e atestado de build. Tags: `X.Y.Z`, `X.Y`, `X` (a partir de 1.0) e `sha-<commit>`.
   `latest` só para versões estáveis.
5. Cria o GitHub Release com o digest imutável.

```bash
git tag v0.1.0 && git push origin v0.1.0
```

Fixe a imagem por digest em produção (`ghcr.io/...@sha256:...`) e atualize de propósito.

### Benchmarks como bloqueio

Runner compartilhado tem ruído alto: serve para detectar falhas grosseiras (quedas de 50% ou
mais), não para comparar diferenças pequenas. Para uma comparação fina, rode
`bench.run --profile full` na mesma máquina dedicada, antes e depois, e compare com
`bench.compare --tolerance 0.1`. Atualize `bench/baseline-ci.json` só a partir de uma execução
no próprio runner do CI (artefato `bench-smoke`).
