# Operação

## Modos de execução

A mesma imagem roda em três modos:

| Modo | Uso |
|---|---|
| `serve` | API e worker no mesmo processo. Instalação simples (SQLite). |
| `api` | Somente API. Com `MENSAGEIRO_API_WORKERS=N`, sobe N processos (PostgreSQL). |
| `worker` | Somente entregas e manutenção. Rode quantos quiser com PostgreSQL. |
| `demo` | `serve` com dados fictícios e destinos `test://`, num banco descartável. |

Outros comandos: `migrate`, `maintenance` (uma rodada de prune agora), `gen-token`, `gen-key`,
`reencrypt-secrets` (recifra os secrets após trocar a chave mestra), `test-run`, `backup`,
`adequacy` (roteiro de adequação contra uma URL), `bans` e `unban <ip>`. Versões e atualização:
[`release.md`](release.md).

## Experimentar localmente (compose de exemplo)

O [`compose.yaml`](../compose.yaml) da raiz sobe o mensageiro e um receptor de demonstração que
imprime cada entrega:

```bash
docker compose up -d
docker compose --profile demo run --rm seed     # opcional: dados de exemplo
docker compose logs -f receiver                 # ver as entregas chegando
```

Painel em `http://localhost:8080/dashboard`, token `troque-este-token` (ou o valor de
`MENSAGEIRO_TOKEN`). Com `docker compose up --build` ele usa o código local em vez da imagem
publicada. Não use esse arquivo em produção: ele não define chave de criptografia nem token
forte, e expõe a porta só em `127.0.0.1`.

## Instalação simples (SQLite) com Caddy e cloudflared

```bash
cd deploy
cp .env.example .env    # preencha MENSAGEIRO_API_TOKENS, MENSAGEIRO_ENCRYPTION_KEYS e CLOUDFLARE_TUNNEL_TOKEN
docker compose -f compose.sqlite.yml up -d
```

- No painel da Cloudflare (Zero Trust › Networks › Tunnels), aponte o hostname público para
  `http://caddy:80`.
- O [Caddyfile](../deploy/Caddyfile) limita o corpo a 4 MB, esconde `/metrics` do público e
  troca por `***` o token de `/v1/ingest/<token>` e de `/share/<token>` nos logs dele.
  Proteja `/dashboard` com Cloudflare Access se quiser uma segunda barreira além do token.
- **SQLite: uma instância.** Use volume local; não use filesystem de rede (NFS, SMB, EFS) e não
  rode duas instâncias sobre o mesmo arquivo.

### Proxy reverso: obrigatório em produção

Em produção, o mensageiro fica atrás do Caddy dos compose de `deploy/` (ou de outro proxy com
os mesmos cuidados). Não publique a porta 8080: nos compose de `deploy/` ela não sai da rede do
Docker, e nos exemplos com `docker run -p` ela fica em `127.0.0.1`. O uvicorn não tem prazo para
receber o cabeçalho: 1.500 conexões mandando o cabeçalho aos poucos (slowloris) ocupavam as vagas
de conexão (`HTTP_LIMIT_CONCURRENCY`) e o serviço respondia `503` para todos (issue #22). O
Caddy só abre conexão com o mensageiro depois do cabeçalho completo, e os
[Caddyfiles](../deploy/Caddyfile) trazem prazos:

| Prazo | Valor | O que corta |
|---|---|---|
| `read_header` | 10 s | Cabeçalho que não chega inteiro (slowloris) |
| `read_body` | 60 s | Requisição inteira, com o corpo; cobre a espera de até 30 s num reinício |
| `write` | 2 min | Resposta que o cliente não lê (o `POST /v1/smoke` espera até 60 s) |
| `idle` | 2 min | Conexão parada entre requisições |

**Keep-alive.** O tempo ocioso do proxy para o mensageiro precisa ficar abaixo do keep-alive do
uvicorn (`HTTP_KEEPALIVE_SECONDS`, 75 s). Os Caddyfiles de `deploy/` usam
`transport http { keepalive 60s }`; o padrão do Caddy (2 min) e o do Traefik (90 s) passam
disso. Sintoma do descompasso: `502` esporádico num PUT depois de alguns segundos sem tráfego
(até a 1.3.0, o uvicorn fechava em 5 s).

O corpo vai do Caddy para o mensageiro enquanto chega. Para o corpo lento, o mensageiro tem o
próprio prazo: `HTTP_BODY_TIMEOUT_SECONDS` (30 s), e responde `408`.

**Reinício e atualização sem `502`.** Enquanto o mensageiro reinicia, a porta fica fechada por
alguns segundos (desligamento, migrations, cópia pré-migração). O Caddy tenta de novo a cada
250 ms por até 30 s (`lb_try_duration`), em vez de responder `502`; o cliente só vê a demora.
Medido com PUTs contínuos (de 50 B e de 900 KB) por três reinícios, uma recriação do container e
uma parada de 22 s: nenhum erro. Só se repete o que não chegou a abrir conexão, por isso PUT e
POST com corpo também são repetidos. Uma requisição que já estava no mensageiro quando o processo
morreu (`kill -9`, falta de memória) recebe `502`, e quem envia repete (repetir um PUT igual é
seguro). Parada de mais de 30 s: `502`.

### Partida e desligamento

- **Desligamento** (`docker compose stop`, atualização): no sinal, o worker para de reservar na
  hora e drena as entregas em voo junto com as conexões HTTP, cada um com
  `SHUTDOWN_GRACE_SECONDS` (20 s); depois o spool fecha (até 5 s). Cabe nos 30 s; os compose
  dão 60 s de margem (`stop_grace_period`). Antes, passava de 40 s e o Docker matava o processo
  com resultados em voo ([D-69](decisoes.md)).
- **Partida com o banco fora** (ex.: reinício do servidor, PostgreSQL ainda subindo): tenta de
  novo por até `STARTUP_DB_WAIT_SECONDS` (120 s), um log por tentativa, antes de sair.
- **Worker do `serve`**: se o laço do worker cair por um bug, a API registra
  (`worker caiu (...)` no log, `mensageiro_worker_crashes_total`) e sobe outro com espera
  crescente até 60 s; enquanto isso `/ready` responde `503` (`worker_down`). Reporte o log.

### Processo travado

O `serve` e a `api` mandam um sinal de vida ao supervisor. Depois de `WATCHDOG_SECONDS` (30 s) sem
sinal, o supervisor registra no log a pilha de cada thread, encerra o processo e sobe outro
([D-86](decisoes.md)). Pedidos já aceitos não se perdem; entregas em voo voltam em até 40 s e podem
se repetir, com o mesmo `webhook-id`.

- A troca aparece na auditoria como `process_restart`, com o motivo: `travado` ou o código de saída.
- A partida não conta: uma migração demorada não é interrompida.
- O worker separado, ou o `serve` com a reciclagem desligada, encerra a si mesmo com o código `70` e
  depende do `restart: unless-stopped`.
- Se acontecer mais de uma vez, abra uma issue com o trecho do log.

### Reciclagem do processo

Para a memória não crescer sem limite num serviço que fica meses no ar, o processo se recicla
([D-71](decisoes.md)): a API depois de `MAX_REQUESTS` requisições (50 mil, mais um sorteio de
até 10 mil), o worker separado depois de `WORKER_MAX_DELIVERIES` tentativas, e qualquer um acima
de `MAX_RSS_MIB` (200 MiB). É o mesmo desligamento ordenado do SIGTERM.

- No `serve` e na `api` (um processo), o PID 1 do container passa a ser o supervisor
  `python -m mensageiro.recycle`, que segura a porta; quem atende é o filho
  `python -m mensageiro serve` (`docker top` mostra os dois). Ele custa ~15 MiB.
- Cada troca segura os pedidos novos por ~1 s (mais o fim das entregas em andamento, até
  `SHUTDOWN_GRACE_SECONDS`); nenhum é recusado. O log mostra `reciclando o processo após N
  requisições` e `processo filho [pid] reciclado; subindo outro`.
- Com o banco fora, a reciclagem espera o banco voltar (`reciclagem adiada (...)` no log), para
  o processo novo não ficar parado na partida enquanto o spool poderia aceitar.
- O worker separado sai com `0` ao reciclar e depende do `restart: unless-stopped` dos compose.
- Com `API_WORKERS>1`, quem recicla por requisições é o uvicorn: sem a espera pelo banco.
- Os avisos de configuração da partida se repetem no log a cada troca.
- `MAX_REQUESTS=0` e `MAX_RSS_MIB=0` voltam ao processo único da 1.3.0.

Para medir a memória numa carga longa:

```bash
uv run python -m bench.run --profile soak --soak-minutes 30 --out soak.json
```

O resultado traz RSS e PSS a cada 10 s e a inclinação em MiB/h depois do aquecimento.

## Para crescer (PostgreSQL)

```bash
docker compose -f compose.postgres.yml up -d --scale worker=3
```

API e workers escalam horizontalmente. A reserva usa `FOR UPDATE SKIP LOCKED`, a manutenção roda
em um só worker por vez (advisory lock) e as migrations também usam advisory lock, então várias
réplicas podem subir juntas. Regras e contratos são os mesmos do SQLite: a mesma suíte de testes
roda nos dois bancos.

Migração de SQLite para PostgreSQL: não há ferramenta automática. Como só importa o último
estado, o caminho simples é apontar o cliente para a instalação nova e republicar o estado
atual (o exemplo Flask faz isso com a marca de sincronização). Mantenha a antiga ativa até
drenar.

## Configuração

Todas as variáveis têm prefixo `MENSAGEIRO_`. As principais:

| Variável | Padrão | Descrição |
|---|---|---|
| `API_TOKENS` | — (obrigatório) | Tokens aceitos, separados por vírgula |
| `API_READONLY_TOKENS` | — | Tokens só de leitura (consulta, CSV, relatórios, `/metrics`); sem ações, exportação nem secrets |
| `ENCRYPTION_KEYS` | gera `/data/encryption.key` | Chaves Fernet separadas por vírgula; a primeira cifra, todas decifram |
| `DATABASE_URL` | `sqlite:////data/mensageiro.db` | Ou `postgresql+psycopg://usuario:senha@host/banco` |
| `SUCCESS_STATUS_CODES` | `2xx` | Códigos que confirmam entrega, separados por vírgula; `2xx` vale por 200 a 299 ([D-88](decisoes.md)). Pode ser trocado por chave no `PUT` |
| `RETRY_SCHEDULE` | `60,300,1800,7200,21600` | Degraus do backoff em segundos; o último se repete |
| `RETRY_MAX_INTERVAL` | `21600` | Teto do intervalo |
| `RETRY_JITTER` | `0.2` | Variação aleatória ±20% |
| `TTL_SECONDS` | `604800` | Prazo para entregar cada revisão (7 dias) |
| `MAX_ATTEMPTS` | vazio | Sem limite de tentativas: vale o prazo |
| `TIMEOUT_SECONDS` | `10` | Timeout total de cada envio |
| `LEASE_MARGIN_SECONDS` | `30` | Folga da reserva: a entrega em andamento de um worker que morreu volta para a fila em `TIMEOUT_SECONDS` + esta folga (40 s no padrão), sem contar tentativa |
| `CONCURRENCY` | `32` | Envios HTTP simultâneos por worker (a gravação do resultado não ocupa vaga, D-42) |
| `PER_HOST_CONCURRENCY` | `8` | Envios simultâneos por destino: um destino lento não bloqueia os outros |
| `HOST_DEGRADE_AFTER` | `1` | Falhas seguidas do servidor (sem resposta, `5xx`, `429`) para o destino ficar degradado: um envio por vez, com recuo, e as pendentes dele vão para o fim do recuo, ou são espalhadas se forem mais de 500 ([D-72](decisoes.md), [D-87](decisoes.md)); `0` desliga |
| `HOST_BACKOFF_SECONDS` / `HOST_BACKOFF_MAX_SECONDS` | `5` / `300` | Recuo do destino degradado: dobra a cada falha seguida até o teto; `Retry-After` alonga até o teto |
| `DEGRADED_HOSTS_SHARE` | `0.25` | Fração de `CONCURRENCY` que os destinos degradados podem ocupar juntos |
| `MAX_PAYLOAD_BYTES` / `MAX_BODY_BYTES` | 1 MiB / 2 MiB | Limites de entrada |
| `ALLOWED_HOSTS` | vazio (qualquer) | Restringe destinos (`api.x.com,.parceiro.com`) |
| `BLOCK_PRIVATE_DESTINATIONS` | `true` | Recusa destino em rede interna (IP não público, `localhost`, nome sem domínio) no `PUT` e confere o IP resolvido no envio ([D-57](decisoes.md)) |
| `API_WORKERS` | `1` | Processos da API no modo `api` |
| `HTTP_LIMIT_CONCURRENCY` | `1024` | Requisições HTTP simultâneas por processo; acima disso, `503` |
| `METRICS_PUBLIC` | `false` | `/metrics` sem token |
| `INGEST_BATCH_MAX` | `128` | Máximo de PUTs por transação no commit em grupo ([D-35](decisoes.md)) |
| `INGEST_WRITERS` | `1` (SQLite) / `4` (PostgreSQL) | Escritores de ingestão por processo |
| `MAX_BATCH_ITEMS` | `1000` | Itens por chamada de `POST /v1/webhooks:batch` |
| `MAX_SENSITIVE_PATHS` | `32` | Caminhos protegidos por PUT (`sensitive_paths`) |
| `PUBLIC_URL` | vazio | Endereço público (ex.: `https://mensageiro.exemplo.com`) para montar o link compartilhado |
| `SHARE_FRAME_ANCESTORS` | `*` | Origens que podem pôr o painel compartilhado em iframe ([D-44](decisoes.md)) |
| `TEST_DESTINATIONS` | `true` | Destinos `test://` e `POST /v1/test-run` ([D-45](decisoes.md)) |
| `TEST_USER_ID` | `teste-mensageiro` | `user_id` dos cenários de teste |
| `ALERTS_IGNORE_TEST_USER` | `true` | O `user_id` de teste fica fora dos alertas ([D-48](decisoes.md)) |
| `TEST_RETENTION_SECONDS` | `86400` | Retenção curta do `user_id` de teste: o que terminou é apagado |
| `TEST_CANARY_INTERVAL` | `0` (desligado) | Canário: um `test://ok` a cada N segundos; use ≥ `MAINTENANCE_INTERVAL` |
| `TEST_CANARY_MAX_SECONDS` | `120` | Alerta `canary` se o canário não for entregue nesse tempo |
| `SHARE_VIEW_CACHE_SECONDS` | `300` | Cache da visão do link compartilhado, por cliente ou destino |
| `SHARE_RATE_LIMIT_PER_MINUTE` | `120` | Requisições por IP e minuto em `/share/*`, `/analysis/*` e `/assinatura/*` (`0` desliga) |
| `ANALYSIS_LINK` | `false` | Link de análise diário e anonimizado para diagnóstico ([D-74](decisoes.md)) |
| `ANALYSIS_LINK_MAX_IPS` | `3` | IPs distintos por dia no link de análise antes do alerta `analysis_link_misuse` |
| `ANALYSIS_CACHE_SECONDS` | `600` | Cache do resumo do link de análise |
| `VERSION_TIE` | `reject` | Mesma `source_version` com conteúdo diferente: `reject` (`409`) ou `replace` (vence o último, [D-46](decisoes.md)) |
| `ALERT_CLIENT_FAILING_MIN` / `_SECONDS` | `5` / `1800` | Alerta por cliente: N entregas falhando há mais de X segundos |
| `ALERT_DESTINATION_PAUSED_SECONDS` | `86400` | Alerta `destination_paused`: destino pausado há mais que isso ([D-82](decisoes.md)) |
| `USER_AGENT` | `mensageiro` | Sem `/`, recebe `/<versão>`; com `/`, vai exato (ex.: `Worker-Pet-N3/v1.0`) |
| `INGEST_TOKENS` | vazio | Tokens só de ingestão para `POST /v1/ingest/{token}` (filas legadas, [D-49](decisoes.md)) |
| `AUTH_BAN_MAX_FAILURES` | `50` | Tentativas com token errado que banem o IP; antes disso o IP fica em observação (`0` desliga só o automático; o manual vale, [D-68](decisoes.md)) |
| `AUTH_BAN_WINDOW_SECONDS` | `86400` | Janela da contagem e da observação (24 h) |
| `AUTH_BAN_ALLOWLIST` | loopback e redes privadas | IPs ou redes CIDR nunca banidos (ficam só em observação) |
| `CLIENT_IP_HEADER` | vazio | Cabeçalho com o IP real (`CF-Connecting-IP` atrás do Cloudflare Tunnel); só vale vindo de loopback ou rede privada |
| `FORWARDED_ALLOW_IPS` | loopback e redes privadas | De quem o `X-Forwarded-For` é aceito (IPs ou CIDR; `*` = qualquer um, como antes da 1.2.1, [D-61](decisoes.md)) |
| `AUTH_BAN_REFRESH_SECONDS` | `10` | Releitura dos banimentos do banco (vários processos, `mensageiro unban`) |
| `BACKUP_INTERVAL_SECONDS` | `86400` | Backup automático do SQLite a cada N segundos (`0` desliga, [D-54](decisoes.md)) |
| `BACKUP_KEEP` | `7` | Cópias automáticas guardadas |
| `BACKUP_DIR` | `<DATA_DIR>/backup` | Pasta das cópias e do `ultimo-backup.json` |
| `BACKUP_BEFORE_MIGRATE` | `true` | Cópia `pre-migracao-*` antes de migrar um banco SQLite com dados |
| `ALERT_DISK_FREE_PERCENT` | `10` | Alerta `disk_low` abaixo desse percentual livre no volume de `DATA_DIR` ([D-55](decisoes.md)) |
| `CONFIG_WARNINGS_IGNORE` | vazio | Códigos de `config_warning` aceitos (ex.: `public_url`) |
| `SQLITE_SYNCHRONOUS` | `FULL` | `fsync` do WAL a cada commit: um `201` sobrevive a queda de energia ([D-64](decisoes.md)). `NORMAL` só por escolha explícita |
| `DB_STATEMENT_TIMEOUT_SECONDS` | `30` | PostgreSQL: prazo de lock e de comando nas escritas do worker (`0` desliga, [D-65](decisoes.md)) |
| `STARTUP_DB_WAIT_SECONDS` | `120` | Na partida, tenta de novo com o banco fora antes de desistir ([D-69](decisoes.md)) |
| `SHUTDOWN_GRACE_SECONDS` | `20` | Desligamento: prazo das conexões HTTP e da drenagem do worker, em paralelo ([D-69](decisoes.md)) |
| `HTTP_BODY_TIMEOUT_SECONDS` | `30` | Corpo da requisição que não chega nesse prazo recebe `408` ([D-70](decisoes.md)) |
| `ALERT_RESOLVE_SECONDS` | `300` | Alerta ausente por esse tempo antes do "resolvido" (`0` resolve na hora, [D-66](decisoes.md)) |
| `STATS_CACHE_SECONDS` | `5` | Cache de `/v1/stats/summary` e `/v1/alerts`, e do instantâneo de alertas que a manutenção e o `/metrics` compartilham (`0` desliga) |
| `HTTP_KEEPALIVE_SECONDS` | `75` | Tempo que o uvicorn mantém a conexão ociosa; precisa ficar acima do proxy (ver "Proxy reverso") |
| `MAX_REQUESTS` | `50000` | API: recicla o processo depois de tantas requisições (`0` desliga, [D-71](decisoes.md)) |
| `MAX_REQUESTS_JITTER` | `10000` | Sorteio somado ao limite acima, para os processos não reciclarem juntos |
| `WORKER_MAX_DELIVERIES` | `50000` | Worker separado: recicla depois de tantas tentativas registradas (`0` desliga) |
| `WORKER_MAX_DELIVERIES_JITTER` | `10000` | Sorteio somado ao limite acima |
| `MAX_RSS_MIB` | `200` | Recicla o processo acima dessa memória (RSS), conferida a cada 30 s (`0` desliga; senão, 64 ou mais) |
| `WATCHDOG_SECONDS` | `30` | Troca o processo que fica esse tempo sem sinal de vida (`0` desliga, [D-86](decisoes.md)) |
| `GC_FREEZE` | `true` | `gc.freeze()` depois da partida: os objetos da partida saem das coletas de lixo |

Política de entrega, retenção e alertas: ver as seções abaixo e
[`config.py`](../src/mensageiro/config.py), que lista todas as opções.

Não há pausa automática por falhas prolongadas: uma chave só sai de `pending` por entrega,
cancelamento ou prazo.

### CPU e memória

Medido em 2026-12-05 com a imagem `1.0.0` em `serve` (SQLite), com `--cpus 1 --memory 256m`
numa máquina de 4 vCPU:

| Situação | CPU | Memória (RSS do container) |
|---|---|---|
| parado | ~0% | ~70 MiB |
| perfil FlaskHub: ~10 PUT/s por 2 min + um lote de 500 a cada 30 s | média 11%, pico 30% | até 90 MiB |
| saturado, ~250 PUT/s ([benchmarks](benchmarks.md)) | ~1 núcleo | até 112 MiB |

Desde a 1.4.0, o supervisor da reciclagem soma ~15 MiB ao container; num soak de 12 min a
20 PUT/s, o processo que atende ficou em ~107–113 MiB, abaixo do teto de `MAX_RSS_MIB`.

Cada lote de 500 levou ~0,2 s, e o roteiro de adequação passou inteiro dentro desses limites. Os
compose trazem a recomendação:

| Serviço | Limite | Reserva |
|---|---|---|
| `mensageiro` (`serve`, SQLite) | 1 CPU, 256 MiB | 0,25 CPU, 128 MiB |
| `api` e `worker` (PostgreSQL), por processo | 1 CPU, 256 MiB | 0,25 CPU, 128 MiB |
| `postgres` | 1 CPU, 512 MiB | — |
| `caddy` / `cloudflared` | 0,5 CPU, 128 / 256 MiB (folga, não medido) | — |

Mais de 1 CPU não ajuda o `serve`: é um processo Python, que usa ~1 núcleo. Para mais vazão, use
a topologia com PostgreSQL. Na VPS, deixe ~512 MiB livres para o sistema e o cache de disco do
SQLite.

### Rajadas e topologia

O PUT é `async` e grava em grupo ([D-35](decisoes.md)): o que chega enquanto uma transação grava
entra na próxima. Isso é o que segura uma rajada (centenas de PUTs de uma vez) sem fila de
threads disputando o banco. Medido nesta máquina de 4 vCPU, SQLite em `serve`:

| Carga | p50 | p99 |
|---|---:|---:|
| 1 PUT por vez | 8 ms | 34 ms |
| 500 PUTs de uma vez (64 conexões) | 92 ms | 158 ms |
| 1.000 PUTs de uma vez (256 conexões) | 253 ms | 446 ms |
| 1 chamada de lote com 500 itens | 291 ms | 365 ms |

Com SQLite, mantenha um processo (`serve`): API e worker em processos separados disputam o lock do
arquivo e o p99 piora (500 PUTs de uma vez: p99 de 803 ms). Para menor latência do PUT com
volume alto, use PostgreSQL na topologia `split`. Detalhes em [benchmarks.md](benchmarks.md#rajadas).

Acompanhe `mensageiro_ingest_batch_size` (itens por transação: perto de 1 = sem disputa) e
`mensageiro_ingest_queue` (PUTs esperando o escritor).

## Banco travado ou fora do ar: spool local

O objetivo é nunca recusar um pedido de envio por causa do banco. Quando gravar no banco
principal falha por um motivo previsível (lock além de `INGEST_DB_TIMEOUT_MS`, timeout de
conexão ou do pool, banco fora do ar), o PUT:

1. grava o pedido num SQLite auxiliar em `<DATA_DIR>/spool/` (`synchronous=FULL`), com o
   `secret` opcional cifrado;
2. responde `202 {"spooled": true}`;
3. um consolidador em cada processo da API aplica as entradas no banco principal, em ordem de
   chegada e com as regras normais, a cada `SPOOL_CONSOLIDATE_INTERVAL` (1s), com backoff até
   `SPOOL_MAX_BACKOFF_SECONDS` (5s) enquanto o banco continuar fora.

Detalhes:

- **Um arquivo por processo**, protegido por `flock`. Se um processo morre com entradas no
  spool, qualquer processo vivo que use o mesmo diretório drena o arquivo órfão (verificação a
  cada 10s) e o apaga.
- **Ordem:** enquanto o processo tiver entradas no spool, os PUTs seguintes vão para trás delas.
- **Sobrescrita:** com `source_version`, uma entrada antiga recebe `409` na consolidação e vai
  para a lista de rejeitadas. Sem `source_version`, uma entrada mais antiga que a revisão atual
  é descartada como obsoleta. Por isso, use `source_version` sempre que puder.
- **Limite:** `SPOOL_MAX_BYTES` (1 GiB). Acima disso, ou com o disco cheio, o PUT responde `503` com
  `Retry-After`. Com espaço de novo, volta a aceitar sem reiniciar ([D-86](decisoes.md)).
- **Arquivo danificado:** fica na pasta, com o alerta `spool_unreadable`, e o spool segue em um
  arquivo novo.
- **Volume:** o diretório precisa ser persistente (`/data` nas composições). No compose do
  PostgreSQL, as réplicas da API compartilham o volume `api-data`: cada processo grava no próprio
  arquivo, e um processo vivo drena o arquivo de uma réplica que morreu. O `flock` só vale entre
  containers do mesmo host: não ponha o spool em filesystem de rede.
- `/ready` responde `200 {"status": "degraded"}` com o banco fora: o serviço continua aceitando.
  Com o SQLite só travado por outra escrita, a leitura passa (WAL) e ele responde `ready`,
  enquanto os `PUT` vão para o spool.

O worker também não desiste: reserva e gravação de resultados entram em backoff exponencial
(1s, 2s, 4s... até `DB_RETRY_MAX_SECONDS`). Um resultado de entrega espera o banco voltar em vez
de ser reenviado.

| Variável | Padrão | Descrição |
|---|---|---|
| `SPOOL_ENABLED` | `true` | Liga o spool local |
| `SPOOL_DIR` | `<DATA_DIR>/spool` | Diretório dos arquivos |
| `INGEST_DB_TIMEOUT_MS` | `5000` | Espera máxima de um PUT por locks do banco antes de ir para o spool |
| `DB_CONNECT_TIMEOUT_SECONDS` / `DB_POOL_TIMEOUT_SECONDS` | `5` / `1` | Timeouts de conexão (PostgreSQL) e de espera por conexão do pool. O pool cobre as threads da API, os escritores, o worker e uma folga (no PostgreSQL, até ~56 conexões por processo; com `API_WORKERS>1`, confira o `max_connections` ou reduza `THREADPOOL_SIZE`) |
| `SPOOL_MAX_BYTES` | 1 GiB | Tamanho máximo do spool por processo |
| `SPOOL_REJECTED_RETENTION_SECONDS` | 7 dias | Retenção das entradas rejeitadas |
| `ALERT_SPOOL_AGE_SECONDS` | `60` | Idade que dispara `spool_backlog` (crítico com 10×) |

## Retenção, auto prune e janela de deduplicação

A limpeza é automática, incremental (lotes de `PRUNE_BATCH`, a cada `MAINTENANCE_INTERVAL`
segundos) e configurável:

Retenção para prestação de contas: por quanto tempo o detalhe de cada desfecho fica no painel
e na API ([D-19](decisoes.md)).

| Desfecho | Detalhe disponível por | Variável |
|---|---|---|
| Entregue | 7 dias após a entrega | `RETENTION_DELIVERED_SECONDS` |
| Expirado, cancelado, abortado, exportado | 15 dias após finalizar | `RETENTION_FAILED_SECONDS` |
| Pedido ignorado | 15 dias após a última repetição | `RETENTION_IGNORED_SECONDS` |
| Ação administrativa (auditoria) | 90 dias | `AUDIT_RETENTION_SECONDS` |

"Detalhe" é payload, labels, tentativas e histórico de revisões. Depois disso a chave é
compactada (fica o registro mínimo abaixo, com `user_id` e status). A janela de deduplicação
precisa ser maior ou igual às retenções; o serviço recusa a partida se não for.

Limites que valem o tempo todo:

| O quê | Quando sai | Variável |
|---|---|---|
| Tentativas de entrega | Após 15 dias, e no máximo 20 por chave | `ATTEMPT_RETENTION_SECONDS`, `MAX_ATTEMPTS_KEPT_PER_KEY` |
| Trecho da resposta do destino | Só de falhas, até 1 KiB | `RESPONSE_EXCERPT_BYTES` |
| Payloads de revisões substituídas | Imediatamente: só a revisão atual tem payload | — |
| Histórico resumido de revisões | No máximo 20 por chave | `MAX_REVISIONS_KEPT_PER_KEY` |
| Registro mínimo (chave, `user_id`, status, revisão, `source_version`, hash, flag terminal, secret cifrado) | 30 dias após finalizar | `DEDUP_WINDOW_SECONDS` |

**Uma revisão atual pendente nunca é apagada por idade.** Ela fica em `pending` até ser
entregue, cancelada ou expirar pelo prazo. Expirada ou cancelada, mantém o payload pelos 15 dias
de retenção, e `/retry` pode reativá-la nesse período; entregue, `/replay` reenvia por 7 dias.

O fechamento por estado terminal também dura enquanto existir o registro mínimo (30 dias):
depois da janela de deduplicação a chave some, e um PUT para ela começa do zero.

### A janela de deduplicação

Deduplicação eterna e remoção completa dos registros são requisitos incompatíveis. Por isso:

- **Durante 30 dias após finalizar** (padrão), o registro mínimo continua lá: um PUT repetido é
  reconhecido como repetição, e uma `source_version` antiga recebe `409`.
- **Depois da janela**, a chave some por completo. Reutilizá-la cria uma solicitação nova
  (revisão 1), mesmo com o conteúdo idêntico ao antigo.

Se o seu cliente pode reenviar estados muito antigos, aumente `DEDUP_WINDOW_SECONDS` ou use
chaves que nunca se repetem.

### SQLite: checkpoint e espaço em disco

Apagar linhas não reduz o arquivo na hora. O serviço:

- usa `journal_mode=WAL`, `synchronous=FULL` (`SQLITE_SYNCHRONOUS`, [D-64](decisoes.md)),
  `busy_timeout`, transações curtas e um único escritor por processo;
- cria o banco com `auto_vacuum=INCREMENTAL` e, a cada `SQLITE_CHECKPOINT_INTERVAL` (5 min), roda
  `wal_checkpoint(PASSIVE)`, `incremental_vacuum` (devolve páginas livres ao sistema de arquivos
  aos poucos) e `PRAGMA optimize`. O checkpoint `PASSIVE` não segura quem grava; o WAL só é
  truncado (`TRUNCATE`) acima de 64 MiB, com espera de no máximo 100 ms por leitores. Antes, o
  `TRUNCATE` a cada 5 min podia travar as gravações por até 5 s e mandar os PUTs para o spool.
  O checkpoint, o vacuum e o `optimize` entram na fila de escrita; se falharem, a rodada segue
  (aviso no log). No checkpoint, isso evita um defeito raro do SQLite anterior ao 3.51.3, que pode
  corromper o banco quando ele coincide com uma gravação ([D-88](decisoes.md)). A versão em uso
  aparece em `sqlite_version`, no `GET /v1/info`.

`mensageiro maintenance` força uma rodada completa. Um `VACUUM` completo (bloqueante) só é
necessário em casos extremos; rode com o serviço parado.

## Demo, smoke e adequação

- **Demo** (dados fictícios, sem rede):
  `docker run --rm -p 8080:8080 ghcr.io/nailtongomes/mensageiro:1.18.1 demo`. O painel fica em
  `http://localhost:8080/dashboard`, com o token `demo`. O banco fica em `/data/demo` e é refeito
  a cada partida (`--keep` reaproveita). Tem selo DEMO no painel. Não exponha: o token é fixo.
- **Smoke** depois de um deploy: `POST /v1/smoke` responde `200` se um `test://ok` foi
  entregue de ponta a ponta. Serve para o n8n também (token só de leitura).
- **Adequação** contra produção: `mensageiro adequacy --url ... --token ...` (ver
  [integração Flask](integracao-flask.md#conferir-antes-de-mexer-no-flaskhub-adequação-e-smoke)).
- **Ponta a ponta** com o FlaskHub e um fluxo do n8n de verdade (assinatura, ordem,
  retentativa, `410`): [teste de ponta a ponta](teste-ponta-a-ponta.md).

## Banimento de IP

Quem erra o token fica **em observação** desde a primeira tentativa ([D-58](decisoes.md)): o
alerta `auth_failures` avisa, e a aba **Bloqueios** mostra o IP com tentativas, rota e user agent.
Daí:

- se é a origem (FlaskHub) com token trocado, corrija o token e clique em **Dispensar**;
- se é suspeito, clique em **Banir agora** (`POST /v1/bans/{ip}`);
- se ninguém fizer nada, 50 tentativas erradas em 24 horas banem o IP sozinhas (com
  `AUTH_BAN_MAX_FAILURES=0`, nunca; o banimento manual continua valendo).

A observação fica em memória e guarda no máximo 10 mil IPs (sai o mais antigo).

O banimento vale até alguém remover; o alerta `ip_banned` avisa. Se o seu IP foi banido e você
não alcança o painel (na pasta `deploy/`, com o `COMPOSE_FILE` do `.env`; no compose do
PostgreSQL o serviço se chama `api`):

```bash
docker compose exec mensageiro mensageiro bans
```

```bash
docker compose exec mensageiro mensageiro unban 203.0.113.7
```

Atrás do Cloudflare Tunnel, defina `MENSAGEIRO_CLIENT_IP_HEADER=CF-Connecting-IP`. Sem ele, o IP
visto é o do Caddy (rede privada, nunca banido), e o banimento não protege nada. O cabeçalho só
vale quando a conexão vem do proxy (loopback ou rede privada): quem chega direto, de IP público,
não consegue forjá-lo. Se um cliente legítimo foi banido por um token trocado, corrija o token
na origem **antes** de remover.

## Configuração de produção recomendada

Além dos tokens, da chave e do `PUBLIC_URL` (checklist abaixo):

| Variável | Valor | Por quê |
|---|---|---|
| `CLIENT_IP_HEADER` | `CF-Connecting-IP` | O banimento vê o IP real, não o do Caddy |
| `ALLOWED_HOSTS` | os hosts dos clientes, se conhecidos (`hooks.cliente.com,.cliente.com`) | Proteção mais forte contra destino indevido; o bloqueio de rede interna ([D-57](decisoes.md)) vale de qualquer jeito |
| `ALERT_WEBHOOK_URL` | URL do n8n (ou ntfy) | Observar em vez de bloquear: destino falhando, token errado, disco, backup |
| `AUTH_BAN_ALLOWLIST` | padrão + o IP fixo do FlaskHub, se ele publica pela internet | Uma rotação de token malfeita deixa a origem em observação, nunca banida |

`MAX_ATTEMPTS`, `LEASE_MARGIN_SECONDS` e `PER_HOST_CONCURRENCY` ficam no padrão: para poucos
webhooks por minuto sobram (o `410` já encerra na hora, [D-59](decisoes.md)). Desde a 1.5.0, um
destino que trava ou cai recebe um envio por vez, com recuo crescente, e não segura as vagas dos
outros ([D-72](decisoes.md)): `CONCURRENCY` também pode ficar no padrão. No log, `destino
<host> degradado` e `destino <host> normalizado` marcam o início e o fim de cada episódio.

## Backup

- **SQLite, automático ([D-54](decisoes.md)):** uma vez por dia o serviço copia o banco em uso
  (API de backup do SQLite, num passo só), roda `PRAGMA integrity_check` na cópia e guarda as 7
  mais recentes em `/data/backup/mensageiro-AAAAMMDD-HHMMSS.db`. O resultado da última tentativa
  fica em `/data/backup/ultimo-backup.json`. Se falhar, o alerta `backup_failed` acende e o
  serviço tenta de novo em até 1 hora; sem cópia boa há mais de 2 dias, acende `backup_stale`.
- **Espaço em disco ([D-87](decisoes.md)):** antes de copiar, o serviço confere se a cópia cabe. Se
  não cabe, apaga as automáticas mais antigas, sempre mantendo a mais recente, e registra no log. Se
  você vê menos cópias que `BACKUP_KEEP`, é isso: aumente o volume ou reduza o número. Se nem assim
  couber, nada é apagado e o `backup_failed` mostra o tamanho da cópia e o espaço livre.
- **Antes de cada migration**, num banco que já tem dados, sai uma cópia
  `/data/backup/pre-migracao-<de>-para-<até>-*.db` (ficam as 3 últimas). Se essa cópia falhar, a
  migration não roda e o serviço não sobe: confira o espaço em disco.
- **Fora do servidor:** as cópias ficam no mesmo volume do banco. Elas protegem de erro de
  software, de migration ou de corrupção, mas não da perda do disco. Sincronize `/data/backup`
  para fora (rclone, restic, o snapshot do provedor) e guarde a chave de criptografia em outro
  lugar.
- **Manual**, com o serviço rodando: `mensageiro backup /backup/mensageiro-$(date +%F).db` (a mesma
  cópia conferida). Dentro do contêiner:
  `docker compose exec mensageiro mensageiro backup /data/backup/manual.db`. Copiar o arquivo
  enquanto ele está aberto pode gerar uma cópia inconsistente. Com o serviço parado normalmente, o
  `.db` está completo; se ele caiu (`kill -9`, falta de energia), copie também o `-wal`. Pedidos ainda no spool local
  (`GET /v1/spool`) não entram no backup.
- **Restaurar ([D-86](decisoes.md)):** com o serviço parado, `mensageiro restore` confere a cópia
  mais recente e mostra data, pedidos e pendentes, sem mudar nada. Com `--sim`, troca o banco e
  guarda o atual ao lado, como `mensageiro.db.antes-<data>`.

  ```bash
  docker compose stop mensageiro
  docker compose run --rm mensageiro restore         # só mostra
  docker compose run --rm mensageiro restore --sim   # troca
  docker compose start mensageiro
  ```

  Outra cópia: `restore /data/backup/<arquivo>.db`. O que mudou depois da cópia se perde, e o que
  foi entregue depois dela pode ser reenviado, com o mesmo `webhook-id`. Uma `pre-migracao-*`
  restaurada nesta versão é migrada de novo ao subir; para voltar de versão, use também a imagem
  antiga.
- **PostgreSQL:** `pg_dump` ou o backup do seu provedor.
- **Guarde `MENSAGEIRO_ENCRYPTION_KEYS`** (ou `/data/encryption.key`) separado do backup. Sem ela,
  os secrets não podem ser decifrados. O alerta `config_warning` (`encryption_key_in_volume`)
  lembra disso enquanto a chave só existir no volume.

## Disco, logs e avisos de configuração

- **Disco ([D-55](decisoes.md)):** o alerta `disk_low` acende com menos de 10% livre no volume de
  `/data` (banco, spool e backups) e fica crítico abaixo de 5%. A métrica
  `mensageiro_disk_free_ratio` mostra o mesmo no Prometheus.
- **Logs ([D-56](decisoes.md)):** todos os serviços dos compose usam o driver `json-file` com
  rotação, até 3 arquivos de 10 MiB cada. Se você monta o seu próprio compose, copie o bloco
  `x-logging`.
- **Avisos de configuração:** na partida, o log mostra `configuração a revisar [<código>]`, e o
  alerta `config_warning` fica aceso até corrigir. Os códigos:

  | Código | O que significa |
  |---|---|
  | `weak_token` | Token com menos de 24 caracteres ou de exemplo (`troque...`) |
  | `encryption_key_in_volume` | Sem `ENCRYPTION_KEYS`: a chave só existe no volume |
  | `public_url` | Sem `PUBLIC_URL`: o link compartilhado usa o endereço da requisição |
  | `client_ip_header` | Chega `CF-Connecting-IP` (ou parecido) de rede privada e `CLIENT_IP_HEADER` está vazio: o banimento não protege nada |
  | `unknown_variable` | Variável `MENSAGEIRO_` com nome errado, ignorada; o aviso diz o nome certo |
  | `backup_disabled` | SQLite com `BACKUP_INTERVAL_SECONDS=0` |
  | `private_destinations` | `BLOCK_PRIVATE_DESTINATIONS=false` sem `ALLOWED_HOSTS`: qualquer cliente aponta para a rede interna ([D-57](decisoes.md)) |

  Para aceitar um aviso de propósito: `MENSAGEIRO_CONFIG_WARNINGS_IGNORE=public_url`.

## Trocar a chave de criptografia

1. `MENSAGEIRO_ENCRYPTION_KEYS=<nova>,<antiga>` e reinicie.
2. `mensageiro reencrypt-secrets`.
3. Remova a antiga da variável e reinicie.

Chave perdida ou trocada por engano (`.env` perdido, volume recriado com o banco restaurado): as
entregas pendentes cifradas com ela viram `expired:undecryptable`, sem envio, e as outras
seguem ([D-63](decisoes.md)). O alerta crítico `undecryptable` avisa, e o worker registra no log,
na partida, se a amostra de pendentes não decifra. Para recuperar, ponha a chave antiga de volta
na lista (pode ficar depois da atual), reinicie e use `/retry` em cada chave de
`GET /v1/webhooks?situation=expired:undecryptable`.

## Alertas no celular

Defina `MENSAGEIRO_ALERT_WEBHOOK_URL` para receber notificações quando um alerta começa, se
repete (a cada 6h), piora além do que já foi avisado (aviso → crítico, na hora) ou se resolve.
O "resolvido" só sai depois de `ALERT_RESOLVE_SECONDS` (5 min) sem o alerta: um alerta que vai e
volta é o mesmo incidente, sem nova notificação ([D-66](decisoes.md)). Cada rodada manda no
máximo 10 notificações em até 15 s; o resto sai na seguinte. Com o banco fora por mais de
60 s, a notificação `database_unavailable` sai sem depender do banco ([D-60](decisoes.md)):

- `ALERT_WEBHOOK_FORMAT=text`: texto puro, por exemplo `https://ntfy.sh/<tópico-secreto>`;
- `slack`: `{"text": ...}` (Slack, Mattermost, Google Chat e Discord com `/slack`);
- `json`: corpo estruturado com o alerta completo.

A lista de alertas e os limiares estão em [observabilidade.md](observabilidade.md).

## Diagnóstico com IA e backtest

Com `MENSAGEIRO_ANALYSIS_LINK=true` ([D-74](decisoes.md)):

1. Painel → aba **Links compartilhados** → **Link de análise de hoje…** → **Copiar** (ou
   `mensageiro analysis-link` no servidor).
2. Cole o link numa IA que acesse a internet e pergunte. A página explica os dados, traz os
   endereços do resumo e dos eventos e sugere perguntas (saúde, destinos com falha, atraso,
   política de retentativa, volume).
3. Para comparar políticas ou versões, no seu computador:
   `python scripts/backtest.py <link> --dias 15 --salvar backtest-AAAA-MM-DD`. O relatório tem o
   retrato da janela, o contrafactual (o que outra política de retentativa teria feito, com as
   observações reais mais próximas no tempo) e a validação (a política atual precisa reproduzir o
   desfecho real; abaixo de 95% o script avisa e sai com código 2). Rode de novo sobre a pasta
   salva quando quiser, sem rede. Link vencido, serviço fora ou pasta incompleta: o script diz o
   que houve e sai com código 1.

O link muda à meia-noite UTC. Se vazou, **Trocar o link de hoje** no mesmo lugar: o anterior para
na hora. Quem abriu aparece na gaveta e na auditoria (`analysis_link_view`); mais IPs que
`ANALYSIS_LINK_MAX_IPS` no dia levantam o alerta `analysis_link_misuse`. Para desligar de vez,
`MENSAGEIRO_ANALYSIS_LINK=false` e reinicie.

Rodar antes e depois de um deploy dá uma linha de base para pegar regressão: compare o retrato
(falhas por classe, atraso p95, acerto na primeira tentativa) dos dois períodos.

## Runbook de produção (serve com SQLite)

Para um pedido específico, abra o detalhe: a primeira linha diz por que ele ainda não chegou.

| Sintoma | Onde olhar | O que fazer |
|---|---|---|
| Selo "crítico" com `worker_down` | Card Workers; `docker compose logs mensageiro` | Reinicie o serviço. Se o heartbeat parar de novo, procure `MemoryError`, disco cheio ou banco travado no log |
| `delivery_lag` ou vencidos aguardando crescendo | Indicadores; card Workers (em trânsito) | Destino lento ocupa vagas: veja **Destinos degradados** e o grupo `por destino`. Sem destino culpado, CPU ou disco do servidor |
| `destination_failing:<host>` | Grupo `por classe do último erro` com filtro do host | `http_5xx`/`timeout`: o destino está fora, espere ou fale com o cliente. `dns`/`tls`: domínio ou certificado do cliente. `http_4xx`: URL ou payload; avise o cliente pelo relatório de falhas |
| Entregas com `401` ou `403` | Filtro por código HTTP; resposta do destino no detalhe | Confirme com o cliente o nome e o valor do cabeçalho e cadastre na aba **Destinos**: as pendentes saem na hora. As que expiraram voltam com **Reenviar expirados**. Se a resposta é de um firewall, o cliente precisa liberar o IP do servidor |
| Cliente em manutenção | Aba **Destinos**, ou **Pausar destino…** com o host no filtro | **Pausar**, um ou vários: os pedidos esperam sem gastar prazo. Marque a data de retorno para não esquecer |
| `expired_recently` | Relatório de falhas (CSV, coluna `error_class`) | Avalie e use **Tentar agora** ou `/retry` se ainda fizer sentido |
| `backup_failed` com "espaço insuficiente" | `/data/backup` (inclusive `pre-migracao-*` e cópias manuais) | Só as automáticas são apagadas sozinhas: remova as outras que não precisa, ou aumente o volume |
| `disk_low` | `GET /v1/stats/summary` (`db_size_bytes`), `/data/backup` | Confira a retenção e as cópias antigas; o checkpoint do WAL roda na manutenção |
| `database_corrupt` | O alerta diz qual é o último backup bom | Pare o serviço e rode `mensageiro restore` (ver [Backup](#backup)) |
| `maintenance_failed` | O alerta diz qual passo falhou e o erro | Quase sempre disco cheio ou banco travado. Os outros passos seguem rodando |
| O serviço reiniciou sozinho | Aba **Auditoria**, ação `process_restart` | `travado`: procure `sem responder há` no log. `código -9`: falta de memória ou `kill` |
| `ip_banned` ou `auth_failures` | Aba **Bloqueios** | Token velho em alguma integração ou varredura. Remova o banimento só se for seu |
| `analysis_link_misuse` | Gaveta do link de análise (acessos de hoje) | IP desconhecido: **Trocar o link de hoje** |
| Worker morreu no meio de envios (`kill -9`, falta de memória) | Card Workers; pendentes com reserva | Nada a fazer: as reservas dele voltam em `TIMEOUT_SECONDS` + `LEASE_MARGIN_SECONDS` (40 s) e outro worker reenvia (pode repetir a entrega, com o mesmo `webhook-id`) |
| Banco travado (PUT respondendo `202`, spool crescendo) | `GET /v1/spool`; log `database is locked` | O spool segura a ingestão; quando o banco voltar ele drena. Persistindo, reinicie e confira o disco |

Antes de mexer em produção, tire uma cópia:
`docker compose exec mensageiro mensageiro backup /data/backup/manual.db`.

## Checklist do dia a dia (5 minutos)

1. Abra `/dashboard`: o selo do topo deve estar "saudável".
2. Se houver alerta `destination_failing:<host>`, o destino está fora. Quando voltar, use
   `POST /v1/bulk/retry?host=<host>` para não esperar o backoff.
3. `expired_recently` significa notificações que não chegaram em 7 dias. Avalie e use `/retry`
   se ainda fizer sentido. `client_failing:<user_id>` aponta um cliente com várias entregas
   falhando: o relatório de falhas dele traz o texto pronto para avisar.
4. Aba **Ignorados** com itens "aguardando": reenvios que chegaram depois de um estado
   terminal (ou conflitos do spool). Libere os falsos positivos e descarte o resto.
5. Um cliente desativou a integração ou trocou de URL: filtre por `user_id` ou prefixo de URL e
   use **Abortar pendentes** (ou **Exportar e assumir envio** para mandar por outro meio).
6. Atualizações: o Dependabot abre PRs (dependências Python toda semana; imagens e actions todo
   mês). Se o CI passar, faça merge. Para lançar, suba a versão e o `CHANGELOG.md` e use o botão
   *Run workflow* do workflow `release` ([release](release.md)). Se a issue "Varredura semanal"
   aparecer, há CVE com correção na imagem publicada.
7. Uma vez por mês, confira se a sincronização de `/data/backup` para fora do servidor está em
   dia.

## Atualização direta da 1.8 ou 1.9 para 1.10

1. Faça backup do banco, das chaves de criptografia e dos volumes persistentes. Confira que é
   possível restaurar. Reserve espaço e uma janela para a migração. A 0007 recria tabelas no
   SQLite ao partir da 1.8. A 0008 adiciona três colunas ao cadastro de aplicações.
2. Preserve os tokens de ambiente, a ordem das chaves e o diretório de spool. Se vier da 1.8,
   pode definir `MENSAGEIRO_DEFAULT_SOURCE=flaskhub` antes de executar a migração 0007.
   A variável só vale nessa criação inicial. Não há renomeação posterior pela API ou painel;
   alterar a variável depois não muda o identificador nem o nome salvos. Use a aplicação padrão.
3. Coordene a pausa e os reenvios da origem, drene o spool e atualize todos os processos juntos.
   Confira `/ready`, uma chave conhecida, entregas e links antes de habilitar outros publicadores.
   Para reverter o esquema, restaure o backup e concilie pedidos aceitos após a cópia.
4. Só depois, se desejar, faça a [troca gradual do token](integracao-flask.md). A atualização
   dispensa troca de credenciais. Tokens do painel precisam do banco para validar revogação.
   Mantenha o reenvio de 503 com a mesma chave e versão.

Em **Aplicações**, configure o aviso de silêncio apenas para origens com tráfego previsível.
Zero é o padrão. O relógio começa na ativação ou ao alterar o limite. A confirmação no banco
de um pedido válido, inclusive repetido, atualiza a atividade. Leitura, validação e sondas
internas não contam. Um pedido em spool só aparece ao consolidar, com o horário original.
Verifique a consolidação antes de concluir que o publicador parou.

Em `/v1/alerts`, tokens ativos avisam a sete dias do vencimento e ficam críticos a 24 horas.
Tokens vencidos usados nos últimos sete dias, ausência de credencial de publicação e uma
rotação sem uso após 24 h merecem revisão. O aviso de rotação exige evidência de uso do
token anterior do mesmo papel durante a sobreposição.

Em `/v1/spool`, observe `max_file_percent` (70/90%, maior arquivo incluindo WAL),
`no_progress_seconds` (120/300 s com o mesmo primeiro item) e `unreadable_files` (aviso
imediato, crítico após 60 s). A observação começa por processo. Com arquivo ilegível,
totais podem estar incompletos. Preserve os arquivos e investigue permissões, disco e banco.


## Espera e resultado incerto no painel

Consultas JSON têm prazo de 15 segundos. Se a atualização falhar, os dados anteriores e a
idade da última atualização completa permanecem visíveis. Atualize novamente após verificar
conectividade. Uma ação administrativa com comunicação interrompida pode ter sido concluída.
Confira o estado antes de repetir. Um token ou link gerado cuja resposta se perdeu pode exigir
nova emissão. O painel não repete automaticamente essas ações.
