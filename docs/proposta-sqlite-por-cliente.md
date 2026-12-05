# Proposta: bancos SQLite auxiliares por cliente

Status: **descartada** ([D-34](decisoes.md): um banco só). Mantida como registro da avaliação.
Original: avaliação, nada implementado. Pedido: quando o banco for SQLite e o PUT trouxer uma
chave de cliente (`user_key`), guardar os dados daquele cliente num arquivo próprio, para
segregar, fazer backup e exportar por cliente, e ter alertas de saúde (ex.: tamanho do banco). O
painel e a API receberiam a chave do cliente para escolher o banco.

## Resumo

| | Arquivo por cliente (fragmentação total) | Banco único + ferramentas por cliente (recomendado agora) |
|---|---|---|
| Segregação física | Sim | Lógica (coluna `user_id` indexada, filtros e tokens) |
| Backup de um cliente | Copiar um arquivo | `GET` de exportação gera um `.sqlite` do cliente |
| Apagar um cliente (LGPD) | Apagar um arquivo | `DELETE` por `user_id` numa transação |
| Saúde por cliente | Tamanho do arquivo | Linhas e bytes por `user_id` (consulta agrupada) |
| Escrita concorrente | Melhora: um lock de escrita por arquivo | Igual a hoje (um escritor) |
| Worker, resumo, alertas, relatório global | Varrem N arquivos | Uma consulta |
| Ações em lote por prefixo de URL | N transações, sem atomicidade | Uma transação |
| Migrations | N bancos para migrar e manter em sincronia | Uma |
| Esforço | Grande (núcleo da fila muda) | Pequeno (rotas e consultas novas) |

**Recomendação:** fazer primeiro o banco único com exportação, backup, exclusão e saúde por
cliente (fase 1). Isso cobre backup, exportação e alertas sem mexer no núcleo. Fazer a
fragmentação (fase 2) só para clientes que exijam isolamento físico por contrato ou que cresçam
a ponto de atrapalhar os outros, e mesmo assim como opção por cliente, não como padrão.

## O que muda com um arquivo por cliente

Hoje tudo parte de um banco: a reserva do worker (`claim`) escolhe as próximas entregas vencidas
de todas as chaves numa consulta indexada; resumo, grupos, alertas, `/metrics` e relatório de
falhas são consultas agregadas; ações em lote e "exportar e assumir" são uma transação; o líder
da manutenção usa uma linha de lock; o spool consolida num banco só; o Alembic migra um banco.

Com N arquivos:

1. **Worker.** Precisa saber quais clientes têm entrega vencida sem abrir os N arquivos a cada
   segundo. Exige um catálogo no banco principal (`tenant`, caminho, próxima entrega vencida) que
   cada escrita no arquivo do cliente atualiza. Sem transação entre os dois arquivos, o catálogo
   pode ficar atrasado: o worker precisa tolerar isso (varredura de reconciliação periódica).
   Também precisa de justiça entre clientes (rodízio), para um cliente com muitas pendências não
   atrasar os outros. Hoje o limite por host já faz parte disso.
2. **Visões globais.** Resumo, grupos, alertas e relatório viram "abrir N bancos e somar". O
   SQLite permite `ATTACH` de até 10 bancos por conexão (125 recompilando), então acima disso é
   laço em Python. Com dezenas de clientes é aceitável; com milhares, o painel e o `/metrics`
   ficam lentos e precisam de cache ou de agregados no catálogo.
3. **Conexões e arquivos abertos.** Um engine por arquivo, com WAL (3 arquivos por banco). Precisa
   de um cache LRU de engines e de limite de descritores.
4. **Migrations.** Cada arquivo tem a sua versão. Migrar na partida todos os N (lento e
   arriscado) ou ao abrir cada um (um cliente pode ficar com esquema velho até ser tocado). O
   `/ready` e o teste `test_schema_matches_migrations` passam a valer por arquivo.
5. **Atomicidade.** Abortar ou exportar por prefixo de URL atravessa clientes: deixa de ser uma
   transação. Uma falha no meio deixa parte feita (aceitável se auditado por cliente, mas é uma
   mudança de D-16/D-17).
6. **Spool.** Continua um só; cada entrada já carregaria a `user_key` e a consolidação escolheria o
   arquivo. Sem grande problema.
7. **Segurança.** A `user_key` vira parte de um caminho de arquivo: tem de ser validada de forma
   estrita (ou trocada por um hash) para não permitir `../`. Um token por cliente, se vier, é
   outra decisão (hoje D-27: sem modelo de usuários).
8. **Backup contínuo.** Litestream ou cópia com `VACUUM INTO` passam a ser N fluxos; o backup do
   banco único (D-22) deixa de bastar.
9. **PostgreSQL.** Não se aplica. O equivalente seria um schema por cliente (mesmos problemas de
   migrations e visões globais) ou continuar com a coluna `user_id` e, se preciso, Row Level
   Security. No PostgreSQL a recomendação é continuar com a coluna.

`user_key` ou `user_id`? Hoje o `user_id` já é o eixo de filtros, lotes, relatórios e da chave
recomendada (D-02). Uma `user_key` separada só faz sentido se um "cliente do banco" agrupar vários
`user_id`. Caso contrário, use o próprio `user_id`.

## Fase 1: banco único com ferramentas por cliente (próximo PR sugerido)

- `GET /v1/tenants/{user_id}/export?format=sqlite|ndjson`: gera um arquivo SQLite (mesmo esquema)
  ou NDJSON só com as linhas do cliente (webhooks, revisões, tentativas, labels, ignorados e
  auditoria que o cite). Backup e entrega ao cliente. Secrets só com `include_secret=true` e
  auditado (D-17). Token completo (D-28).
- `DELETE /v1/tenants/{user_id}?dry_run=true`: apaga tudo do cliente numa transação, auditado e
  com confirmação (pedido de exclusão de dados).
- `GET /v1/stats/tenants?sort=bytes`: por `user_id`, linhas, pendentes, falhando, ignorados,
  bytes estimados (`SUM(length(payload))` mais tentativas) e crescimento em 24h.
- Alertas: `tenant_size` (um cliente acima de `ALERT_TENANT_BYTES` ou de X% do banco),
  `tenant_growth` (crescimento fora do padrão), e no banco todo, além do `db_size` que já existe:
  espaço livre no volume, tamanho do WAL, `PRAGMA quick_check` periódico e páginas livres
  (fragmentação). Métricas: `mensageiro_tenant_bytes{user_id}` só para os N maiores (para não
  explodir cardinalidade no Prometheus), `mensageiro_disk_free_bytes`, `mensageiro_wal_bytes`.
- Painel: aba "Clientes" com a tabela acima e os botões "Exportar" e "Apagar…".

Custo: rotas e consultas novas, sem migration obrigatória (talvez um índice em
`attempts(user_id)` se a estimativa de bytes for lenta; medir antes). Resolve backup, exportação,
exclusão e saúde por cliente.

## Fase 2 (opcional): clientes dedicados

Só se aparecer a necessidade de isolamento físico. Desenho mínimo:

- `MENSAGEIRO_DEDICATED_TENANTS=42,77`: só esses `user_id` vão para `data/tenants/<hash>.db`; o
  resto segue no banco principal. Sem cliente dedicado, nada muda.
- Catálogo `tenants` no banco principal: `user_id`, arquivo, versão do esquema, próxima entrega
  vencida, tamanho, último backup.
- Worker: reserva no banco principal e, em rodízio, nos dedicados com entrega vencida segundo o
  catálogo; reconciliação a cada minuto.
- Visões globais somam o principal e os dedicados (com cache de alguns segundos).
- Mover um cliente para dedicado (e de volta) por comando da CLI, com o serviço em manutenção
  para aquele cliente.
- Precisaria de decisões novas substituindo partes de D-16, D-17 e D-22.

Esforço estimado: o maior do projeto até aqui. Mexe no worker, no spool, nas estatísticas, nos
alertas, nas migrations e nos testes (que rodariam também no modo dedicado).
