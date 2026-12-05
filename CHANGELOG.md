# Histórico de versões

Formato baseado em [Keep a Changelog](https://keepachangelog.com/pt-BR/1.1.0/), com versões
[SemVer](https://semver.org/lang/pt-BR/). O processo de release está em
[`docs/release.md`](docs/release.md). Cada versão publica a imagem
`ghcr.io/nailtongomes/mensageiro:<versão>`.

Compatibilidade (D-53): dentro de uma versão maior, as rotas `/v1`, os cabeçalhos de entrega e
as variáveis de ambiente só ganham campos e opções novos. As migrations só avançam; voltar para
uma versão anterior exige o backup feito antes da atualização.

## [Não lançado]

### Adicionado

- **Kit de teste de ponta a ponta** FlaskHub → mensageiro → n8n
  ([`docs/teste-ponta-a-ponta.md`](docs/teste-ponta-a-ponta.md)): fluxo do n8n pronto para
  importar (confere a assinatura Standard Webhooks em JavaScript puro, a ordem por chave e
  responde `503`/`410`/`422` sob demanda), rota de administrador do FlaskHub
  (`POST /admin/mensageiro/e2e`) e script de linha de comando. Cinco cenários (simples,
  sequência, campo sensível, retentativa, `410`) e um relatório que aponta a etapa que falhou, a
  resposta do n8n e o que corrigir.
- `GET /v1/info` mostra `block_private_destinations` e `allowed_hosts_restricted` (D-57).

## [1.2.0] - 2026-12-05

Achados do teste de ponta a ponta da [issue #18](https://github.com/nailtongomes/mensageiro/issues/18)
(D-57 a D-59). Sem migration. A 1.0.0 e a 1.1.0 não chegaram a ser publicadas: a 1.2.0 é a
primeira imagem para produção.

### Adicionado

- **Bloqueio de destinos internos** (D-57, SSRF): o `PUT` recusa (`400`) URL com IP que não é
  público (loopback, rede privada, link-local, CGNAT, inclusive `127.1`, `2130706433`,
  `0x7f.1`), `localhost`, `*.local`, `*.internal` e nome sem domínio (`postgres`, `n8n`). Na hora
  do envio, o worker resolve o nome, confere todos os IPs e conecta no IP conferido, o que fecha
  o DNS rebinding. `BLOCK_PRIVATE_DESTINATIONS=false` desliga (aviso `private_destinations`).
- **Observação antes do banimento** (D-58): desde a primeira tentativa com token errado o IP fica
  em observação, com o alerta `auth_failures` e a lista na aba Bloqueios (tentativas, rota, user
  agent). Dá para dispensar ou **banir à mão** (`POST /v1/bans/{ip}`, botão *Banir agora*).
  `GET /v1/bans` ganhou `watching`, `max_failures` e `window_seconds`.
- Situação `expired:gone` (D-59).

### Alterado

- **Banimento automático só com 50 tentativas erradas em 24 horas** (D-58), em vez de 3 em 10
  minutos (`AUTH_BAN_MAX_FAILURES`, `AUTH_BAN_WINDOW_SECONDS`). Com `0`, só observa.
- `CLIENT_IP_HEADER` só vale quando a conexão vem de loopback ou rede privada (o proxy). Conexão
  direta de IP público usa o IP da conexão: ninguém forja `CF-Connecting-IP` para banir outro IP.
- **`410 Gone` encerra a entrega na hora** (D-59) como `expired` com motivo `gone`, em vez de
  ser retentado até o prazo. `/retry` continua valendo. O `404` segue retentado.
- Caddyfiles: o token de `/v1/ingest/<token>` e de `/share/<token>` sai como `***` nos logs de
  acesso e de erro do Caddy.

## [1.1.0] - 2026-12-05

Baixa manutenção em produção (D-54 a D-56). Nenhuma mudança de contrato, migration ou variável
removida.

### Adicionado

- **Backup automático do SQLite** (D-54): cópia online conferida uma vez por dia em
  `/data/backup`, guardando as 7 mais recentes (`BACKUP_INTERVAL_SECONDS`, `BACKUP_KEEP`,
  `BACKUP_DIR`), e uma cópia `pre-migracao-*` antes de aplicar uma migration num banco com dados
  (`BACKUP_BEFORE_MIGRATE`). Alertas `backup_failed` e `backup_stale`.
- **Alerta `disk_low`** (D-55): pouco espaço no volume de `DATA_DIR` (`ALERT_DISK_FREE_PERCENT`).
- **Alerta `config_warning`** (D-55): token fraco ou de exemplo, chave de criptografia só no
  volume, `PUBLIC_URL` vazio, cabeçalho de IP real de proxy sem `CLIENT_IP_HEADER` e backup
  desligado. Também vão para o log na partida. `CONFIG_WARNINGS_IGNORE` aceita um aviso.
- Métricas `mensageiro_disk_free_bytes`, `mensageiro_disk_free_ratio` e
  `mensageiro_backup_last_success_timestamp_seconds`.
- **Release pelo GitHub** (D-56): botão *Run workflow* no workflow `release`. Ele lança a versão
  do `pyproject.toml` da `main` e cria a tag no fim, só se tudo passar.
- **Varredura semanal** (D-56): Trivy na imagem da última release e pip-audit nas dependências
  dela. Se houver achado, abre uma issue; quando volta a passar, fecha.

### Alterado

- Compose de exemplo e de deploy: rotação de log do Docker (3 arquivos de 10 MiB por serviço).
- Dependabot também nos compose (exceto a imagem do mensageiro e as versões maiores do
  PostgreSQL). O Dockerfile tem cada imagem base numa linha `FROM`: antes, o Dependabot não via
  o Python nem o uv.
- `mensageiro backup` copia num passo só da API de backup do SQLite. Com escrita contínua, a cópia
  em vários passos podia recomeçar sem fim.

## [1.0.0] - 2026-12-05

Primeira versão para produção (caso FlaskHub). Reúne os PRs #7 a #14 e a issue #15.

### Adicionado

- **Rota de ingestão para filas legadas** (`POST /v1/ingest/{token}`, D-49): token só de
  ingestão no caminho (`MENSAGEIRO_INGEST_TOKENS`, mascarado no log), corpo igual ao lote e `200`
  para tudo o que foi resolvido. Itens inválidos ficam em `/v1/ignored?reason=invalid` e acendem o
  alerta `ingest_invalid`. `503` com `Retry-After` só para condição temporária.
- **Destino `test://delay/<ms>`** com espera real e **roteiro de adequação**
  (`mensageiro adequacy --url ... --token ...`, sequências A a L, saída 0 ou 1) contra o
  container sidecar ou a URL de produção (D-50).
- **Banimento de IP por token inválido** (D-51): 3 tentativas erradas em 10 min banem o IP até
  alguém remover (aba Bloqueios do painel, `DELETE /v1/bans/{ip}` ou `mensageiro unban <ip>`).
  Alerta `ip_banned`. IP real atrás do Cloudflare com `MENSAGEIRO_CLIENT_IP_HEADER`.
- **Smoke de produção** `POST /v1/smoke` (D-52): grava um `test://ok` e espera a entrega;
  `200` ou `503` com o passo que falhou.
- `GET /v1/info`: versão e configuração relevante para integrações (sem segredos).
- **Demo** com dados fictícios: `docker run --rm -p 8080:8080 ghcr.io/nailtongomes/mensageiro:1.0.0 demo`.
- Controle de versão: este arquivo, `docs/release.md`, imagens base e de exemplo com versão
  exata e limites de CPU e memória medidos nos arquivos compose.
- Já presentes antes desta versão: sobrescrita por chave com entrega da versão mais recente,
  spool local, estado terminal e ignorados auditáveis, lote (`/v1/webhooks:batch`), campos
  protegidos, versão por data RFC 3339 e empate (`VERSION_TIE`), entrega ordenada por chave,
  painel interno e compartilhado por cliente, destinos `test://`, canário, alertas, métricas
  Prometheus, CSV, backup e benchmarks.

### Alterado

- Imagem base `python:3.13.18-slim-trixie` e `uv 0.11.33` fixados; compose de exemplo e de
  deploy usam `ghcr.io/nailtongomes/mensageiro:1.0.0` em vez de `latest`.

[Não lançado]: https://github.com/nailtongomes/mensageiro/compare/v1.2.0...HEAD
[1.2.0]: https://github.com/nailtongomes/mensageiro/releases/tag/v1.2.0
[1.1.0]: https://github.com/nailtongomes/mensageiro/compare/v1.0.0...v1.1.0
[1.0.0]: https://github.com/nailtongomes/mensageiro/releases/tag/v1.0.0
