# Decisões

Registro curto do que já foi decidido e por quê. Antes de mudar um comportamento listado
aqui, leia o item: se a mudança contraria uma decisão, ela precisa de um item novo que a
substitua (não edite o antigo em silêncio). Cada item tem um número estável para ser citado em
PRs e issues.

Formato: **decisão**, motivo, e o que ela implica.

## Contrato e semântica

**D-01. A chave é a identidade do pedido; a versão mais recente vence.**
Uma linha por chave. Conteúdo novo substitui o pendente; estados intermediários ainda não
enviados são descartados de propósito. Motivo: o cliente quer o estado atual, não o histórico.
Implica: não existe fila de eventos por chave; quem precisa de todos os eventos deve usar chaves
diferentes.

**D-02. Chave recomendada: `{user_id}:{order_id}`, com `user_id` também no campo próprio.**
A API de origem conhece os dois. O campo `user_id` é indexado e é o eixo de filtros, grupos,
ações em lote e relatórios; a chave continua sendo um texto livre (`[A-Za-z0-9._:-]`). Se um
pedido tiver mais de um tipo de webhook independente, acrescente um sufixo (`42:123:pagamento`).

**D-03. A resposta 2xx confirma persistência, não entrega.**
`200`/`201` depois do commit no banco; `202` depois do `fsync` no spool local. Implica: a origem
pode esquecer o pedido assim que receber 2xx.

**D-04. Nunca recusar um pedido válido por causa do banco.**
Lock ou banco fora do ar: o PUT vai para um SQLite auxiliar local e é consolidado depois, em
ordem. `503` só quando banco e spool falham juntos (ex.: disco cheio). Validação (`400`/`422`)
e regra de versão (`409`) nunca vão para o spool.

**D-05. `source_version` impede regressão.**
Maior: aceita. Igual com mesmo conteúdo: repetição. Igual com conteúdo diferente ou menor:
`409` síncrono. No spool o conflito só aparece na consolidação e vira pedido ignorado (D-12).
*Empate (igual com conteúdo diferente) pode ser resolvido pelo serviço: D-46.*

**D-06. Pelo menos uma vez, deduplicado pelo receptor.**
Uma chamada HTTP iniciada não pode ser desfeita, e uma queda do worker pode repetir uma entrega
com o mesmo `webhook-id`. O receptor deduplica por `webhook-id` e ignora `source_version` menor.
*Complementada por D-47: a mesma chave não tem dois envios em voo ao mesmo tempo.*

**D-07. Sucesso só com os códigos configurados (padrão: só `200`). Redirecionamento não é
seguido.** *Causa explícita no erro da tentativa: D-40.*

**D-08. Depois da confirmação do destino, a responsabilidade acabou.**
Entrega confirmada não é reenviada automaticamente. Reenviar é sempre explícito (`/replay`,
D-15).

**D-09. Prazo de entrega por revisão (padrão 7 dias), sem pausa automática por falhas.**
Uma pendente só sai de `pending` por entrega, cancelamento/abort/exportação ou prazo. Nunca é
apagada por idade enquanto pendente.

## Estado terminal e pedidos ignorados

**D-10. `"terminal": true` fecha a chave.**
Depois que um PUT terminal é aceito (pendente ou já entregue), PUTs com conteúdo diferente para
a mesma chave são **ignorados**, mesmo com `source_version` maior ou menor. Motivo: a origem
pode reenviar um estado antigo que falhou do lado dela (ex.: "falha no pagamento" depois de
"pago"), e isso não tem mais valor. Repetir o próprio estado terminal é repetição sem efeito;
repetir o mesmo conteúdo com `terminal: true` marca a chave como terminal sem nova revisão.
*Complementada por D-39 (complemento do mesmo estado final).*

**D-11. Ignorar nunca é silencioso.**
A resposta é `200` com `status: "ignored"`, `ignored: true`, `reason` e `ignored_id` (a origem
não deve tentar de novo). O pedido completo fica em `ignored_requests` com o motivo; a mesma
repetição só incrementa `repeat_count`. Aparece no painel (aba Ignorados), em
`GET /v1/ignored`, no resumo e no relatório de falhas.

**D-12. Conflitos e obsoletos do spool também viram ignorados, no banco principal.**
Motivos `spool_conflict` (versão antiga) e `spool_stale` (sem versão e mais antigo que a revisão
atual). Ficam visíveis para todas as réplicas e disparam o alerta `spool_ignored`. Substitui o
registro local de rejeitados por contêiner (a tabela local continua só como rede de segurança).

**D-13. Falso positivo se resolve liberando.**
`POST /v1/ignored/{id}/release` aplica o pedido guardado como nova revisão, passando por cima do
fechamento terminal e da regra de `source_version`, **sem regredir** a versão da chave. A chave
passa a ter o `terminal` do pedido liberado. `dismiss` marca como revisado. Ambos são auditados.

**D-14. `409` síncrono não é gravado como ignorado.**
Quem enviou recebeu a resposta e pode corrigir. Só o que a origem não teve como saber (spool,
terminal) é guardado. É contado na métrica `mensageiro_puts_total{result="conflict"}`.

## Operação administrativa

**D-15. Reativar e reenviar enquanto o payload existir.**
`/retry` reabre `expired` e `cancelled` (inclusive abortados e exportados) com o mesmo
`message_id`, para o receptor deduplicar se já tiver recebido. `/replay` reenvia um `delivered`
com `message_id` novo e `x-mensageiro-replay-of-revision`. Depois da retenção (payload removido)
é preciso um PUT novo.

**D-16. Ações em lote exigem filtro.**
`/v1/bulk/abort` e `/v1/export/handoff` recusam a chamada sem nenhum filtro, a menos que venha
`all=true`. Abortar tem `dry_run=true` para contar antes. Abortado vira `cancelled` com
`finish_reason=aborted`; um PUT novo reabre a chave como em qualquer cancelamento.

**D-17. Exportar não muda nada; "exportar e assumir" transfere a responsabilidade.**
`GET /v1/export` devolve requisições prontas (URL, corpo, cabeçalhos Standard Webhooks assinados
no momento da exportação). `POST /v1/export/handoff` faz o mesmo e, na mesma transação, marca as
exportadas como `cancelled`/`exported`, para não haver envio duplo. O secret só sai com
`include_secret=true` (auditado). Cabeçalhos assinados valem pela tolerância do receptor
(normalmente 5 min); para envio mais tarde, use o secret e reassine.

**D-18. Toda ação administrativa vinda da API é auditada.**
Retry, replay, cancelamento, retry/abort em lote, exportação com secret ou com transferência,
liberar/descartar ignorado. Quem = impressão digital do token (`token:` + 10 hex do SHA-256),
nunca o token. Retenção própria (D-20).

## Retenção e prestação de contas

**D-19. Retenção do detalhe por desfecho, configurável.**
Entregues: 7 dias (`RETENTION_DELIVERED_SECONDS`). Expirados, cancelados, abortados e
exportados: 15 dias (`RETENTION_FAILED_SECONDS`). Ignorados: 15 dias contados da última
repetição (`RETENTION_IGNORED_SECONDS`). Depois disso a chave é compactada: some payload,
tentativas, labels e histórico; ficam chave, `user_id`, status, versão e hash até a janela de
deduplicação (30 dias). A janela precisa ser maior ou igual às retenções (validado na partida).

**D-20. Auditoria por 90 dias** (`AUDIT_RETENTION_SECONDS`).

**D-21. API primeiro.**
Tudo que o painel mostra ou faz existe como endpoint JSON documentado. Monitoramento externo e
automações (ex.: n8n toda segunda pedindo `/v1/reports/failures` e mandando e-mail a cada
cliente) não dependem do painel. O serviço não envia e-mail nem guarda contatos de clientes.

## Arquitetura e manutenção

**D-22. Python + FastAPI, SQLite por padrão, PostgreSQL para crescer; sem Redis nem broker.**
A mesma suíte de testes roda nos dois bancos. SQLite: uma instância, volume local.

**D-23. Mudança de esquema só por migration Alembic nova**, nunca editando uma existente;
`test_schema_matches_migrations` garante que `schema.py` e migrations batem.

**D-24. Cada PR mede desempenho (base × PR no mesmo runner) e segurança**, e falha em regressão
grosseira (>50%), invariante quebrada ou achado de segurança novo. A `main` guarda o histórico no
branch `metrics`. A parte de desempenho foi substituída por D-43.

**D-25. Prints do painel são gerados por automação**, nunca à mão: `scripts/screenshots.py`
com dados de `scripts/demo_seed.py`; publicados no GitHub Pages a cada merge e anexados como
artefato em PRs que mexem no painel.

**D-26. O painel é um único HTML sem build nem dependências externas** (CSP `default-src
'self'`). O token fica no `localStorage` do navegador.

**D-27. Sem modelo de usuários no serviço.** Acesso por tokens de API (vários, para rotação).
Uma segunda barreira para o painel fica na borda (ex.: Cloudflare Access).

## Acesso, auditoria e saídas (PR dos quick wins)

**D-28. Dois papéis de token: completo e só leitura.**
`MENSAGEIRO_API_TOKENS` faz tudo. `MENSAGEIRO_API_READONLY_TOKENS` só consulta: listagens,
detalhes (inclusive payload), resumo, grupos, alertas, ignorados, auditoria, relatório de falhas,
CSV e `/metrics`. Recebe `403` em PUT, ações (retry, replay, cancelamento, lotes, liberar e
descartar ignorados), exportação (mesmo sem secret: os cabeçalhos saem assinados e valeriam
como entrega) e secrets. Um token não pode estar nas duas listas (validado na partida).
`GET /v1/whoami` diz o papel; o painel esconde as ações quando é só leitura. Complementa D-27:
continua sem modelo de usuários.

**D-29. A CLI também é auditada, com `actor = "cli"`.** `maintenance` e `reencrypt-secrets`
entram em `audit_log` com o resumo do que fizeram. Amplia D-18 (que cobria só a API). `migrate`
não é auditado: muda o esquema, não os dados, e já aparece em `/ready` e nos logs.

**D-30. Liberar e descartar ignorados em lote seguem D-16.**
`POST /v1/ignored/release` e `/v1/ignored/dismiss` exigem filtro (`user_id`, `reason`,
`key_prefix`, `since`/`until`) ou `all=true`; `status` sozinho não conta como filtro. Só
alcançam os que aguardam revisão, têm `dry_run=true`, rodam numa transação e entram na auditoria
como uma ação com a contagem. Liberam do mais antigo para o mais novo: se uma chave tem vários
pedidos ignorados, o mais recente é o último aplicado (D-01).

**D-31. Estado do painel no fragmento da URL** (`#tab=...&user=...`): links salvos e
compartilháveis, sem mandar filtros ao servidor nem a logs de acesso. O token nunca vai para a URL.
Mantém D-26 (sem build, sem dependências).

**D-32. CSV para planilhas, JSON para integrações.** `format=csv` em `/v1/webhooks`,
`/v1/ignored`, `/v1/audit` e `/v1/reports/failures` (uma linha por item): UTF-8 com BOM, instantes
(`*_at`) em ISO 8601 UTC, objetos em JSON na célula, separador `,` ou `;` e prefixo `'` em textos
que começam com `= + - @` (injeção de fórmula). Até 5.000 linhas por página, com `x-next-cursor`.

**D-33. O relatório de falhas traz um texto pronto por cliente** (`summary_text`, pt-BR, fuso
`tz_offset_minutes`, padrão -180). O texto não inclui payload, secret, URL nem detalhes internos
(motivo técnico do ignorado vira frase), e lista até 20 itens. Quem envia é o processo externo
(D-21).

## Caso de uso FlaskHub: ingestão, lote e dados sensíveis (issue #10)

**D-34. Um banco só.** Não haverá SQLite auxiliar por cliente: a segregação é lógica (`user_id`
indexado, filtros, tokens). A avaliação fica em
[`proposta-sqlite-por-cliente.md`](proposta-sqlite-por-cliente.md), marcada como descartada.
Exportação, exclusão e saúde por cliente, se vierem, são consultas no banco único.

**D-35. PUT em rota `async`, com commit em grupo.** `PUT /v1/webhooks/{key}` e o lote validam no
laço de eventos e entregam o trabalho de banco a um escritor dedicado (thread própria, fora do
pool das rotas de leitura). O escritor aplica numa transação tudo o que chegou enquanto a anterior
gravava (`INGEST_BATCH_MAX`, padrão 128). Sem disputa o lote tem um item, sem espera artificial;
em rajada, N PUTs viram poucas transações em vez de N threads disputando o lock de escrita. A
semântica por item não muda (409/400 só no item; banco fora: o lote vai para o spool, em ordem e
num `fsync`). Escritores por processo: 1 no SQLite, 4 no PostgreSQL (`INGEST_WRITERS`), com as
chaves de cada lote ordenadas para não haver deadlock. Medido (SQLite, `serve`, 4 vCPU): rajada
de 1.000 PUTs com 256 conexões passou de p99 1,58 s para 0,45 s; ingestão contínua com 8 a 32
clientes ficou igual (o limite ali é o worker no mesmo processo). As rotas de leitura continuam
síncronas no pool de threads: fazem consultas bloqueantes e não estão no caminho do PUT. A
autenticação virou `async` (sem ida ao pool só para comparar tokens). No SQLite, o lock de escrita do processo é
justo (FIFO): sem isso, o escritor emendando lotes passava na frente do worker durante uma rajada
e as entregas atrasavam (o gate de desempenho do PR pegou: do PUT à entrega p95 de 91 ms para
1,4 s).

**D-36. Campos protegidos do payload (`sensitive_paths`).** O PUT pode marcar caminhos do payload
(`"verify_code"`, `"data.signer_adv_cpf"`). O banco guarda o payload com esses valores trocados
por `***` e os valores reais cifrados à parte (mesmas chaves dos secrets, recifrados por
`reencrypt-secrets`); o spool local também. Detalhe, listas, CSV, painel, ignorados e relatório
mostram só a máscara, para qualquer token; a entrega e a exportação (D-17) remontam o payload
original, byte a byte. Omitido no PUT: a chave mantém os caminhos que já tinha; lista vazia
desliga. Mudar só a lista não cria revisão nem reenvia. O `content_hash` deixou de sair na API
(com o resto do payload à vista, permitiria adivinhar um CPF por força bruta). Complementa D-28.

**D-37. Ingestão em lote: `POST /v1/webhooks:batch`.** Até `MAX_BATCH_ITEMS` (1.000) itens, cada
um com `key` e as mesmas regras do PUT unitário. Responde `200` com um resultado por item, na
ordem (`status_code` 201, 200, 202, 409, 400, 422 ou 503), e contagem por código; não é uma
transação única. Itens da mesma chave são aplicados na ordem em que aparecem. Um item inválido
não derruba os outros, e o erro de validação não ecoa o corpo recebido. Para transições em massa
da origem (pausar por tribunal, cancelar, restaurar): uma chamada em vez de N PUTs.

**D-38. `User-Agent` exato quando configurado com versão.** `MENSAGEIRO_USER_AGENT` sem `/` vira
`<nome>/<versão do mensageiro>`; com `/` (ex.: `Worker-Pet-N3/v1.0`) vai exatamente como
configurado, para receptores que filtram pelo valor antigo.

**D-39. Complemento do estado terminal.** Uma chave terminal aceita uma nova revisão quando o PUT
é do **mesmo estado final**: `terminal: true`, mesmo `event` e `source_version` maior que a atual
(ex.: `entregue` e, minutos depois, `entregue` com o recibo em PDF). Qualquer outro PUT com
conteúdo diferente continua ignorado (D-10). Substitui a parte de D-10 que ignorava "mesmo com
`source_version` maior" nesse caso específico.

**D-40. Redirecionamento continua não seguido (D-07), com a causa explícita.** O erro da tentativa
passa a ser `HTTP 301: redirecionamento não seguido (D-07) para <Location>`. Seguir redirecionamento
mandaria o payload (e o `verify_code`) para um destino que ninguém cadastrou. A origem deve
validar e normalizar a URL (ex.: `http://` → `https://`) ao cadastrar o pedido.

**D-41. Secret por cliente fica com a origem.** Para migrar os clientes do `verify_code` no corpo
para a assinatura Standard Webhooks, a origem guarda um `whsec_` por cliente e o envia em todo
PUT (`secret`); o serviço não ganha uma tabela de secrets por `user_id` agora. Enquanto a migração
não acontece, `verify_code` segue no payload como campo protegido (D-36).

**D-42. Vagas de envio valem para o HTTP, não para a gravação do resultado.** `CONCURRENCY` e
`PER_HOST_CONCURRENCY` contam envios HTTP em andamento. A entrega solta as duas vagas assim que a
resposta chega; a gravação do resultado segue em lote pela escritora do worker. Com a ingestão em
grupo (D-35) disputando o lock de escrita do SQLite, a gravação pode esperar dezenas de
milissegundos; antes, essa espera segurava as vagas e, sob carga contínua, o worker reservava
menos do que conseguia enviar e a fila de entrega crescia (medido no gate de desempenho: atraso
p95 do PUT à entrega de 135 ms para 1 s). Entregas que só aguardam gravação ficam limitadas a
`2 × CONCURRENCY` em memória. O resultado continua gravado antes de a tarefa terminar e a reserva
segue valendo até lá (at-least-once não muda).

**D-43. Desempenho tem piso, não gate de regressão.** O desempenho aceitável, em SQLite com
recursos limitados, é **90 webhooks/s** (meta) e no mínimo **10/s (600 por minuto)**. Cada PR
continua medindo base × PR e a `main` continua registrando o histórico (D-24), mas a variação em
relação à base é só acompanhamento: o PR falha apenas com entregas/s ou PUT/s abaixo do mínimo,
com invariante quebrada (pedido recusado, duplicidade, cenário com erro) ou com problema de
segurança novo. Abaixo da meta, aviso. Motivo: o gate relativo (>50%) travava PRs por latência
de fila sob saturação artificial, num runner com muito ruído, enquanto a vazão real ficava várias
vezes acima do necessário (FlaskHub: 1 a 3 req/s). Substitui a parte de desempenho de D-24.

## Painel compartilhado e testes em produção

**D-44. Painel compartilhado: um link por `user_id`, com o token na URL.** Para o cliente
acompanhar as entregas (ou incorporar num iframe do painel interno), `POST /v1/shares/{user_id}`
gera um link `/share/<token>`. Um só ativo por `user_id`: gerar de novo **substitui** (o anterior
para na hora) e `DELETE` revoga; as três ações são auditadas. Diferente de D-31, aqui o token vai
no caminho da URL, porque um iframe não manda `Authorization`. Para compensar: o token só dá
acesso a uma visão só leitura daquele `user_id`, sem payload, URL completa, secrets nem ações; o
banco guarda só o SHA-256; o log de acesso grava `/share/***`; a página manda
`Referrer-Policy: no-referrer`, `Cache-Control: no-store` e `noindex`. Quem pode incorporar é
configurável (`SHARE_FRAME_ANCESTORS`, padrão `*`: a página não tem nada para clicar, então o
risco de clickjacking é nenhum). Sem expiração automática: o link vale até ser substituído ou
revogado. Complementa D-27 (continua sem modelo de usuários) e D-28.

**D-45. Testes em produção com destinos `test://`, sem rede.** O worker resolve `test://ok`,
`test://status/<código>`, `test://flaky/<n>` e `test://timeout` pelo mesmo caminho de uma entrega
real (reserva, tentativa, backoff, prazo, registro), mas sem abrir conexão. `POST /v1/test-run`
(e `mensageiro test-run`) cria uma execução de cenários sob um `user_id` de teste para conferir,
num serviço em produção, como aparecem entrega, retentativa, expiração e ignorado no painel e no
link compartilhado. É ligado por padrão (`TEST_DESTINATIONS`): não alcança nada fora do processo.
Os cenários seguem a retenção normal e contam nas métricas como qualquer entrega: `erro` e
`timeout` expiram e podem acender os alertas de expiração e de taxa de falha, como um cliente
real (o que também testa os alertas). *A parte dos alertas foi substituída por D-48: o `user_id`
de teste fica fora deles.*

## Caso FlaskHub v2: versão por data, empate e ordem (issue #13)

**D-46. O serviço decide o aviso mais novo: data como versão e empate resolvido.** A origem manda
a data de atualização do pedido e não guarda versões nem envios anteriores. Duas regras:

- `source_version` aceita também uma data **RFC 3339 com fuso obrigatório**, até microssegundos
  (`2026-12-05T10:00:00.123456-03:00`), convertida para epoch em µs. Sem fuso é `422`: o mesmo
  texto valeria instantes diferentes conforme o servidor. Inteiro e data não se misturam na mesma
  chave (a data vira µs; um inteiro em ms ficaria "menor").
- Política de empate: com `on_version_tie: "replace"` no PUT (ou `MENSAGEIRO_VERSION_TIE=replace`
  para todos), **mesma versão com conteúdo diferente vira nova revisão: vence o último a chegar**,
  registrado na auditoria (`version_tie`, ator `origem`). Vale no PUT, no lote e no spool. O
  complemento do terminal (D-39) passa a aceitar a mesma versão sob essa política. O padrão
  continua `reject` (`409`, D-05), para quem depende do conflito como alarme. Versão menor
  continua `409` em qualquer política, e um estado diferente numa chave terminal continua
  ignorado (D-10).

Motivo: `updated_at` com resolução de segundo empata em transições legítimas (reserva e
liberação; entregue e recibo em PDF). Recusar fazia o cliente perder o estado mais novo. O
"último a chegar" não é perfeito (dois processos podem fazer os PUTs em ordem trocada), mas
sempre entrega um estado real; a recomendação é precisão de microssegundos na origem.

**D-47. Entrega ordenada por chave, ligada por padrão.** Uma revisão nova não é enviada enquanto
a anterior da mesma chave está em voo: o PUT mantém a reserva do envio em andamento, e o
resultado dele (que nunca marca a revisão nova como entregue, porque a comparação continua por
`(revisão, message_id, lease_token)`) solta a reserva para a revisão mais nova sair na hora. O
atraso máximo é o `timeout_seconds` da tentativa em voo. Se o worker cair no meio do envio, a
reserva expira e a revisão nova sai (o único caso restante fora de ordem). `delivery.ordered:
false` volta ao comportamento antigo por chave. Motivo: os receptores do FlaskHub aplicam o que
chega por último; um `executando` lento chegava depois do `entregue`. Complementa D-06.

## Quick wins do painel compartilhado e dos testes em produção

**D-48. Painel compartilhado e `user_id` de teste em produção.**

- A visão do link compartilhado fica em **cache por 5 minutos por `user_id`**
  (`SHARE_VIEW_CACHE_SECONDS`) e a página atualiza a cada 60 s por padrão. Revogar e substituir
  continuam valendo na hora: o token é conferido no banco a cada requisição.
- `/share/*` tem **limite por IP em memória** (`SHARE_RATE_LIMIT_PER_MINUTE`, padrão 120): `429`
  com `Retry-After`. Por processo; atrás de proxy, vale o IP repassado pelo proxy.
- O "último retorno" da visão compartilhada e dos alertas **mascara URLs**: sem query
  (`?***`) e sem usuário/senha. Complementa D-44 (sem URL completa).
- O painel interno gera, troca e revoga os links: botão **Compartilhar painel deste cliente…**
  (com filtro de `user_id`) e aba **Links compartilhados**.
- O `user_id` de teste (`TEST_USER_ID`) **fica fora dos alertas** de expiração, perto de expirar,
  taxa de falha, destino falhando e por cliente (`ALERTS_IGNORE_TEST_USER`, padrão ligado), e tem
  **retenção curta** (`TEST_RETENTION_SECONDS`, 1 dia): o que terminou é apagado de vez. Substitui
  a parte de alertas de D-45: os cenários `erro` e `timeout` acendiam alertas reais.
- **Canário** opcional (`TEST_CANARY_INTERVAL`, desligado): a manutenção cria um `test://ok` a cada
  N segundos sob o `user_id` de teste; o alerta crítico `canary` acende se ele não for entregue em
  `TEST_CANARY_MAX_SECONDS`. Mede o caminho inteiro (reserva, envio, gravação) sem rede.
- **Alerta por cliente** (`client_failing:<user_id>`): `ALERT_CLIENT_FAILING_MIN` (5) ou mais
  entregas do mesmo `user_id` falhando há mais de `ALERT_CLIENT_FAILING_SECONDS` (30 min), com o
  caminho do relatório de falhas, que traz o texto pronto para o cliente (D-33).
- `mensageiro backup <arquivo>`: cópia online do SQLite (API de backup), `integrity_check` na
  cópia e lembrete de guardar `MENSAGEIRO_ENCRYPTION_KEYS` à parte. No PostgreSQL, `pg_dump`.

## Helper mínimo do FlaskHub e preparação para produção (issue #15, versão 1.0.0)

**D-49. Rota de ingestão para filas legadas: `POST /v1/ingest/{token}`.** A origem guarda o
aviso que não conseguiu entregar na fila que já tem (FlaskHub: `TempData(webhook-request)` e o
job `api_watchdog`), que faz `POST` sem `Authorization` e só apaga o item com 2xx. Por isso:

- **Token só de ingestão no caminho** (`MENSAGEIRO_INGEST_TOKENS`, 16+ caracteres, fora das
  listas da API). Ele só cria e atualiza webhooks e não lê nada. No log de acesso aparece como
  `/v1/ingest/***`. O segredo compartilhado da fila legada (`X-N3W-*`) não serve de credencial:
  tem valor padrão no código da origem e é o mesmo para destinos de terceiros.
- Corpo igual ao lote (`{"items": [...]}`, D-37). Resposta **`200` sempre que cada item foi
  resolvido**: aplicado, repetido, versão menor (`stale`), ignorado por terminal, ou **inválido**.
  O inválido fica registrado como ignorado com motivo `invalid` (detalhe sem os valores
  recebidos, payload com os `sensitive_paths` declarados mascarados), é auditado
  (`ingest_invalid`, ator `ingest:<impressão>`) e acende o alerta `ingest_invalid`. Ele **nunca
  é liberável**: corrige-se na origem e reenvia-se.
- **`503` com `Retry-After` só para condição temporária**: banco fora sem spool, spool cheio,
  erro inesperado. A fila repete o item inteiro, e repetir é seguro (conteúdo igual não cria
  revisão).

Motivo: o job legado repetiria por 7 dias qualquer `401`, `409` ou `422`. Assim ele apaga o que
não deve ser repetido e só repete o que pode dar certo depois.

**D-50. Adequação executável: `test://delay/<ms>` e `mensageiro adequacy`.**
`test://delay/<ms>` espera de verdade (até 60 s; acima do timeout da política vira timeout) e
responde 200: com ele dá para provar a entrega ordenada (D-47) com um envio em voo.
`mensageiro adequacy --url --token [--ingest-token] [--check-bad-token] [--strict]` roda as
sequências A a L da issue #15 sob o `user_id` de teste, confere pela API pública e sai com 0 ou 1.
Também avisa quando a configuração do servidor não é a esperada pelo helper mínimo
(`VERSION_TIE`, códigos de sucesso, ingestão). Roda da própria imagem, contra o container como
sidecar (no CI deste repositório também) ou contra produção. O teste de token de ingestão errado é
opcional (`--check-bad-token`), porque conta para o banimento do IP de quem roda (D-51).
`GET /v1/info` expõe a configuração conferida, sem segredos.

Esclarecimento de D-10 e D-46, sem mudar comportamento: numa chave **terminal**, um estado
diferente com data **menor** vira ignorado (`terminal`, `200`), não `409`. O fechamento é
conferido antes da versão. Para a origem os dois encerram do mesmo jeito, e o ignorado fica
visível no painel.

**D-51. Banimento de IP por token inválido, até alguém remover.** *Limite, observação e banimento
manual: D-58.* Quem publica tem um token fixo:
errar é engano grave ou ataque. `AUTH_BAN_MAX_FAILURES` (3) tentativas com token errado em
`AUTH_BAN_WINDOW_SECONDS` (600) banem o IP. Contam o token errado em qualquer rota autenticada e
o token de ingestão errado. Sem token não conta, porque não é adivinhação.

- O IP banido recebe `403` (`ip_banned`) em tudo, menos `/health` e `/ready`, até alguém remover
  o banimento pela aba **Bloqueios** do painel, por `DELETE /v1/bans/{ip}` ou por
  `mensageiro unban <ip>` (o caminho para quando o próprio administrador se bane). O banimento
  não expira sozinho. Banir e remover são auditados, e o alerta `ip_banned` fica aceso enquanto
  houver algum.
- A contagem fica em memória, por processo. O banimento vai para o banco (`ip_bans`) e é relido
  a cada `AUTH_BAN_REFRESH_SECONDS`, o que cobre vários processos e a remoção pela CLI.
- O IP vem da conexão (ou do `X-Forwarded-For`, via uvicorn) ou de `CLIENT_IP_HEADER`
  (`CF-Connecting-IP` atrás do Cloudflare Tunnel). Esse cabeçalho só vale se todo o tráfego passa
  pelo proxy de borda, senão pode ser forjado.
- **Loopback e redes privadas nunca são banidos** (`AUTH_BAN_ALLOWLIST`). Atrás de um proxy
  interno sem o cabeçalho de IP real, o IP visto é o do proxy, e banir esse IP derrubaria todos
  os clientes de uma vez.

Complementa D-27 e D-28.

**D-52. Smoke de produção: `POST /v1/smoke`.** Grava um `test://ok` sob o `user_id` de teste e
espera a entrega (até `timeout_seconds`, padrão 15). Responde `200` com os tempos, ou `503` com
o passo que falhou: `database` (não gravou), `worker` (nenhuma tentativa no prazo) ou
`destination` (tentou e não confirmou). Aceita token só de leitura, para monitores como o n8n.
Uma URL real no corpo faz uma entrega de verdade e exige token completo. É o canário
(D-48) sob demanda: a origem confere o caminho inteiro antes de publicar ou depois de um deploy.

**D-53. Versões e release.** SemVer com tag `vX.Y.Z`. A primeira versão para produção é a
**1.0.0**, porque o contrato `/v1` passa a valer para clientes. A partir dela:

- `CHANGELOG.md` (Keep a Changelog) e `docs/release.md` registram o processo.
- Versão igual em `pyproject.toml`, `__version__` e no topo do changelog (há teste).
- Imagens base e de exemplo têm versão exata: `python:3.13.18-slim-trixie`, `uv 0.11.33`,
  `caddy:2.11.9`, `postgres:17.12`, `cloudflared:2026.12.0`. A imagem do mensageiro nos compose é
  `:1.0.0`, não `latest`. O Dependabot propõe as atualizações.
- Os compose trazem limites de CPU e memória medidos: 1 CPU e 256 MiB no `serve`.
- Há uma demo com dados fictícios (`mensageiro demo`) para avaliar a imagem antes da produção.

## Baixa manutenção em produção (versão 1.1.0)

**D-54. Backup automático do SQLite.** Com SQLite, o serviço faz sozinho uma cópia online
conferida (`integrity_check`) a cada `BACKUP_INTERVAL_SECONDS` (1 dia). Ele guarda as
`BACKUP_KEEP` (7) mais recentes em `BACKUP_DIR` (padrão `<DATA_DIR>/backup`). Antes de aplicar
uma migration num banco que já tem dados, faz uma cópia `pre-migracao-<de>-para-<até>-*.db` (as 3
últimas ficam). Se essa cópia falhar, a migration não roda e o serviço não sobe. Como as
migrations só avançam (D-53), essa cópia é o caminho de volta de uma atualização.

- O estado fica em `ultimo-backup.json`, na pasta das cópias, e não no banco. Assim vale entre
  processos e reinícios, e continua legível com o banco travado.
- Alertas: `backup_failed` (a última tentativa falhou; nova tentativa em até 1 hora) e
  `backup_stale` (crítico: sem cópia boa há mais de 2 intervalos).
- A cópia é feita num passo só da API de backup do SQLite. Em modo WAL, a leitura não trava a
  escrita. Em vários passos, qualquer escrita de outra conexão recomeçaria a cópia do zero, e
  com tráfego contínuo ela poderia nunca terminar. Isso vale também para `mensageiro backup`.
- As cópias ficam no mesmo volume do banco. Elas protegem de erro de software, migration ou
  corrupção, não da perda do disco. Para isso, sincronize a pasta para fora (rclone, restic)
  junto com a chave de criptografia.
- PostgreSQL continua com `pg_dump` ou o backup do provedor.

**D-55. Disco e configuração viram alertas.** Dois problemas que só aparecem quando já é tarde
passam a ser avisados:

- `disk_low`: menos de `ALERT_DISK_FREE_PERCENT` (10%) livre no volume de `DATA_DIR`. Fica crítico
  abaixo da metade disso. Banco, spool e backups ficam ali.
- `config_warning`: configurações que funcionam, mas quebram algo em silêncio:
  - `weak_token`: token com menos de 24 caracteres ou com cara de exemplo;
  - `encryption_key_in_volume`: chave de criptografia só no volume;
  - `public_url`: `PUBLIC_URL` vazio;
  - `client_ip_header`: chega um cabeçalho de IP real de proxy (`CF-Connecting-IP` e afins),
    vindo de rede privada, com `CLIENT_IP_HEADER` vazio, e então o banimento da D-51 não
    protege nada;
  - `backup_disabled`: SQLite sem backup automático.
- Os avisos também vão para o log na partida. Quem aceita um aviso o silencia com
  `CONFIG_WARNINGS_IGNORE=<código>`. A demo não tem avisos.
- Métricas novas: `mensageiro_disk_free_bytes`, `mensageiro_disk_free_ratio` e
  `mensageiro_backup_last_success_timestamp_seconds`.

**D-56. O repositório se mantém sozinho.**

- **Logs:** todos os serviços dos compose usam `json-file` com rotação (3 arquivos de 10 MiB).
  O padrão do Docker cresce sem limite.
- **Dependabot:** o Dependabot passa a olhar também os compose (`docker-compose`), menos a
  imagem do próprio mensageiro e as versões maiores do PostgreSQL. Uma versão maior exige dump
  e restore, à mão. No Dockerfile, cada imagem base fica escrita numa linha `FROM`, porque o
  Dependabot não lê `ARG` nem imagem em `COPY --from`. Antes, o Python e o uv ficariam parados
  na versão fixada.
- **Release pelo GitHub:** o workflow `release` ganhou o botão "Run workflow". A partir da `main`,
  ele lança a versão do `pyproject.toml`, depois de conferir o `CHANGELOG.md` e se a tag já
  existe. A tag só é criada no fim, junto com a release, se a suíte, o teste de atualização e o
  benchmark passarem. Lançar não depende mais de ter um clone com permissão para enviar tags.
  O `git push` de tag continua valendo.
- **Varredura semanal** (`security-weekly`): toda segunda, a imagem da última release passa pelo
  Trivy (CRITICAL e HIGH com correção), e as dependências travadas dela pelo pip-audit. Se houver
  achado, uma issue é aberta ou atualizada; quando volta a passar, a issue é fechada. Sem isso, uma
  CVE nova numa imagem já publicada só apareceria no próximo PR.
- **Avaliado e não adotado:**
  - merge automático dos PRs do Dependabot: uma dependência pode quebrar o serviço sem ninguém
    olhar;
  - heartbeat de saída: o n8n já consulta `/health`;
  - banimento com prazo: contraria a D-51.

## Teste de ponta a ponta da issue #18 (versão 1.2.0)

**D-57. Destinos em rede interna são recusados (SSRF).** A URL de entrega vem do cliente. Sem
bloqueio, `http://postgres:5432`, `http://n8n:5678` ou `http://169.254.169.254` recebiam um POST
assinado de dentro da rede do servidor. Com `BLOCK_PRIVATE_DESTINATIONS` (ligado por padrão):

- O `PUT` (e o lote, a ingestão e o smoke com URL) responde `400` para IP que não é público
  (loopback, rede privada, link-local, CGNAT, reservado, inclusive nas grafias `127.1`,
  `2130706433`, `0x7f.1` e IPv6 mapeado), `localhost`, `*.localhost`, `*.local`, `*.internal`,
  `*.home.arpa` e nome sem domínio.
- No envio, o worker resolve o nome, recusa se **algum** IP não for público e conecta no IP
  conferido. O TLS continua validando o nome original. Sem isso, um nome que resolve para IP
  público no `PUT` e para um interno depois (DNS rebinding) passaria. A tentativa recusada fica
  com a causa no erro (`destino bloqueado: ... (D-57)`, D-40) e segue a política de retentativa,
  como qualquer falha de conexão.
- Com proxy de saída (`HTTPS_PROXY`), quem resolve é o proxy, e vale só o bloqueio no `PUT`.
- `ALLOWED_HOSTS` continua valendo junto: com os hosts dos clientes conhecidos, é a proteção mais
  forte. Destino interno legítimo exige `BLOCK_PRIVATE_DESTINATIONS=false`, de preferência com
  `ALLOWED_HOSTS` (sem ele, aviso `private_destinations`, D-55). O webhook de alertas
  (`ALERT_WEBHOOK_URL`) é configuração do administrador e não passa por este bloqueio.

**D-58. Observar antes de banir; banimento automático só em 50 tentativas.** Substitui o limite
da D-51 (3 tentativas em 10 minutos). O resto da D-51 continua: o banimento vale até alguém
remover, `/health` e `/ready` ficam abertos, loopback e redes privadas nunca são banidos.

- Desde a primeira tentativa com token errado, o IP fica **em observação**: alerta
  `auth_failures` (aviso), lista na aba Bloqueios e em `GET /v1/bans` (`watching`), com
  tentativas, primeira e última, rota e user agent. A origem com token trocado continua
  funcionando enquanto alguém corrige; o suspeito pode ser **banido à mão** (`POST
  /v1/bans/{ip}`, botão *Banir agora*, auditado). *Dispensar* (`DELETE /v1/bans/{ip}`) tira da
  observação.
- O banimento automático vem com `AUTH_BAN_MAX_FAILURES` (**50**) tentativas em
  `AUTH_BAN_WINDOW_SECONDS` (**24 h**). Com os tokens longos (D-55), adivinhar é inviável. O
  banimento existe para cortar ruído e abuso, e o teto evita que uma rotação de token malfeita
  derrube a origem em segundos. Com `0`, só observa.
- IP isento (rede privada) também aparece em observação, mas sem limite e sem botão de banir.
- Como a contagem, a observação fica em memória, por processo. No `serve` (o deploy de exemplo),
  o alerta é avaliado e notificado no mesmo processo. Com `api` e `worker` separados, a
  observação aparece no painel e em `/v1/alerts` da API, mas a notificação do worker não a vê.
- `CLIENT_IP_HEADER` só é lido quando a conexão vem de loopback, rede privada ou socket unix (o
  proxy). Conexão direta de IP público usa o IP da conexão. Antes, quem alcançasse o serviço sem
  passar pela Cloudflare podia forjar `CF-Connecting-IP` e banir o IP de um cliente.

**D-59. `410 Gone` encerra a entrega.** O destino que responde `410` diz que o recurso não existe
mais; insistir por 7 dias não muda isso. A revisão vira `expired` com motivo `gone` (situação
`expired:gone`) já na primeira resposta, e o `/retry` continua valendo. `404` continua sendo
retentado: costuma ser deploy ou rota errada temporária do cliente. Se o cliente puser `410` nos
`success_status_codes` (D-07), vale a política dele.

Também da issue #18, sem mudar comportamento:

- Caddyfiles de deploy: o token de `/v1/ingest/<token>` (D-49) e de `/share/<token>` (D-44) sai
  como `***` nos logs de acesso e de erro do Caddy. O mensageiro já mascarava os dele.
- `/ready` responde `degraded` com o banco **fora** (conexão recusada). Com o SQLite só
  **travado** por outra escrita, a leitura em WAL passa e ele responde `ready`, enquanto os `PUT`
  vão para o spool (D-04): o serviço continua aceitando, que é o que o `/ready` informa.
- Avaliado e não adotado: retentar menos por padrão (`MAX_ATTEMPTS`), lease menor e mais envios
  por destino. Para ~2 webhooks por minuto, os padrões sobram. Teste de ponta a ponta com
  `kill -9` no CI: a recuperação por lease já é coberta por testes, e o teste real seria lento e
  instável.

## Revisão do serviço (versão 1.2.1)

Revisão em três frentes (API e segurança, entrega e banco, operação e painel), com cada achado
reproduzido antes de corrigir.

**D-60. Dado que o banco recusa é erro do pedido, não queda do banco.** No PostgreSQL, um texto
com NUL (`\u0000`) levanta `DataError`, que caía no mesmo tratamento de "banco indisponível":
o PUT ia para o spool, a consolidação falhava para sempre e todos os PUTs seguintes do processo
ficavam presos atrás dele (202 sem nunca aplicar). Uma resposta de erro com NUL (gzip) travava a
gravação dos resultados do worker do mesmo jeito.

- O `PUT`, o lote e a ingestão recusam (`422`) NUL em `url`, `user_id` e valores de `labels`, e
  `event` fora de ASCII imprimível: ele vai no cabeçalho `x-mensageiro-event`, e `pedido.concluído`
  falhava em todas as tentativas até expirar. No payload o NUL continua aceito: o JSON guardado
  leva `\u0000` escapado. Pedidos antigos com acento no `event` saem com o cabeçalho em
  percent-encoding (`pedido.conclu%C3%ADdo`).
- `DataError` deixa de contar como banco fora: na ingestão vira `400` do item, no spool a entrada
  vai para `rejected` (alerta `spool_rejected`) e a fila segue; a entrada que não abre mais (chave
  de cifra removida) também. Na API, `DataError` e inteiro maior que 64 bits respondem `400`, não
  `503` com `Retry-After`. No worker, o lote que o banco recusa é gravado um a um.
- O worker pede `accept-encoding: identity` e troca NUL por `\ufffd` no trecho da resposta: o
  painel mostra o texto, não bytes compactados.

**D-61. `X-Forwarded-For` só de proxy interno.** O uvicorn rodava com `forwarded_allow_ips="*"` e
trocava o IP da conexão pelo do cabeçalho antes de qualquer conferência. Com a porta exposta (o
`docker run -p 8080:8080` do README), qualquer um forjava o próprio IP, o que anulava a D-58
(banir o IP de um cliente ou se esconder). Agora vale `FORWARDED_ALLOW_IPS`, padrão loopback e
redes privadas (onde ficam o Caddy e o cloudflared); `*` volta ao comportamento antigo. Os IPs
passam a ter uma grafia só (`2001:DB8::1` = `2001:db8::1`, `::ffff:10.0.0.1` = `10.0.0.1`), e o
limite de `/share` usa o IP real atrás do proxy, como o banimento.

**D-62. Cancelar, abortar ou exportar durante o envio mantém a reserva.** Complementa a D-47.
Essas ações limpavam a reserva com o envio ainda em voo: um PUT logo depois reservava a revisão
nova antes do resultado da anterior (fora de ordem), e um `/retry` reservava o mesmo
`message_id` duas vezes. A reserva agora fica até o resultado do envio (ou a expiração dela),
como num PUT. O painel mostra a chave cancelada como "em voo" enquanto isso, o que é verdade. Se
o envio em voo der certo depois de um `/retry`, ele vale para o retry (mesmo `message_id`).

Também nesta revisão, sem mudar contrato:

- Banco fora por mais de 60 s notifica `ALERT_WEBHOOK_URL` (`database_unavailable`) sem depender do
  banco, e repete a cada `ALERT_REPEAT_SECONDS`; o "resolvido" sai quando ele volta. Um alerta que
  piora (aviso → crítico, ex.: `disk_low`) notifica na hora.
- Corpo sem `Content-Length` (chunked) também respeita `MAX_BODY_BYTES` (`413`).
- Os erros de `401`, `403`, `404` e `429` ganham `error` e `message`, como os outros; `detail`
  continua (D-53).
- `ALLOWED_HOSTS` e `ALLOWED_URL_SCHEMES` são comparados em minúsculas.
- Backup que falha não deixa a cópia `.parcial` no disco.
- Compose do PostgreSQL: `MENSAGEIRO_ENCRYPTION_KEYS` obrigatória (o worker gerava outra chave e
  nenhuma entrega saía), `stop_grace_period` na API e limites no Caddy e no cloudflared. O
  `.env.example` traz `COMPOSE_FILE`, para os comandos rodados em `deploy/` não pegarem o compose
  de demonstração da raiz.
- Painel: erros aparecem num aviso em vez de sumir, `Esc` fecha o detalhe e as linhas clicáveis
  funcionam pelo teclado.
- Não feito: com token errado **e** JSON inválido, a resposta é `422` (o FastAPI lê o corpo antes
  da autenticação) e não conta para o banimento. Não dá acesso a nada; mudar exigiria tirar a
  autenticação das dependências do FastAPI.
