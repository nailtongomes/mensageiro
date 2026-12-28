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
seguido.** *Causa explícita no erro da tentativa: D-40. O padrão passou a ser qualquer `2xx`: D-88.*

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
não acontece, `verify_code` segue no payload como campo protegido (D-36). *A D-85 acrescenta um
secret por destino, guardado aqui; mandar o `secret` no PUT continua valendo.*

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

## Estabilidade (versão 1.3.0)

Revisão de estabilidade em três frentes (entrega e banco, processo da API, deploy e CI), mais a
issue #22 (teste de ponta a ponta da 1.2.1). Cada achado foi reproduzido ou lido no código antes
de corrigir.

**D-63. Entrega que não decifra é encerrada; as outras seguem.** Uma revisão cujo secret ou
campos protegidos não decifram com `MENSAGEIRO_ENCRYPTION_KEYS` (chave removida, `.env` perdido,
volume recriado com o banco restaurado) derrubava a reserva inteira, sempre na mesma linha:
nenhuma entrega saía, nem as novas, e `/ready` dizia `ready`. Agora a reserva encerra essa
revisão como `expired` com motivo `undecryptable` (situação `expired:undecryptable`), sem
tentativa e sem envio, e segue com as outras. O `last_error` explica a causa (nunca o secret), o
alerta crítico `undecryptable` acende por 24 h e o worker avisa no log, na partida, se uma
amostra de pendentes não decifra (sem recusar a partida). Depois de pôr a chave antiga de volta
na lista, o `/retry` reabre. No link compartilhado e no texto do relatório (D-33), o cliente vê
só "falha interna do serviço; nada foi enviado".

**D-64. SQLite com `synchronous=FULL` por padrão.** Com `NORMAL`, o WAL resiste a uma queda do
processo, mas numa queda de energia ou do kernel um `201` já respondido podia sumir, contrariando
a D-03. O banco principal passa a fazer `fsync` a cada commit, como o spool. O commit em grupo
(D-35) divide esse custo entre os PUTs: no smoke (4 vCPU, disco local), a diferença ficou dentro
do ruído entre execuções. `MENSAGEIRO_SQLITE_SYNCHRONOUS=NORMAL` continua possível, por escolha
explícita.

**D-65. Escritas do worker: ordem da ingestão, prazo no PostgreSQL e sem reenvio no backoff.**
Complementa a D-47 e a D-62.

- O worker grava resultados e devolve reservas na ordem (chave, id), a mesma em que a ingestão
  trava as linhas. Antes, o PostgreSQL abortava uma das transações por deadlock; quando a vítima
  era a ingestão, o lote ia para o spool.
- Reserva, gravação, devolução e heartbeat no PostgreSQL têm `lock_timeout` e
  `statement_timeout` (`DB_STATEMENT_TIMEOUT_SECONDS`, 30 s), e as conexões têm keepalive de TCP
  e `tcp_user_timeout`. Uma conexão meio aberta ou um lock esquecido pendurava o worker em
  silêncio; agora vira "banco indisponível" com backoff. Manutenção, recifragem, backup e
  migrations ficam sem esse prazo: podem levar mais e já trabalham em lotes.
- O worker não reserva de novo uma entrega cujo resultado ainda espera gravação. Com a gravação
  em backoff por mais que a reserva, ele reenviava o que o destino já tinha confirmado (3 envios
  no teste). Outro worker ainda pode reenviar depois que a reserva expira: é o at-least-once da
  D-06.
- O worker fala com o banco por threads próprias, separadas das que resolvem nomes. Um destino
  com DNS lento ocupava as threads padrão e atrasava em segundos a gravação e a reserva de todos
  os outros destinos.
- O pool de conexões cobre as threads da API, os escritores da ingestão, o worker e uma folga.
  Com 10 + 10 conexões para 40 threads, o pool esgotado (com o banco saudável) parecia banco
  fora: PUTs iam para o spool e leituras respondiam `503`.

**D-66. Alerta resolvido só depois de 5 minutos ausente; piora só acima do já avisado.** Um
alerta que sumia por uma rodada era apagado e notificado como resolvido; quando voltava, disparava
de novo, sem respeitar `ALERT_REPEAT_SECONDS`. A regra da 1.2.1 ("piorou, avisa na hora") também
avisava a cada vaivém entre aviso e crítico. Medimos 30 notificações em 10 minutos com repetição
configurada para 6 h. Agora:

- o "resolvido" só sai depois de `ALERT_RESOLVE_SECONDS` (300) sem o alerta. Se ele voltar antes,
  é o mesmo incidente (mesmo `since`), sem novo "disparou";
- a piora notifica na hora só quando passa da gravidade já avisada. Voltar a um nível já avisado
  espera a repetição;
- cada rodada envia no máximo 10 notificações em até 15 s e para no primeiro erro de rede; o
  resto sai na rodada seguinte. Um webhook de alertas fora do ar segurava a rodada de manutenção
  (prune, backup, canário) por N × 10 s.

**D-67. Worker do `serve` supervisionado; `/ready` responde `503 worker_down`.** Se o laço do
worker levantava uma exceção, as entregas paravam em silêncio, e com elas a manutenção e os
alertas, que rodam dentro do worker. `/health` e `/ready` continuavam ok. Agora a API registra a
queda (log, `mensageiro_worker_crashes_total`) e sobe um worker novo depois de 1 s, 2 s, 4 s...
até 60 s. Enquanto ele está fora, `/ready` responde `503` com `reason: worker_down`. É a única
exceção à regra de que `/ready` informa se o serviço **aceita** pedidos (nota da 1.2.0): com o
SQLite só travado e o spool ativo, continua `ready`. O corpo do `/ready` ganhou `worker`, `spool_pending` e
`ingest_db_failure_at`. `/health` responde no laço de eventos, sem esperar o pool de threads.

**D-68. O banimento manual vale sempre; a observação tem limite.** Complementa a D-51 e a D-58.
Com `AUTH_BAN_MAX_FAILURES=0`, `POST /v1/bans/{ip}` respondia `201` e não bloqueava nada. Agora
`0` desliga só o banimento **automático**; o manual e a releitura do banco continuam. Um
banimento automático que não foi gravado (banco fora) continua valendo no processo e é gravado
na releitura seguinte; antes, sumia quando o banco voltava. A observação guarda no máximo 10 mil
IPs (sai o mais antigo) e no máximo `AUTH_BAN_MAX_FAILURES` instantes por IP. Antes, 100 mil IPs
ocupavam 107 MB (o limite do container é 256 MiB), e cada token errado reconstruía a tabela
inteira no laço de eventos.

**D-69. Desligamento dentro de 30 s; partida espera o banco.** O uvicorn esperava as conexões
HTTP (até 25 s) e só depois o worker drenava (até 20 s), reservando entregas novas nesse meio
tempo. Com 30 s de `stop_grace_period`, o Docker matava o processo (`exit 137`) com resultados em
voo. Agora, no sinal, o worker para de reservar na hora e drena junto com as conexões, cada um
com `SHUTDOWN_GRACE_SECONDS` (20 s). Depois fecham a ingestão e o spool, que espera até 5 s a
consolidação em andamento. Os compose dão 60 s de margem, inclusive ao PostgreSQL. Na partida,
com o banco fora (ex.: o Docker reinicia tudo junto depois de um reboot e ignora o
`depends_on`), a API e o worker tentam de novo por até `STARTUP_DB_WAIT_SECONDS` (120 s), em vez
de entrar em laço de reinício.

**D-70. Proxy reverso obrigatório em produção; prazos de leitura.** Issue #22, B1: 1.500
conexões mandando o cabeçalho aos poucos (slowloris) ocupavam as vagas do uvicorn, que não tem
prazo de cabeçalho, e tudo respondia `503`, sem token. Os Caddyfiles de `deploy/` trazem prazos
(`read_header` 10 s, `read_body` 60 s, `write` e `idle` 2 min), e com eles o `/health` seguiu
respondendo durante o ataque. O `read_body` fica acima dos 30 s de espera num reinício. Os
Caddyfiles também repetem por até 30 s o que não conseguiu conectar no mensageiro
(`lb_try_duration`): reinício e atualização sem `502`. No próprio mensageiro, o corpo que não
chega em `HTTP_BODY_TIMEOUT_SECONDS` (30 s) recebe `408`. A porta do mensageiro não deve ser
publicada; os exemplos com `docker run -p` usam `127.0.0.1`. O limite de tamanho de cabeçalho
fica com o proxy: o httptools, padrão do uvicorn, não aplica o do h11.

Também nesta versão, sem mudar contrato:

- O PUT, o lote, a ingestão e o smoke recusam (`422`) `url` com espaço ou caractere de controle
  (issue #22, N2): `\r\n` chegava ao destino como parte do caminho, e o espaço falhava no DNS
  para sempre. Surrogate solto responde `400` com mensagem clara, sem o texto interno do codec.
- SQLite: o checkpoint de rotina é `PASSIVE`. O `TRUNCATE` a cada 5 min esperava os leitores e
  travava as gravações por até 5 s (os PUTs iam para o spool); agora só roda com o WAL acima de
  64 MiB, com espera de 100 ms. O vacuum incremental e o `optimize` entram na fila de escrita.
- Resumo e alertas usam índices (migration `0006`: índice em `revision_created_at` e
  `alert_state.notified_severity`). Antes, varriam as tabelas inteiras a cada 10 s por aba aberta
  do painel. `/v1/stats/summary` e `/v1/alerts` têm cache de `STATS_CACHE_SECONDS` (5 s).
- Spool: um `COMMIT` que falha (disco cheio) não é mais escondido por um `ROLLBACK` sem transação
  no log (issue #22, N4). A consolidação roda em thread própria.
- Imagem: o `apt-get upgrade` roda de novo a cada release (`APT_REFRESH`), em vez de vir do
  cache, e uma falha do `apt` derruba o build. Trivy: um erro da própria ferramenta não conta
  mais como vulnerabilidade, e o banco de vulnerabilidades vem do `mirror.gcr.io`. Todos os jobs
  têm `timeout-minutes`.
- Compose do PostgreSQL: o worker usa o volume `api-data`, em vez de um volume anônimo por
  container, e os alertas de spool e de disco dele passam a ver o volume real.
- Avaliado e **não adotado** da issue #22:
  - B3, banimento automático desligado por padrão: a D-58 fixou 50 tentativas em 24 h de
    propósito. Com a D-68, quem preferir `AUTH_BAN_MAX_FAILURES=0` tem o banimento manual
    funcionando.
  - N3, destino bloqueado no envio como falha final: a D-57 manda seguir a política de
    retentativa, como qualquer falha de conexão; o DNS pode voltar ao normal.
  - N7, `200` com corpo lento contando como entregue: o status chegou, e é ele que confirma (D-07).
  - N1, `/ready` com o banco só travado: continua `ready` (ver a nota da 1.2.0 acima); entram só o
    caso `worker_down` (D-67) e os campos informativos.
- Fica para depois: a reserva por destino (o custo da reserva cresce com o acúmulo de um destino
  saturado) e a release que promove a imagem já testada, em vez de construir outra.

## Eficiência (versão 1.4.0)

Medido antes de mudar: num soak de 12 min (SQLite, `serve`, 20 PUT/s com sobrescritas, 10% para
um destino que falha e o painel lendo a cada 2 s), o processo que atende estabiliza em ~107–113
MiB depois do aquecimento. Não há vazamento visível; a reciclagem abaixo é rede de segurança, não
correção.

**D-71. Reciclagem do processo e teto de memória.** A API recicla depois de `MAX_REQUESTS`
(50 mil) mais um sorteio de até `MAX_REQUESTS_JITTER` (10 mil) requisições; o worker separado,
depois de `WORKER_MAX_DELIVERIES` (50 mil, mais até 10 mil) tentativas registradas; e qualquer
processo, acima de `MAX_RSS_MIB` (200), conferido a cada 30 s depois do primeiro minuto. `0`
desliga cada limite. Reciclar é o mesmo caminho ordenado do SIGTERM (D-69): para de reservar,
drena as entregas em voo, fecha o spool e sai com `0`.

- No `serve` e na `api` com um processo, a CLI abre a porta e se substitui (`exec`, mesmo PID:
  continua PID 1 no Docker) por um supervisor mínimo, `python -m mensageiro.recycle`, que só usa
  a biblioteca padrão (~15 MiB). Ele fica com a porta aberta e sobe o processo seguinte só depois
  que o anterior saiu: no SQLite, nunca há dois workers nem dois spools ao mesmo tempo. Enquanto
  troca (~1 s), as conexões novas esperam na fila do kernel em vez de receber "connection
  refused"; as abertas recebem `Connection: close` por até 5 s antes de fechar. O SIGTERM é
  repassado ao filho. Código de saída `3` (falha na partida) encerra o supervisor; outra queda
  sobe outro com espera crescente.
- Não usamos o supervisor do uvicorn nesse caso: ele perde o gancho de desligamento da D-69,
  sobe o novo antes de parar o velho no SIGHUP e manda SIGKILL para quem não responde ao ping,
  mesmo no meio da drenagem. Com `API_WORKERS>1`, o limite de requisições é o do próprio uvicorn
  (sem a espera descrita abaixo e sem o `Connection: close`).
- Um primeiro supervisor por `fork` foi descartado: o processo pai ficava com ~38 MiB (pydantic,
  uvicorn, a CLI), e o copy-on-write fez o PSS somado subir ~21 MiB em 12 min.
- Com o banco fora (spool com pendentes, falha da ingestão no último minuto ou reserva do worker
  falhando), a reciclagem espera e registra o motivo uma vez: o processo novo pararia esperando o
  banco na partida (até 120 s) em vez de aceitar pelo spool (D-04).
- No `serve`, o worker não tem limite próprio: é reciclado junto com a API.
- A imagem passa a ter `MALLOC_ARENA_MAX=2`, e o processo faz `gc.freeze()` depois da partida
  (`GC_FREEZE`). No soak, nenhum dos dois mudou o RSS além do ruído (~5 MiB entre rodadas);
  ficam como prevenção barata.
- Custo: ~15 MiB por container `serve`/`api` (o supervisor) e ~1 s de espera para os pedidos de
  cada troca. Medido de ponta a ponta com 8 clientes: 26 reciclagens em 2 min (6.334
  requisições) e 3 pelo teto de RSS em 200 s (9.263 requisições), sem nenhuma requisição
  recusada ou com erro, sem entrega perdida e sem duplicata.
- Desligar os dois limites (`MAX_REQUESTS=0` e `MAX_RSS_MIB=0`) volta ao processo único da
  1.3.0. A demo roda assim: o `exec` levaria junto a thread que popula os dados.

Também nesta versão, sem mudar contrato:

- **Worker parado não abre transação de escrita.** Sem nada em voo e com a última reserva vazia,
  confere com uma leitura (`SELECT ... LIMIT 1`, mesmas condições da reserva) se há entrega
  vencida antes de reservar. Parado, com 1.000 entregas futuras: de 1,15 para 0,15 transação de
  escrita por segundo (o que sobra é o heartbeat), no SQLite e no PostgreSQL. O PUT continua
  acordando o worker na hora, e o lease vencido continua sendo retomado.
- **Reserva mais enxuta.** A política de entrega é resolvida uma vez por política distinta em
  cada reserva (de ~3 ms para 0,04 ms em 500 linhas; CPU da reserva no SQLite −20%), e a reserva
  lê só as 17 colunas que usa (a consulta fica 8% a 27% mais rápida, conforme banco e tamanho do
  payload).
- **Um instantâneo dos alertas.** A rodada de manutenção, o `/metrics` e o `/v1/alerts`
  compartilham a mesma avaliação por `STATS_CACHE_SECONDS`: com os três na mesma janela, de 67
  para 29 consultas no SQLite (71 para 31 no PostgreSQL).
- **Keep-alive acima do proxy.** O uvicorn fechava conexões ociosas em 5 s, e o Caddy as mantinha
  por 2 min: um PUT que chegava no instante do fechamento recebia `502` (2 em 122, reproduzido com
  o `caddy:2.11.9`). Agora o uvicorn espera `HTTP_KEEPALIVE_SECONDS` (75 s), e os Caddyfiles
  fecham antes, em 60 s (`transport http { keepalive 60s }`): 0 em 122.
- **Painel em aba escondida não consulta a API**; ao voltar, atualiza uma vez. O link
  compartilhado já pausava e passa a atualizar ao voltar.
- **Perfil `soak` no benchmark** (`--profile soak`): carga constante por `--soak-minutes`, com
  RSS, PSS e inclinação em MiB/h depois do aquecimento. O smoke da CI não muda; o `rss_max_mib`
  dele passa a somar supervisor e filho (+~15 MiB) e ganha `pss_max_mib`.
- Avaliado e **não adotado**: pragmas de leitura do SQLite (`cache_size`, `temp_store`,
  `mmap_size`). Num banco de 200 mil linhas (403 MB), só a lista filtrada por rótulo com total
  melhorou (~400 para ~290 ms); o resto ficou no ruído. O `cache_size` é por conexão (até 10 no
  pool): 8 MiB custariam até ~60 MiB, contra o teto de 200 MiB. O `mmap_size` de 64 MiB somou
  ~60 MiB de RSS sem ganho.

## Isolamento por destino (versão 1.5.0, issue #24)

**D-72. Destino que falha perde prioridade até voltar ao normal.** O worker guarda, em memória,
a saúde de cada destino (host da URL). Falha do servidor (sem resposta: timeout, conexão, DNS,
TLS, destino bloqueado; ou `5xx` e `429`) deixa o destino **degradado**: um envio por vez, um
recuo antes do seguinte que dobra a cada falha seguida (`HOST_BACKOFF_SECONDS`, 5 s, até
`HOST_BACKOFF_MAX_SECONDS`, 5 min), e os degradados juntos ocupam no máximo
`DEGRADED_HOSTS_SHARE` (25%) das vagas de envio. As pendentes do destino degradado são
reagendadas no banco para o fim do recuo, sem gastar tentativa; as dos outros destinos, pedidos
novos incluídos, passam na frente. A primeira resposta normal devolve o destino ao normal na hora
e a fila acumulada dele volta a sair.

- Motivo (B1 da issue #24): a reserva é por ordem de vencimento, e cada envio a um destino que
  aceita a conexão e nunca responde segura uma vaga até o timeout. Com 4 destinos assim,
  `PER_HOST_CONCURRENCY` (8) × 4 = 32 ocupava toda a concorrência padrão; com 50, só 6 de 1.200
  entregas saudáveis saíam em 60 s. Medido em processo, com os padrões de produção (20 PUT/s para
  10 destinos que respondem em 50 ms e, antes, 500 PUTs para 50 destinos que travam): 0 de 1.200
  entregas saudáveis em 60 s sem a D-72 (`HOST_DEGRADE_AFTER=0`), 1.198 de 1.200 com ela (p50
  0,08 s; o p95 de 7 s vem só da primeira leva, antes de se saber quais destinos travam), com 90
  envios aos destinos ruins em vez de 224. Em 5 min: 5.999 de 6.000, p50 0,08 s e p95 0,11 s
  (o relatório da issue, na 1.4.0, mediu 4.215 de 6.000 e p50 de 92 s), com 260 envios aos 50
  destinos ruins no período.
- Destino sem resposta neste processo recebe **um envio por vez até a primeira**: sem isso, cada
  destino que trava ocupava 8 vagas na primeira leva, e descobrir 50 deles levava minutos. Um
  destino saudável perde só a primeira resposta (dezenas de milissegundos).
- `4xx` (exceto `429`) e `3xx` não degradam: dizem respeito a uma URL ou a um payload. Um `404`
  numa rota do n8n de um cliente não pode segurar as outras rotas do mesmo servidor.
- `Retry-After` de `429` ou `503` alonga o recuo do destino até o teto. A agenda de cada chave
  continua a da política (D-07); o destino só é testado de novo depois do recuo.
- Por que no destino e não só na chave: a agenda de retentativa é por chave, e 500 chaves de um
  destino fora vencem juntas. O recuo do destino junta essas tentativas numa por vez.
- O estado é por processo do worker e zera ao reiniciar ou reciclar (D-71). O reagendamento fica
  no banco: depois de reiniciar, as pendentes de um destino ruim não voltam todas de uma vez, e
  a reserva não precisa varrê-las. O destino é testado de novo e, se ainda falha, volta a recuar.
- Retry manual (`/retry`, `/replay`, `/v1/bulk/retry`) no `serve` testa o destino de novo na
  hora, sem esperar o recuo: o operador costuma pedir depois de o cliente corrigir o endpoint.
  Com `api` e `worker` separados, a API não alcança a memória do worker, e o destino é testado
  no fim do recuo (no máximo `HOST_BACKOFF_MAX_SECONDS`).
- Destinos `test://` (D-45) ficam fora. `HOST_DEGRADE_AFTER` (1) é o número de falhas seguidas
  para degradar; `0` desliga e volta ao comportamento da 1.4.0.
- Fica valendo a sinalização que já existia (`destination_failing`, `client_failing`, relatório
  por cliente); a métrica `mensageiro_degraded_hosts` e o log (`destino ... degradado` e
  `normalizado`) mostram o estado do worker.

Também desta versão:

- **Filho sai quando o supervisor morre** (issue #24, R1). Com `kill -9` no supervisor (D-71), o
  filho continuava atendendo, dono da porta e do SQLite; fora do Docker, uma nova instância
  achava a porta ocupada ou abria o mesmo banco junto. O filho confere o processo pai a cada
  segundo e, se ele sumiu, para de forma ordenada (D-69).
- Avaliado e **não adotado** da issue #24:
  - B2, retentar menos por padrão (`MAX_ATTEMPTS`) e encerrar cedo erro "permanente" (4xx, TLS,
    NXDOMAIN, destino bloqueado): a 1.2.0 (D-59) já decidiu manter os padrões, e a D-57 manda
    seguir a política de retentativa; o destino pode voltar. Com a D-72, um destino fora recebe
    um envio por vez, com recuo, em vez de um por chave. Quem quiser menos tentativas usa
    `MAX_ATTEMPTS` ou `delivery.max_attempts` por PUT.
  - B3, slowloris de cabeçalho direto no uvicorn: a defesa continua no proxy (D-70 e os
    Caddyfiles), e o compose não expõe a porta do app.
  - Justiça entre `user_id` na reserva: a D-72 resolve o caso medido (destinos que travam); um
    cliente com muitos pedidos para destinos saudáveis não segura vaga além do tempo de resposta.
  - Recusar `user:senha@` na URL: é como se manda Basic Auth para um webhook do n8n.
  - `CONCURRENCY` maior por padrão: as entregas que esperam gravação ficam em memória até
    `2 × CONCURRENCY`, com o payload; o padrão segue 32.

## Painel moderno sem build (versão 1.6.0)

**D-73. O painel usa só recursos nativos de navegadores de 2025 em diante.** Complementa D-26 (um
HTML, sem build nem dependências, CSP `default-src 'self'`): `<dialog>` para confirmações e para a
gaveta de detalhe, popover para o aviso de resultado, `light-dark()` e `color-mix()` para os temas,
`AbortController` para que uma consulta nova cancele a anterior. Navegadores antigos ficam de fora
de propósito; a API continua servindo qualquer cliente (D-21).

- Nenhuma mudança de backend para o painel: mesmas rotas, mesma CSP, mesma carga (saúde, alertas e
  grupos a cada 10 s, uma consulta por vez, nada com a aba escondida). O relógio de "atualizado
  há" só muda texto.
- Ação destrutiva pede confirmação numa caixa de diálogo com a contagem (`dry_run`) e a nota da
  auditoria; `confirm()`, `prompt()` e `alert()` saem do painel.
- O detalhe aberto entra no fragmento (`open=<chave>`), como os filtros (D-31). Continua fora do
  servidor e dos logs.
- O tema escolhido fica no `localStorage` (`mensageiro.tema`), como o token (D-26).
- `scripts/screenshots.py` virou também o teste de ponta a ponta do painel: além dos prints,
  confere chips de filtro, URL do detalhe, confirmação com nota chegando à auditoria, tema,
  modo somente leitura e que a página não estoura a largura no celular. Qualquer erro no console
  do navegador falha o job de prints do PR.

## Link de análise e classe do erro (versão 1.7.0)

**D-74. Um link público por dia, anonimizado, leva os dados de produção para diagnóstico.** Para
uma IA ou o `scripts/backtest.py` avaliarem o serviço sem acesso ao servidor nem ao token. Opt-in:
`MENSAGEIRO_ANALYSIS_LINK=true`.

- **Token sem tabela:** `anl_` + HMAC do dia UTC e do número de trocas do dia, com uma chave
  derivada da primeira chave de criptografia. Vence à meia-noite UTC. "Trocar o link de hoje"
  grava uma linha na auditoria (`analysis_link_rotate`), e a contagem dessas linhas entra no
  HMAC: o link anterior para na hora, em todos os processos, sem migration.
- **O que sai:** agregados (por dia, por hora, carga, destinos, clientes, configuração da
  política) e eventos por tentativa, revisão e chave, paginados por id. **O que não sai:**
  payload, secret, chave, URL, labels, nome de evento, `user_id`, texto de erro e corpo de
  resposta. Destinos, clientes e chaves viram apelidos estáveis (HMAC); o erro vira a classe.
  Alertas que levam host ou `user_id` no id saem só com o tipo e o apelido. O `user_id` de teste
  fica fora dos agregados.
- **Controle de uso:** limite por IP de `SHARE_RATE_LIMIT_PER_MINUTE`, cabeçalhos do painel
  compartilhado (D-44), token mascarado no log de acesso. Cada acesso vai para o log; o primeiro de
  cada IP no dia, para a auditoria (`analysis_link_view`, persiste entre reciclagens, D-71). Mais de
  `ANALYSIS_LINK_MAX_IPS` (3) IPs no dia levantam o alerta `analysis_link_misuse`.
- **O documento se explica:** `GET /analysis/{token}` devolve Markdown com o que é o serviço, o
  que foi omitido, os endereços dos dados, o dicionário de campos, os destaques e perguntas
  sugeridas. Basta colar o link numa IA.
- **Barato:** o resumo fica em cache (`ANALYSIS_CACHE_SECONDS`, 600 s) e as consultas usam os
  índices existentes; os eventos respeitam a retenção das tentativas (15 dias).
- **Backtest:** o contrafactual usa a observação real mais próxima no tempo (da mesma revisão,
  depois do mesmo destino, só falhas do servidor) dentro de um raio; sem observação, a entrega fica
  inconclusiva. O cenário com a política atual precisa reproduzir o desfecho real (≥ 95%) para os
  outros cenários valerem.

**Classe do erro.** O texto livre de `last_error` vira uma categoria estável: `http_429`,
`http_410`, `http_3xx`, `http_4xx`, `http_5xx`, `http_outro`, `timeout`, `bloqueado`, `dns`, `tls`,
`conexao`, `outro`. A mesma regra existe em Python e em SQL (`errorclass.py`, testada nos dois
bancos) e aparece no detalhe (`attempt_log[].error_class`), no relatório de falhas (coluna nova,
a última do CSV para não deslocar as outras), nos grupos (`by=error_class`) e no link de análise.
Só leitura: a classe não muda a política de retentativa (D-59 continua valendo).

Também desta versão: `avg_delivery_lag_seconds` por grupo, `degraded_hosts` no resumo (só no modo
`serve`, onde o worker está no mesmo processo), versão no cabeçalho do painel e o trecho da
resposta do destino visível no detalhe.

**D-75. Tudo em português, sem mistura de idiomas; i18n adiada.** Confirma a regra do
`CLAUDE.md` ("documentação e mensagens em português") depois da revisão de testes da 1.7.0, que
propôs painel e API em pt-BR e inglês. A produção é em português e ninguém pediu outro idioma;
um catálogo de traduções tocaria ~300 textos do painel, 29 erros da API e os alertas persistidos
(que exigiriam migration), com risco de regressão sem ganho medido. O problema real era a
**mistura**: textos do FastAPI e do navegador em inglês no meio do português. Fica assim:

- **Erros da API.** O `422` passa a ter o mesmo formato dos outros erros: `error:
  "validation_error"` e `message` em uma linha (ex.: `parâmetro since: campo obrigatório`).
  `detail` continua com a lista do FastAPI, mesma estrutura (`type`, `loc`, `msg`...), só o `msg`
  traduzido (D-53). Tipo de erro desconhecido vira `valor inválido (<tipo>)`. No lote
  (`/v1/webhooks:batch`), o item recusado ganha o mesmo `message`. Os textos padrão do Starlette
  (`404` de rota inexistente, `405`) saem em português em `message` e `detail`. Os códigos em
  `error` não mudam: quem quiser outro idioma traduz a partir deles.
- **Painel.** Datas sempre em pt-BR, no fuso do navegador (o fuso aparece ao passar o mouse na
  versão, e no rodapé do painel compartilhado). A validade do link de análise mostra também a
  hora em UTC. Severidade, resultado da tentativa e tipo de revisão aparecem traduzidos; códigos
  técnicos (`error_class`, ações da auditoria) continuam como códigos.
- **Plural** nos alertas e no log ("1 webhook expirou").
- **Pequenos da mesma revisão:** alerta com texto longo sem espaço quebra a linha no celular, em
  vez de alargar a página; ícone embutido nos painéis e `GET /favicon.ico`; a página de link
  inválido do painel compartilhado tem estilo e `lang`; "Aguardando (total)" deixa claro que
  inclui as retentativas, e "Mais recentes" não repete o que já está em "Precisam de atenção";
  os eventos do link de análise trazem `gerado_em`, e o documento avisa que o resumo pode estar
  até `ANALYSIS_CACHE_SECONDS` atrás; o `scripts/backtest.py` explica o erro (link vencido,
  serviço fora, pasta incompleta) e sai com código 1, em vez do traceback.
- **Verificado, sem mudança:** `kill -9` de um worker com envios em andamento (PostgreSQL, 1 API
  e 3 workers, 600 chaves). As reservas do worker morto voltaram em ~40 s (`TIMEOUT_SECONDS` +
  `LEASE_MARGIN_SECONDS`) e todas as 600 foram entregues, com `attempts=1`, sem perda: a
  tentativa interrompida não conta. A espera vista na revisão era a fila drenando nos workers que
  sobraram. Documentado em `operacao.md`.
- **Avaliado e não adotado:** banimento automático desligado por padrão (já recusado, D-58 e
  D-68); encerrar a retentativa em `4xx` (decidir com o `scripts/backtest.py` sobre dados de
  produção, cenário `encerrar_no_4xx`); mudar `MAX_RSS_MIB` (sem medição que mostre o teto);
  aviso ao compartilhar um `user_id` sem entregas (mudaria a resposta de `POST /v1/shares`).

## Análise para humanos e agentes (versão 1.8.0)

**D-76. A análise ganha um contrato versionado e evidências explícitas.** Amplia D-74 com
`schema_version`, dicionário em `schema.json`, cobertura desconhecida explicitamente, amostras,
denominadores, comparação com a janela anterior e achados determinísticos. A retenção impede
prometer histórico completo. O corte da paginação fixa a janela temporal, sem prometer snapshot
transacional entre requisições. Filtros aceitam somente apelidos HMAC e classes de erro.
O painel e o resumo compacto usam a mesma autorização diária, auditoria e limites existentes.

**D-77. Agentes descobrem e validam antes de operar.** `/agents.md` explica o contrato e
`/v1/info` indica os recursos. `POST /v1/webhooks/{key}/validate` reaproveita as validações do PUT
e exige o mesmo papel completo. Não grava pedidos nem faz conexões ao destino. O resultado
informa limites da validação. Erros ganham orientação aditiva para repetição da chamada à API.

**D-78. Release automático de versão nova na main.** Amplia D-56. Um push na main com versão
sem tag inicia o release existente, incluindo CI, atualização, benchmark, publicação multiarch
e atestado. Versão já publicada pula os jobs. Disparo manual e por tag continuam disponíveis.
A concorrência serializa releases e a tag aponta para o commit verificado.

## Aplicações na versão 1.9.0

**D-79. A credencial identifica a aplicação.** IPs de saída podem ser compartilhados ou mudar.
A aplicação 1 mantém as credenciais de ambiente, os dados e os links existentes. A migração
0007 substitui a unicidade da chave e do usuário de links por unicidade dentro da aplicação.
O contexto da requisição delimita consultas. O pedido carrega o identificador explicitamente
no escritor e no spool para continuar correto mesmo em lotes de várias origens. A autenticação
de tokens gerenciados consulta o banco a cada requisição para respeitar revogações.
O identificador da aplicação participa do HMAC da análise e dos apelidos, mantendo o formato
anterior para a aplicação 1. Alertas operacionais e limites de entrega por destino são globais.

**D-80. Prevenção por aplicação na 1.10.0.** Mantemos o banco compartilhado e a origem estável
durante troca de credenciais. O monitor opcional acompanha publicações na transação de escrita,
uma atualização condicional por origem no lote. A retenção curta do usuário de teste se aplica
à origem padrão. O diagnóstico usa amostras limitadas, cache e comparação de duas partes da
janela com uma referência histórica. A rota pública omite dados de infraestrutura e credenciais.
Os planos de consulta em tabelas temporárias com 20 mil linhas indicaram vantagem do índice
composto para filtros de uma origem entre dez. Adiamos o índice extra porque a consulta de
diagnóstico agrupa todas as origens e cada alteração na fila teria mais um índice para manter.

**D-81. Supervisão com acesso mínimo.** A credencial de supervisor tem ciclo de vida
independente dos publicadores. Apenas rotas explicitamente permitidas recebem seu escopo.
O primeiro cliente MCP é um processo STDIO opcional com SDK isolado e destino fixo.
O [plano de supervisão](supervisao.md) registra entregas, limites e próximas etapas.

## Destinos: cabeçalhos adicionais e pausa (versão 1.14.0)

**D-82. O operador cadastra o destino; sem cadastro, nada muda.** *Ajustes: D-83 e D-84.* Alguns clientes exigem uma
chave combinada num cabeçalho e respondem `403` sem ela. A origem não precisa saber disso: o
cadastro fica no Mensageiro, por aplicação (D-79), na aba **Destinos** ou em `/v1/destinations`.

- **Padrão de URL com `*`.** Host (`sistema.cliente.com`), host e caminho
  (`sistema.cliente.com/cliente-a/*`) ou URL inteira. Sem caminho, vale para o host todo. Host e
  caminho são comparados separados: `*.cliente.com` não alcança `https://outro.com/x.cliente.com`.
  Se dois cadastros alcançam a mesma URL, valem os cabeçalhos do mais específico (mais caracteres
  fixos). `test://` (D-45) só entra num padrão que comece com `test://`.
- **Até 3 cabeçalhos, somados aos do Mensageiro.** O valor cadastrado vai como está. Se o nome
  coincide com um cabeçalho do Mensageiro, vale o cadastrado, uma vez só; um `Authorization`
  cadastrado vale mais que o `usuario:senha@` da URL. Entram também na exportação (D-17), que
  promete requisições prontas.
- **Ao salvar, as pendentes alcançadas são antecipadas.** Sem isso, uma entrega recusada com `403`
  esperaria até 6 h pela próxima tentativa para levar a chave.
- **Os valores ficam em texto puro no banco e no painel**, por escolha do operador: é ele quem
  combina o valor com o cliente e precisa consultá-lo. Só o token completo os lê (D-28), e a
  auditoria (D-18) registra só os nomes. Quem tem o banco ou o backup lê os valores.
- **Pausa manual.** Complementa D-09, que segue sem pausa *automática*. As pendentes saem da fila
  (`next_attempt_at` e `expires_at` nulos) e o prazo que restava fica guardado: a pausa não gasta
  prazo. Pedidos novos continuam aceitos (D-03) e são segurados. Um envio já reservado termina.
  Ao retomar (à mão ou na data marcada), voltam com o prazo que restava, no mínimo 1 minuto.
- **Por que guardar na linha e não filtrar na reserva:** a consulta da reserva fica igual para
  quem não pausa nada, e milhares de pausadas não ficam na frente dela.
- **Alertas.** Pausadas ficam fora de `stuck_pending`, `delivery_lag`, `expiring_soon`,
  `destination_failing` e `client_failing`; `destination_paused` avisa depois de 24 h.
  `destination_failing` diz quando a recusa é `401` ou `403`, e aponta o cadastro.
- **Lote de expiradas.** `POST /v1/bulk/retry` aceita `status=expired`, com outro filtro (D-16).
  Sem pedir, continua só com as pendentes.

**D-83. A consulta lê só o que precisa, e a pausa vale desde a chegada (versão 1.14.1).**

- **Janela primeiro.** O filtro por aplicação (D-79) casa com todas as linhas quando há uma
  aplicação só, e o SQLite o escolhia como ponto de partida. As tentativas da janela são filtradas
  por `EXISTS`, a partir da data. Onde o índice da aplicação atrapalha, o filtro vai como
  `source_id + 0`, que o SQLite não usa como índice; o resultado é o mesmo. No PostgreSQL o plano
  já era bom e nada muda.
- **Com uma aplicação só**, a contagem por status do resumo dispensa o filtro (SQLite, na mesma
  transação em que confere que não há outra). Com duas ou mais, o filtro volta sozinho.
- **Pedido para destino pausado já entra segurado**, na transação do `PUT`, do lote, do `/retry` e
  do `/replay`. A reserva continua segurando o que escapa: falha de um envio que estava em voo e
  revisão nova que espera esse envio (D-47).
- **Manutenção da pausa.** Enquanto os cadastros não mudam, cada rodada só procura o que falta
  segurar. A fila inteira é relida quando um cadastro muda e, por garantia, a cada 5 minutos.
- **Situação `paused`.** Pausada não é "aguardando" nem "em retentativa": não sai até a retomada.
  O painel compartilhado com o cliente continua mostrando a situação anterior: a pausa é um
  assunto do operador.
- **`Content-Length` e `Transfer-Encoding` não podem ser cadastrados.** Ajusta a D-82, em que o
  valor cadastrado sempre vale: esses dois descrevem o corpo de cada envio, e um valor fixo faz
  todos falharem. Os outros nomes continuam livres.

**D-84. Destino é uma unidade de operação: link, pausa em lote e lotes até o fim (versão 1.15.0).**

- **Link compartilhado por destino.** Complementa a D-44, com as mesmas regras: um link ativo por
  padrão, só o hash do token no banco, só leitura, sem payload, URL completa nem secrets. Usa os
  padrões da D-82, mas não exige o cadastro. **Mostra os pedidos de todos os clientes** daquele
  destino, com as chaves: a tela avisa antes de gerar. O link por `user_id` continua mostrando só
  aquele cliente. A página mostra o padrão sem a query, que pode ter um token.
- **O filtro do link é a mesma regra da pausa**, escrita em SQL: primeiro os hosts, pelo índice, e
  só então porta, esquema e caminho. Um teste compara as duas em centenas de padrões, nos dois
  bancos.
- **Pausar e retomar em lote.** Por ids, por padrões ou pelos dois, com um motivo e uma data de
  retorno. É uma transação: ou todos mudam, ou nenhum. Pausar um padrão que não existe o cadastra,
  sem cabeçalhos; ao retomar, o cadastro fica. No painel, a aba Webhooks pausa o destino filtrado.
- **Ação em lote vai até o fim.** `limit` protege uma chamada, não o resultado: parar em 10 mil sem
  avisar deixava pendentes para trás. A resposta diz quantas faltam, e o cursor continua. Ele segue
  a ordem dos ids e não volta: antecipar de novo as que falharam no meio do lote não teria fim.
- **Porta padrão e acento.** `cliente.com:443` vale para `https://cliente.com/`, porque a URL é
  gravada sem a porta padrão; `café.com.br` e `xn--caf-dma.com.br` são o mesmo host. Ajusta a D-82:
  antes, esses cadastros eram aceitos e nunca alcançavam nada.
- **Limpeza por marca d'água.** Cada rodada procura só o que venceu desde a anterior. A tabela
  inteira é relida no início do processo e uma vez por hora, para o que tenha escapado. A procura
  acontece antes de abrir a escrita.
- **Agrupamento sem filtro lê a tabela em sequência** (SQLite, uma aplicação só). Os números são os
  mesmos; excluir as compactadas seria mais rápido e mudaria os totais.
- **Link de análise em fluxo.** O resumo (D-74) lê o período linha a linha e guarda só as contas. A
  resposta não muda.

**D-85. O destino pode ter um secret de assinatura próprio (versão 1.16.0).** Substitui a parte da
D-41 que deixava o secret por cliente só com a origem: sem um `secret` no PUT, cada chave tem o seu,
e o cliente não tinha um valor único para validar.

- **Soma, não substitui.** O envio leva uma assinatura por secret, a do destino primeiro. Quem já
  valida pelo secret da chave continua validando. Sem secret no destino, nada muda.
- **Aplicado na reserva**, como os cabeçalhos da D-82: vale para as pendentes e para a próxima
  tentativa. Usa o cadastro mais específico **que tem secret**; um cadastro só com cabeçalhos ou
  pausa não esconde o secret de um mais geral.
- **Troca com carência** (`SECRET_ROTATION_GRACE_SECONDS`, 1 dia): os dois assinam juntos. Gerar ou
  trocar não antecipa as pendentes: o cliente ainda precisa configurar o lado dele.
- **Se o secret do destino não decifra**, o envio sai com a assinatura da chave e o erro vai para o
  log. Expirar a fila inteira do destino (D-63) seria pior: quem confere recusa e recebe de novo.
- **Cabeçalho cadastrado `webhook-*` e secret não convivem** no mesmo cadastro: o cabeçalho
  invalidaria a assinatura.
- **Link de uso único para entregar o secret.** Um ativo por destino, de 1 a 168 horas (padrão 72),
  só o hash do token no banco. O token vai no fragmento da URL, que o navegador não envia: não fica
  em log de proxy nem de servidor. O secret só sai num `POST` do botão, então a prévia de um
  aplicativo de mensagens não gasta o link. Trocar ou desativar o secret derruba o link. A abertura
  vai para a auditoria com o IP; se o cliente diz que não abriu, o secret deve ser trocado.
- **Conferência sem gravar nada.** Testa os erros conhecidos e diz qual foi. Pelo link, só depois de
  aberto e até ele vencer.
- **Só o token administrativo** lê, gera ou troca o secret. Leitura, publicação, supervisão e o link
  de análise não alcançam. A lista de destinos diz apenas se há assinatura (`signed`).
- **`warnings` na resposta de publicação.** Conteúdo repetido segue sem trocar o `secret`, como
  antes, mas agora a resposta diz isso.
- **Chave simétrica.** Assinatura com chave pública dispensaria entregar um segredo, mas poucas
  bibliotecas Standard Webhooks a validam hoje. Fica para quando houver suporte.

**D-86. O serviço se recupera sozinho do que dá para recuperar, e diz o que fazer no resto (versão
1.17.0).** Cada item saiu de uma falha provocada na 1.16.0 e tem um teste; matar, travar, encher o
disco, corromper o banco e derrubar o destino rodam no CI contra o processo de verdade.

- **Vigia do processo.** A D-71 já repunha o processo que morre; o que travava ficava no ar sem
  atender. Agora o filho manda um sinal de vida ao supervisor, e depois de `WATCHDOG_SECONDS` (30 s)
  em silêncio ele é trocado. As pilhas das threads vão antes para o log, e a troca, para a auditoria
  (`process_restart`). O silêncio é contado em conferências, não pelo relógio: uma máquina suspensa
  não derruba o serviço ao voltar. A partida não conta, porque uma migração pode demorar.
- **Destino que volta puxa a própria fila.** Complementa a D-72. O recuo de cada chave vai até 6 h, e
  o destino podia estar no ar há horas com pedidos esperando. A primeira resposta normal antecipa as
  que falharam por culpa do servidor (sem resposta, `5xx` ou `429`), a no máximo 10 por segundo, para
  não derrubar quem acabou de voltar. As recusadas com `4xx` seguem a própria agenda. Um destino que
  oscila espera de 5 min a 6 h entre uma antecipação e outra.
- **Depois de confirmada, a entrega não espera nada antes de ser gravada.** A antecipação só acontece
  depois da gravação do resultado: qualquer espera entre as duas abre espaço para reenviar.
- **Spool sem reinício.** Depois de um disco cheio ou de um arquivo danificado, o spool reabre
  sozinho; o arquivo danificado é guardado ao lado, nunca apagado. O que não pôde ser gravado recebe
  `503` com `Retry-After`, nunca `500`.
- **Manutenção em passos independentes.** Um passo que falha não impede os outros: antes, um erro na
  limpeza deixava o serviço sem backup. O alerta `maintenance_failed` diz qual passo falhou.
- **Banco corrompido é avisado, não consertado.** `mensageiro restore` confere a cópia, mostra o que
  seria restaurado e só troca com `--sim`; o banco atual é guardado. Restaurar descarta o que
  aconteceu depois da cópia, e essa escolha é de quem opera. Ele recusa com o serviço no ar.
- **O corpo da resposta não segura a vaga.** O código HTTP decide o resultado. O trecho guardado para
  diagnóstico espera até 1 s no sucesso e 3 s na falha.
- **Parâmetro desconhecido em ação em lote é recusado (`400`).** `dryrun=true` era ignorado e
  abortava de verdade. Muda o comportamento para quem já mandava um parâmetro inútil: a D-53 permite,
  porque a chamada fazia algo diferente do pedido. As consultas respondem como antes e avisam em
  `warnings` (ou no cabeçalho `x-mensageiro-aviso`, em CSV e NDJSON).
- **`explanation` no detalhe do pedido.** Uma frase para pessoas e um `code` estável para programas.
  Nunca repete o texto que veio do destino: ele é dado de terceiro.
- **Erro de configuração em uma frase, sem traceback.** Um defeito do próprio código continua com
  traceback, porque aí ele é útil. Valor de chave ou senha nunca aparece na mensagem.

**D-87. A fila grande de um cliente não pesa sobre os outros (versão 1.18.0).** Ajusta a D-72 e a
D-86 (reagendamento) e a D-54 (backup). Com 50 mil pedidos presos num destino fora do ar, cada falha
dele regravava a fila inteira, e cada reserva passava por ela para chegar aos outros clientes.

- **Reserva destino por destino.** Com mais de 200 vencidas nos destinos a pular, a reserva salta de
  um destino para o seguinte no índice `ix_webhooks_queue` (só pendentes), em vez de ler a fila linha
  a linha. A ordem de escolha é a mesma. No caso comum, a busca continua a de antes.
- **No SQLite, o índice é indicado na consulta (`INDEXED BY`).** Sem estatísticas, num banco novo, o
  SQLite preferia o índice antigo, que passa pela fila inteira.
- **Fila grande é espalhada, não regravada.** Com mais de 500 pedidos esperando, eles são
  distribuídos pelo tempo em que o destino já está fora (até 6 h), em vez de ir todos para o fim do
  recuo. A falha seguinte só alcança os que venceram no intervalo, e sempre há algum vencendo para
  testar o destino. O prazo é respeitado: se o espalhamento passaria dele, vale o recuo de antes. Até
  500, nada muda.
- **Na volta, os nunca tentados saem já.** Só o recuo os adiou, e quem protege o destino é
  `PER_HOST_CONCURRENCY`. Os que já falharam continuam a 10 por segundo, ou mais rápido quando são
  mais de 6 mil, para que todos saiam em até 10 min.
- **Transações de até 5 mil linhas** no reagendamento, para não segurar as outras gravações.
- **O backup confere o espaço antes de copiar.** A cópia precisa caber e deixar livre 10% do tamanho
  dela, no mínimo 16 MiB. Se não cabe, as automáticas mais antigas são apagadas, só o necessário; a
  mais recente fica sempre. Se nem assim couber, nenhuma é apagada, a cópia não começa e o alerta
  `backup_failed` diz o que falta. Antes, ela ocupava o resto do disco para só então falhar. Guardar
  menos cópias que `BACKUP_KEEP` é melhor que parar de fazê-las.
- **Parado, o banco é um arquivo só.** O desligamento normal junta o `-wal` ao `.db`. Se outro
  processo está usando o banco, desiste em 1 s: nada se perde, porque o `-wal` continua valendo.
- **Ações do CI fixadas pelo commit.** Uma tag pode ser trocada por quem publica a ação, e o release
  tem permissão de publicar imagem. O Dependabot segue propondo as novas versões.

**D-88. Entrega alinhada ao padrão do mercado, e checkpoint sem gravação junto (versão 1.18.1).**
Substitui o padrão de códigos da D-07. Saiu de uma pesquisa das práticas de quem envia webhooks,
conferida contra o nosso código.

- **Qualquer `2xx` confirma, por padrão.** É o que dizem a especificação Standard Webhooks, a Stripe,
  o GitHub e a Shopify. Com só `200`, um destino que respondia `204` recebia o mesmo webhook 32 vezes
  em 7 dias e o pedido terminava expirado. Quem definiu `SUCCESS_STATUS_CODES` ou
  `success_status_codes` não muda. Contraria a letra da D-53, mas o comportamento antigo era repetir
  o que já tinha sido aceito.
- **Checkpoint do SQLite com a trava de gravação.** Até a 3.51.2, o SQLite pode corromper o banco
  quando um checkpoint coincide com uma gravação de outra conexão (`sqlite.org/wal.html`, "WAL-reset
  bug"). É raro, mas a imagem usa a 3.46.1 do Debian, e o nosso checkpoint periódico rodava ao lado
  das gravações. Agora ele entra na fila de escrita e segura a trava do arquivo, o que também afasta
  outro processo. Sobra uma brecha: o checkpoint automático de um **segundo processo** que grava no
  mesmo banco (comando da CLI, worker separado). Ela só fecha com o SQLite corrigido.
- **Não trocamos o SQLite da imagem por conta própria.** Compilar ou trazer de fora tiraria do Debian
  as correções de segurança. `sqlite_version` em `/v1/info` mostra quando a correção chegar.
- **Conexão que o destino fechou enquanto estava ociosa: repete na hora, uma vez, em conexão nova.**
  Só quando a conexão era reaproveitada e caiu antes de qualquer resposta. O destino está no ar, e
  contar isso como falha atrasava o pedido em 1 minuto e deixava o destino degradado. Se ele chegou
  a receber o primeiro envio, o `webhook-id` é o mesmo (D-06).
- **O receptor guarda, responde e depois processa.** A orientação antiga, responder só depois de
  processar, levava quem demora a passar do prazo e receber repetido.
- **Ficou de fora, por escolha do dono:** limitar o tempo por endereço quando o destino tem mais de um
  IP e o primeiro não responde. Hoje o primeiro consome o prazo inteiro.
