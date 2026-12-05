# Benchmarks

Números **medidos**, não estimados. Nada aqui é promessa de capacidade em outro hardware: rode
o mesmo benchmark na sua máquina antes de dimensionar.

## Como reproduzir

```bash
uv sync
uv run python -m bench.run --backend sqlite --profile full --out sqlite.json
uv run python -m bench.run --backend postgres --profile full --out pg.json \
    --pg-url postgresql+psycopg://usuario:senha@127.0.0.1/banco_descartavel
uv run python -m bench.run --backend postgres --profile full --topology split \
    --api-workers 3 --workers 2 --out pg-split.json
uv run python -m bench.report sqlite.json pg.json pg-split.json
```

O benchmark sobe o **serviço real** (subprocesso `mensageiro`), um **destinatário controlado**
(`bench/receiver.py`: rotas rápida, lenta, com erro 500 e que trava) e um **gerador de carga**
(`bench/rawhttp.py`, cliente HTTP/1.1 mínimo com keep-alive), tudo em loopback. Cada cenário
começa com banco e spool limpos. Limites de segurança: só aceita alvos em `127.0.0.1`, o
PostgreSQL precisa ser local e descartável (o schema é recriado), cada cenário tem teto de
requisições e de duração, e o benchmark aborta se a porta da API estiver ocupada.

Perfis: `smoke` (rápido, usado no CI e por PR) e `full` (10× maior, usado aqui).

## O que cada cenário mede

| Cenário | O que faz | O que observar |
|---|---|---|
| `ingest_new_keys` | PUTs em chaves novas (64 clientes simultâneos), com o worker entregando ao mesmo tempo | PUT/s, latência do PUT, tempo do envio do PUT até a chegada ao destino |
| `overwrite_same_keys` | Muitas versões das mesmas 100 chaves, com `source_version` crescente | Revisões criadas × envios feitos (estados intermediários descartados), todas as chaves no estado final |
| `delivery_fast_receiver` | Backlog pronto, worker sobe e drena | Entregas/s do serviço (destino responde em ~1 ms) |
| `slow_receiver_isolation` | Destino lento (2 s por resposta) + destino rápido ao mesmo tempo | Os rápidos não esperam os lentos (limite por destino) |
| `errors_and_timeouts` | 1000 chaves falhando (500 e timeout) por 60 s; no meio, tráfego saudável para **outro destino** | Tentativas no período, atraso do tráfego saudável, alertas disparados |
| `outage_and_recovery` | Destino fora do ar, depois volta; `POST /v1/bulk/retry` | Tempo para drenar após a volta |
| `prune_during_load` | Ingestão com retenção de segundos e manutenção a cada 1 s | Vazão durante a limpeza, linhas restantes, tamanho do banco |
| `restart_during_processing` | `kill -9` no serviço com entregas em trânsito | Tempo até drenar tudo, entregas repetidas (mesmo `webhook-id`) |
| `burst_flaskhub` | Caso FlaskHub: 1.000 PUTs de uma vez (256 conexões) em chaves novas, depois a mesma rajada com versão nova (pausar por tribunal), e 5 chamadas de lote com 500 itens | Latência do PUT em rajada (p99), duração do lote, nenhum pedido recusado |
| `database_locked_during_ingest` | O banco principal fica **travado** por outra conexão (SQLite `BEGIN EXCLUSIVE`, PostgreSQL `LOCK TABLE`) no meio da ingestão | Nenhum pedido recusado, latência máxima do PUT, tempo para consolidar o spool e entregar tudo |

### Separando os limites do serviço dos limites do destino e da rede

- O destinatário do benchmark responde em ~1 ms e usa ~2–3% de CPU: os números de entrega são
  do serviço, não do destino. Em produção, **a latência do destino domina**: com
  `CONCURRENCY=32` e um destino que responde em 200 ms, o teto é ~160 entregas/s por worker,
  qualquer que seja o banco. Aumente `CONCURRENCY` (e `PER_HOST_CONCURRENCY`) ou o número de
  workers para destinos lentos.
- O gerador de carga usa ~4% de CPU (cliente HTTP mínimo); não é o gargalo.
- Tudo roda na **mesma máquina de 4 vCPU**: serviço, PostgreSQL, gerador e destinatário
  disputam os mesmos núcleos. Em hardware dedicado, com o banco em outra máquina, os números
  tendem a ser maiores; em discos de rede, a latência de commit do banco pode reduzi-los.
- Rede real (TLS, Cloudflare, Caddy) acrescenta latência por requisição, não muda o custo do
  serviço por requisição.

## Resultados (perfil `full`)

Medido em 2026-12-05 neste repositório (os commits da tabela de ambiente diferem só em arquivos de
benchmark e resultados: o código do serviço é o mesmo nas três execuções). Configuração do serviço: `CONCURRENCY=64`,
`PER_HOST_CONCURRENCY=32`, `POLL_INTERVAL=0.2`, `DB_POOL_SIZE=20`. A topologia `split` roda 3
processos de API e 2 workers separados, contra o mesmo PostgreSQL.

### Ambiente

| | sqlite (serve) | postgres (serve) | postgres (split) |
|---|---|---|---|
| date | 2026-12-05T05:34:32Z | 2026-12-05T05:49:49Z | 2026-12-05T05:58:18Z |
| commit | 5d2a97e | 1854db8 | 4985f21 |
| cpu_model | Intel(R) Xeon(R) Processor @ 2.30GHz | Intel(R) Xeon(R) Processor @ 2.30GHz | Intel(R) Xeon(R) Processor @ 2.30GHz |
| cpu_count | 4 | 4 | 4 |
| memory_gib | 15.7 | 15.7 | 15.7 |
| platform | Linux-6.18.44-fc-v1252-x86_64-with-glibc2.39 | Linux-6.18.44-fc-v1252-x86_64-with-glibc2.39 | Linux-6.18.44-fc-v1252-x86_64-with-glibc2.39 |
| python | 3.13.18 | 3.13.18 | 3.13.18 |
| sqlite | 3.53.1 | 3.53.1 | 3.53.1 |
| postgres | — | 16.15 (Ubuntu 16.15-0ubuntu0.24.04.1) | 16.15 (Ubuntu 16.15-0ubuntu0.24.04.1) |
| configuração | serve (API + worker num processo) | serve (API + worker num processo) | api com 3 processos + 2 workers |
| perfil | full | full | full |

### Resultados

| Cenário | sqlite (serve) | postgres (serve) | postgres (split) |
|---|---|---|---|
| Ingestão, chaves novas: PUT/s | 256 | 262 | 562 |
| Ingestão: latência PUT p50/p95/p99 (ms) | 255 / 297 / 325 | 240 / 305 / 343 | 74.4 / 328 / 449 |
| Ingestão: do envio do PUT à entrega p50/p95/p99 (ms) | 199 / 237 / 261 | 65,786 / 66,583 / 66,670 | 5,579 / 10,906 / 11,134 |
| Ingestão: CPU média · RSS máx | 100% · 112 MiB | 112% · 137 MiB | 213% · 635 MiB |
| Ingestão: crescimento do banco | 39.5 MiB | 33.8 MiB | 44.9 MiB |
| Sobrescrita, mesmas chaves: PUT/s | 217 | 170 | 471 |
| Sobrescrita: revisões criadas → envios feitos | 20000 → 20000 | 20000 → 2020 | 20000 → 5068 |
| Sobrescrita: chaves no estado final entregue | 100/100 | 100/100 | 100/100 |
| Sobrescrita: 409 (atualizações atrasadas) | 0 | 0 | 0 |
| Destinatário rápido: entregas/s (drenando backlog) | 387 | 320 | 471 |
| Destinatário rápido: CPU média · RSS máx | 105% · 111 MiB | 112% · 134 MiB | 146% · 627 MiB |
| Destinatário lento: rápidos entregues em (s) | 11.0 | 20.7 | 7.39 |
| Destinatário lento: atraso dos rápidos p50/p95/p99 (ms) | 3,457 / 4,132 / 4,197 | 10,205 / 10,735 / 10,796 | 1,628 / 2,870 / 3,001 |
| Destinatário lento: drenagem total / esperada (s) | 40.0 / 50.0 | 32.1 / 50.0 | 19.0 / 50.0 |
| 500 + timeout: tentativas no período | 5003 em 60 s | 4487 em 60 s | 8802 em 60 s |
| 500 + timeout: atraso do tráfego saudável (outro destino) p95 (ms) | 1,979 | 2,196 | 317 |
| 500 + timeout: pendentes ao final (esperado = falhando) | 1000 / 1000 | 1000 / 1000 | 1000 / 1000 |
| Indisponibilidade: drenar após recuperação (s) | 12.4 | 17.1 | 12.8 |
| Indisponibilidade: entregas/s na recuperação | 404 | 293 | 392 |
| Prune durante carga: PUT/s | 232 | 273 | 445 |
| Prune durante carga: latência PUT p95 (ms) | 338 | 293 | 335 |
| Prune durante carga: banco pico → final | 12.7 → 7.81 MiB | 52.9 → 52.9 MiB | 58.5 → 51.3 MiB |
| Prune durante carga: linhas restantes | 0 | 0 | 0 |
| Banco travado: pedidos aceitos / recusados | 20000 / 0 | 20000 / 0 | 20000 / 0 |
| Banco travado: aceitos pelo spool (202) | 19770 | 19769 | 19750 |
| Banco travado: latência PUT p99 / máx (ms) | 260 / 742 | 290 / 1,046 | 150 / 819 |
| Banco travado: spool consolidado após destravar (s) | 26.1 | 96.2 | 18.3 |
| Banco travado: tudo entregue após destravar (s) | 57.0 | 98.5 | 54.7 |
| Reinício (kill -9): em trânsito no kill | 64 | 95 | 128 |
| Reinício: tempo até drenar tudo (s) | 27.4 | 29.4 | 16.0 |
| Reinício: mensagens entregues em duplicidade | 31 | 32 | 64 |

## Rajadas

Medido em 2026-12-05 nesta máquina (4 vCPU compartilhada), serviço em `serve`, worker entregando
ao mesmo tempo para um destino de ~1 ms, corpo no formato do FlaskHub (~600 bytes, com
`sensitive_paths`). "Antes" é a `main` com a rota de PUT síncrona (pool de 8 threads); "depois" é
a rota `async` com commit em grupo ([D-35](decisoes.md)). Script de medição: cliente HTTP mínimo
de `bench/rawhttp.py`, cada conexão mandando em sequência.

**SQLite**

| Carga | antes p50 | antes p99 | depois p50 | depois p99 |
|---|---:|---:|---:|---:|
| 300 PUTs, 1 por vez | 8,6 ms | 48 ms | 8,0 ms | 34 ms |
| 2.000 PUTs, 8 conexões | 40 ms | 73 ms | 39 ms | 87 ms |
| 500 PUTs de uma vez, 64 conexões | 296 ms | 411 ms | 92 ms | 158 ms |
| 1.000 PUTs de uma vez, 256 conexões | 1.171 ms | 1.584 ms | 253 ms | 446 ms |
| 1.000 PUTs sobrescrevendo, 256 conexões | 1.231 ms | 1.552 ms | 281 ms | 380 ms |
| lote de 500 itens (1 chamada) | — | — | 291 ms | 365 ms |

**PostgreSQL** (mesma máquina, 4 escritores)

| Carga | antes p50 | antes p99 | depois p50 | depois p99 |
|---|---:|---:|---:|---:|
| 300 PUTs, 1 por vez | 14,8 ms | 41 ms | 14,1 ms | 35 ms |
| 2.000 PUTs, 8 conexões | 69 ms | 135 ms | 69 ms | 148 ms |
| 500 PUTs de uma vez, 64 conexões | 372 ms | 984 ms | 343 ms | 620 ms |
| 1.000 PUTs de uma vez, 256 conexões | 1.559 ms | 3.190 ms | 1.428 ms | 1.766 ms |
| 1.000 PUTs sobrescrevendo, 256 conexões | 1.961 ms | 2.845 ms | 2.018 ms | 3.229 ms |
| lote de 500 itens (1 chamada) | — | — | 3.140 ms | 3.569 ms |

Leitura:

- **SQLite: rajadas 3 a 4 vezes mais rápidas.** Antes, cada PUT era uma transação e as threads
  faziam fila pelo lock de escrita. Agora a rajada vira poucas transações.
- **Carga contínua com poucos clientes: igual.** Ali o limite é o worker, que entrega no mesmo
  processo (GIL). Sem o worker (modo `api`), o mesmo teste dá p50 de 2,3 ms (1 por vez) e 9 ms
  (8 conexões). Separar API e worker em processos com SQLite **piora** o p99 (disputa do lock do
  arquivo entre processos): 500 de uma vez com p99 de 803 ms. Com SQLite, fique em `serve`.
- **PostgreSQL em `serve`: ganho pequeno.** O custo ali é CPU de driver no mesmo processo; a
  diferença na sobrescrita está dentro do ruído desta máquina. Para volume alto, `split`.
- Para o FlaskHub (1 a 3 PUTs/s em média, rajadas de centenas ao pausar um tribunal), a rota de
  lote com SQLite resolve uma transição em massa em ~0,3 s por 500 pedidos.

O cenário `burst_flaskhub` do benchmark mede isso em todo PR (base × PR, D-24).

## Limites publicados

Valores sustentados medidos acima, arredondados para baixo, **nesta máquina de 4 vCPU
compartilhada**, com destino de ~1 ms. Use como ordem de grandeza e meça no seu hardware.

| Topologia | Ingestão sustentada | Entregas sustentadas | Do PUT à entrega (p95) com ingestão contínua | Indicada para |
|---|---:|---:|---:|---|
| SQLite, `serve` (1 processo) | ~250 PUT/s | ~380/s | ~250 ms | Padrão. Um servidor, até alguns milhões de envios por dia |
| PostgreSQL, `serve` (1 processo) | ~250 PUT/s | ~300/s | **minutos** sob ingestão contínua no limite (ver abaixo) | Só se o banco já existe e a carga é bem abaixo do limite |
| PostgreSQL, `split` (3 APIs + 2 workers) | ~550 PUT/s | ~470/s | ~11 s com 562 PUT/s: a ingestão passou da capacidade de entrega e formou fila | Carga alta ou necessidade de escalar API e worker separadamente |

Em todas as topologias, com o banco principal travado por 10 s no meio de 20.000 PUTs, **nenhum
pedido foi recusado**: ~19.800 foram aceitos pelo spool local (`202`) e todos foram entregues
depois, sem duplicidade.

## Interpretação e ressalvas

- **`serve` com PostgreSQL acumula atraso sob ingestão contínua no limite.** API e worker
  dividem um processo Python (um núcleo efetivo por causa do GIL). Com SQLite, o worker
  reserva e confirma em lote local muito barato e acompanha a ingestão; com PostgreSQL, cada
  ida ao banco custa mais CPU de driver e o worker fica para trás enquanto a API recebe a
  ~260 PUT/s: no teste, a última versão chegou ao destino ~66 s depois do PUT. Nada se perde e
  a sobrescrita até ajuda (20.000 revisões viraram 2.020 envios, todas as chaves no estado
  final), mas o atraso é real. Com PostgreSQL, use a topologia `split` (`mensageiro api` +
  `mensageiro worker`, ver `deploy/compose.postgres.yml`), que separa os processos.
- **Spool após o banco voltar.** O tempo para consolidar ~19.800 pedidos do spool foi de
  ~26 s em SQLite, ~96 s em PostgreSQL `serve` e ~18 s em `split` (vários spools
  consolidados em paralelo, um por processo de API). Durante a consolidação, novos PUTs da mesma
  chave continuam na ordem certa (vão para o spool enquanto houver pendências).
- **Isolamento entre destinos é parcial.** Um destino lento ou falhando não bloqueia os outros
  (cada destino tem seu limite de envios simultâneos), mas a reserva é feita por ordem de
  vencimento: com centenas de chaves vencidas num destino ruim, o tráfego para um destino
  saudável esperou ~2 s (p95) no cenário de erros em `serve` (0,3 s em `split`) e 3–10 s no
  cenário de destino lento em `serve` (~3 s em `split`). Para a maioria dos usos (um ou poucos destinos) isso
  não aparece; está registrado como débito técnico.
- **Repetição após `kill -9`.** As entregas em trânsito no momento da queda são reenviadas com o
  mesmo `webhook-id` (30 a 64 de 2.000 no teste, conforme quantas estavam em trânsito). É a garantia "pelo menos uma vez": o receptor
  deduplica por `webhook-id`.
- **Arquivo do PostgreSQL não encolhe após o prune.** As linhas são removidas (0 restantes),
  mas o espaço volta para reuso do próprio PostgreSQL, não para o disco (comportamento normal do
  `VACUUM` sem `FULL`). No SQLite, o `incremental_vacuum` devolve o espaço.
- **Máquina compartilhada.** Serviço, PostgreSQL, gerador e destinatário disputam 4 vCPU; a
  mesma execução varia ~10–20% entre rodadas. Diferenças pequenas entre colunas não são
  significativas.
- **Runner do GitHub.** O perfil `smoke` roda em cada PR (base × PR no mesmo runner) e o
  resultado vai para o comentário do PR e, após o merge, para o branch `metrics`. Os runners
  variam de hardware (EPYC 7763 a Xeon 6975P-C, ~45% de diferença em PUT/s); por isso o baseline
  do release (`bench/baseline-ci.json`) usa a máquina mais lenta observada e tolera 50%.
