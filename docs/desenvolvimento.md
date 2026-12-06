# Desenvolvimento, CI e release

## Ambiente local

```bash
uv sync                                   # dependências (inclui dev)
uv run pytest                             # testes em SQLite
MENSAGEIRO_TEST_DATABASES=sqlite,postgres \
MENSAGEIRO_TEST_PG_URL=postgresql+psycopg://mensageiro:mensageiro@localhost/mensageiro_test \
uv run pytest                             # mesmos testes nos dois bancos
uv run ruff format src tests bench scripts && uv run ruff check src tests bench scripts && uv run mypy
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
| `test_terminal_and_admin.py` | Estado terminal e ignorados (resposta, repetições, precedência sobre `source_version`, liberar e descartar), filtros por `user_id`, prefixo de URL e situação, grupos novos, abort em lote com escopo obrigatório e `dry_run`, exportação assinada (verificada com a biblioteca oficial) e com transferência, retenção por desfecho, relatório de falhas, auditoria |
| `test_spool.py` | PUT aceito com o banco fora (falha injetada e lock real em SQLite e PostgreSQL), ordem preservada, entrada obsoleta descartada, conflito rejeitado e reportado, órfãos drenados, reaplicação idempotente, secret cifrado, spool cheio, `/ready` degradado, consolidador com backoff |

## CI em cada PR (`.github/workflows/ci.yml`)

- Formatação (`ruff format --check`), lint (`ruff check`) e tipos (`mypy --strict`).
- Testes completos em SQLite e em PostgreSQL 16 (matriz).
- `pip-audit` nas dependências de produção e `gitleaks` no histórico.
- Build da imagem, smoke test (sobe o container, entrega um webhook e confere a assinatura) e
  varredura Trivy (CRITICAL/HIGH com correção disponível).

## O que cada PR muda em desempenho e segurança (`.github/workflows/perf-security.yml`)

Em todo PR para a `main`, um job roda o benchmark `smoke` **da base e do PR, em sequência, no
mesmo runner** (comparação justa), coleta métricas de segurança das duas árvores e publica um
**comentário fixo no PR** (e o mesmo conteúdo no resumo do job):

- tabela base × PR de vazão, latências, isolamento de destino lento, recuperação, prune, banco
  travado, CPU e memória, com a variação marcada como melhor/pior acima de 20%;
- invariantes sem tolerância: nenhum pedido recusado e nenhuma duplicidade com o banco travado,
  nenhum cenário com erro;
- segurança: vulnerabilidades conhecidas nas dependências de produção (pip-audit), achados das
  regras de segurança do código (família `S` do ruff, equivalente ao bandit) e quantos estão
  suprimidos com `noqa`, dependências adicionadas/removidas/atualizadas, gitleaks só nos commits
  do PR;
- tendência das últimas execuções da `main`.

A comparação base × PR é **acompanhamento**, não bloqueio ([D-43](decisoes.md)). O job **falha**
só com vazão abaixo do piso (entregas/s ou PUT/s abaixo de 10/s, ou seja, 600 por minuto, em
SQLite no runner), invariante quebrada (pedido recusado, duplicidade, cenário com erro),
vulnerabilidade nova ou achado de segurança novo no código. Abaixo da meta de 90/s, aviso.

A cada merge na `main`, o mesmo job grava uma linha em `history.jsonl` e atualiza `HISTORY.md`
no branch **`metrics`** (os JSON completos ficam em `runs/`). Para ver a tendência:

```bash
git fetch origin metrics && git show origin/metrics:HISTORY.md
```

Localmente, as mesmas ferramentas:

```bash
uv run python -m bench.run --backend sqlite --profile smoke --out head.json
uv run python -m bench.pr_report security --root . --out sec.json
uv run python -m bench.pr_report render --head-bench head.json --head-sec sec.json \
    [--base-bench base.json --base-sec sec-base.json]
```

Para tornar os checks obrigatórios: Settings › Branches › regra para `main` › "Require status
checks to pass", marcando os jobs do `ci`.

## Prints do painel e GitHub Pages (`.github/workflows/pages.yml`)

`scripts/screenshots.py` sobe o receptor de demonstração e um `mensageiro serve` temporário,
popula com `scripts/demo_seed.py` e tira os prints com Playwright (`scripts/screenshots.mjs`).
Falha se o navegador registrar qualquer erro de JavaScript.

- Em PR que mexe no painel, na API, nos scripts ou na documentação: os prints ficam como
  artefato `prints-do-painel` na execução do workflow.
- Na `main`: o site (`site/` + `docs/`) é montado com Jekyll e publicado no GitHub Pages.
  Requer Settings › Pages › Source: **GitHub Actions** (uma vez).

Localmente (com Node e Playwright instalados):

```bash
uv run python scripts/screenshots.py /tmp/prints
```

## Release (`.github/workflows/release.yml`)

Disparado pela aba **Actions** (`gh workflow run release.yml --ref main`, [D-56](decisoes.md)),
que lança a versão do `pyproject.toml`, ou por uma tag `vX.Y.Z` (`vX.Y.Z-rc.N` para
pré-release). O passo a passo está em [release](release.md#como-lançar):

1. Roda o CI completo.
2. **Teste de atualização:** a versão anterior (tag anterior) cria e popula o banco pela API; a
   versão nova migra e verifica dados, secrets e novas revisões, em SQLite e PostgreSQL.
3. **Benchmark contra baseline** (`bench/baseline-ci.json`, piso conservador), com tolerância
   de 50% no runner compartilhado. A comparação fina por PR é a do workflow acima.
4. Publica `ghcr.io/nailtongomes/mensageiro` para amd64 e arm64, com SBOM, provenance
   (`mode=max`) e atestado de build. Tags: `X.Y.Z`, `X.Y`, `X` (a partir de 1.0) e `sha-<commit>`.
   `latest` só para versões estáveis.
5. Cria o GitHub Release com o digest imutável.

```bash
gh workflow run release.yml --ref main
```

Fixe a imagem por digest em produção (`ghcr.io/...@sha256:...`) e atualize de propósito.

### Benchmarks como bloqueio

Runner compartilhado tem ruído alto: serve para detectar falhas grosseiras, não para comparar
diferenças pequenas. No PR, o bloqueio é o piso de vazão (D-43); no release, o baseline. Para uma comparação fina, rode
`bench.run --profile full` na mesma máquina dedicada, antes e depois, e compare com
`bench.compare --tolerance 0.1`. Atualize `bench/baseline-ci.json` a partir de uma execução no
próprio runner do CI (artefato `desempenho-e-seguranca` ou `runs/` no branch `metrics`).
