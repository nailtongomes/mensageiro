# Histórico de versões

Formato baseado em [Keep a Changelog](https://keepachangelog.com/pt-BR/1.1.0/), com versões
[SemVer](https://semver.org/lang/pt-BR/). O processo de release está em
[`docs/release.md`](docs/release.md). Cada versão publica a imagem
`ghcr.io/nailtongomes/mensageiro:<versão>`.

Compatibilidade (D-53): dentro de uma versão maior, as rotas `/v1`, os cabeçalhos de entrega e
as variáveis de ambiente só ganham campos e opções novos. As migrations só avançam; voltar para
uma versão anterior exige o backup feito antes da atualização.

## [Não lançado]

## [1.18.1] - 2026-12-28

Entrega alinhada ao padrão do mercado (D-88). Sem migração.

**Atenção:** qualquer resposta `2xx` agora confirma a entrega por padrão; antes, só `200`. Quem definiu
`MENSAGEIRO_SUCCESS_STATUS_CODES` ou `success_status_codes` não muda.

### Alterado

- `MENSAGEIRO_SUCCESS_STATUS_CODES` aceita `2xx`, que vale por 200 a 299 e é o novo padrão.
- As instruções para o cliente (`/assinatura` e `/assinatura.md`) dizem para guardar o webhook,
  responder dentro do prazo e processar depois.
- `sqlite_version` em `GET /v1/info`.

### Corrigido

- Destino que responde `201`, `202` ou `204` não recebe mais o mesmo webhook até o prazo acabar.
- A manutenção do SQLite não coincide mais com gravações. Nas versões anteriores ao 3.51.3, essa
  coincidência pode, em casos raros, corromper o banco.
- Uma conexão ociosa que o destino acabou de fechar não conta mais como falha: o envio é repetido na
  hora em conexão nova.

## [1.18.0] - 2026-12-27

A fila grande de um cliente não pesa sobre os outros (D-87). Tem uma migração (um índice novo),
aplicada ao iniciar.

### Alterado

- **Destino fora do ar com muitos pedidos:** a fila dele não atrasa mais a entrega dos outros
  clientes, e cada nova falha não regrava mais a fila inteira.
- **Quando esse destino volta**, os pedidos que ainda não tinham sido tentados saem em seguida. Os que
  já falharam continuam no ritmo de 10 por segundo, ou mais rápido se forem mais de 6 mil.
- Dependências atualizadas (FastAPI, prometheus-client e ferramentas de desenvolvimento) e ações do
  CI fixadas pelo commit.

### Corrigido

- **O backup não enche mais o disco:** confere o espaço antes de copiar e, se faltar, apaga as cópias
  automáticas mais antigas, sempre mantendo a mais recente. Se ainda assim não couber, avisa sem
  gravar nada.
- A sobra de uma cópia interrompida não impede mais os backups seguintes quando o disco está cheio.
- Ao parar o serviço, as últimas gravações vão para o arquivo `.db`. Antes, quem copiava só ele podia
  perder os pedidos mais recentes, que estavam no `-wal`.

## [1.17.0] - 2026-12-27

Recuperação automática e menos atrito (D-86). Sem migração.

**Atenção:** as ações em lote (`/v1/bulk/*`, `/v1/export/handoff`, `/v1/ignored/release` e `dismiss`)
agora respondem `400` a um parâmetro que não existe. Antes ele era ignorado, e `dryrun=true` executava
a ação de verdade.

### Adicionado

- **Vigia do processo:** se o serviço trava, o supervisor registra onde ele parou e sobe outro. Ajuste
  em `MENSAGEIRO_WATCHDOG_SECONDS` (30; `0` desliga).
- **`mensageiro restore`:** confere o último backup, mostra o que seria restaurado e, com `--sim`,
  troca o banco SQLite guardando o atual.
- **Situação do pedido numa frase**, no topo do detalhe no painel e em `explanation` na API: por que
  ainda não chegou, desde quando o destino falha, quando é a próxima tentativa.
- Alertas `database_corrupt` e `maintenance_failed`, e o aviso `unknown_variable` para variável
  `MENSAGEIRO_` com nome errado.
- `warnings` nas consultas com parâmetro desconhecido.
- Testes com falhas reais no CI: processo morto, processo travado, disco cheio, banco corrompido e
  destino fora do ar.

### Alterado

- **Destino que volta puxa a fila:** os pedidos que esperavam até 6 h pela próxima tentativa saem em
  seguida, no máximo 10 por segundo.
- Resposta `200` com corpo lento não segura mais a vaga de envio até o tempo limite.
- Erros dizem o que fazer: `POST` no lugar de `PUT`, chave com barra, falta de `Content-Type`, token
  sem `Bearer`, e valores aceitos em `status`, `situation`, `reason` e `kinds`.
- Configuração inválida, banco corrompido e porta ocupada aparecem em uma frase, sem traceback.
- `postgres://` é aceito em `MENSAGEIRO_DATABASE_URL`.

### Corrigido

- O spool volta sozinho depois de um disco cheio ou de um arquivo danificado; antes, os pedidos
  recebiam `500` até reiniciar.
- Uma falha na limpeza não impede mais o backup, os alertas e o resto da manutenção.
- Se a tarefa que grava os resultados morre, o worker reinicia; antes, ele seguia enviando sem gravar.
- `503` traz `Retry-After` também nas rotas que não são de publicação.

## [1.16.0] - 2026-12-25

Assinatura por destino: um secret único para o cliente validar os webhooks (D-85). Tem uma
migração (colunas e tabela novas, instantânea), aplicada ao iniciar.

### Adicionado

- **Secret de assinatura por destino**, na aba Destinos: gerar, copiar, trocar e desativar. Vale
  para todos os envios que o destino alcança, inclusive os pendentes, sem mudar a aplicação de
  origem. A assinatura de cada chave continua indo junto: quem já valida não muda nada.
- **Link de uso único para o cliente**, com o secret, as instruções e exemplos em Python, Node.js e
  PHP. As instruções também ficam públicas em `/assinatura` e `/assinatura.md`.
- **Conferir uma assinatura:** cole os cabeçalhos e o corpo recebidos, e a tela diz o que está
  errado (JSON reformatado, secret usado como texto, resultado em hexadecimal, relógio fora da
  hora...). O operador usa no painel; o cliente, na página do link.
- `warnings` na resposta do `PUT`, do lote e da ingestão: avisa quando o `secret` enviado foi
  ignorado porque o conteúdo não mudou. Antes isso acontecia em silêncio.
- `signed` nos itens de `GET /v1/destinations` e `signature_guide` em `/v1/info`.

### Alterado

- O teste de destino e a exportação com `include_secret` usam o secret do destino, se houver.
- `mensageiro reencrypt-secrets` inclui os secrets dos destinos.

## [1.15.0] - 2026-12-24

Link compartilhado e pausa em lote por destino, otimizações e correções (D-84). Tem uma migração
(tabela nova, instantânea), aplicada ao iniciar.

### Adicionado

- **Link compartilhado por destino:** host, URL ou padrão com `*`. Mostra os pedidos de todos os
  clientes para ele, só leitura. Pelo filtro da aba Webhooks, pela aba Destinos, pela aba Links
  compartilhados ou por `POST /v1/destination-shares`.
- **Pausar e retomar em lote por destino:** seleção na aba Destinos, ou direto na aba Webhooks com
  o destino filtrado, sem cadastrar antes. Na API, `POST /v1/bulk/destinations/pause` e `/resume`.

### Otimizado

- **Link de análise:** não carrega mais o período inteiro na memória. Num banco grande, abrir o
  link fazia o serviço passar do limite de memória e se reciclar. A resposta é a mesma.
- **Limpeza automática:** a cada 30 s relia as já compactadas segurando a trava de escrita, e os
  `PUT` esperavam. Agora procura só o que venceu desde a última rodada.
- **Agrupamento do painel no SQLite:** cerca de 40% mais rápido sem filtro, com os mesmos números.

### Corrigido

- Abortar, reenviar expirados e tentar pendentes paravam em 10 mil sem avisar. O painel mostra o
  total e vai até o fim; a API informa `total`, `remaining` e `next_cursor`.
- Destino cadastrado com a porta padrão (`cliente.com.br:443`) nunca era alcançado: cabeçalhos e
  pausa eram ignorados em silêncio. O mesmo para domínio com acento quando a URL usa `xn--`.
- **Tentar pendentes agora** com o destino pausado só dizia "0 antecipadas". Agora diz quantas
  esperam a retomada.

## [1.14.1] - 2026-12-24

Otimizações e correções (D-83). Sem migração e sem opção nova.

### Otimizado

- **Resumo do painel no SQLite:** desde a 1.9.0, somar a última hora percorria todos os webhooks
  do banco. Agora lê só a janela pedida. O mesmo vale para o agrupamento por destino.
- Lista filtrada (código HTTP, label) e alerta `client_failing` no SQLite: não leem mais a tabela
  por um índice que casa com todas as linhas.
- Com um destino pausado, a manutenção não relê a fila inteira a cada rodada.

### Corrigido

- Cadastrar `Content-Length` ou `Transfer-Encoding` num destino fazia todos os envios dele
  falharem. O cadastro recusa os dois nomes, e um cadastro antigo com eles os ignora no envio.
- Com o destino pausado, `/retry` e `/replay` respondiam "sai agora". A resposta já vem com
  `paused: true`.
- Pedidos para um destino pausado já entram segurados: não contam mais como atrasados nem
  passam pela fila do worker.
- `situation` de uma pausada é `paused` (antes, `pending` ou `retrying`), na API, nos filtros, nos
  grupos e no painel. `pending.retrying` do resumo não conta mais as pausadas.
- Painel: a aba Destinos se atualiza com o resto, e o cabeçalho no celular ocupa uma linha.
- Painel: **Abortar pendentes** e **Tentar pendentes agora** respeitam a situação filtrada. Antes,
  com "em retentativa" no filtro, alcançavam todas as pendentes.

## [1.14.0] - 2026-12-24

Cabeçalhos adicionais e pausa por destino (D-82). Sem cadastro, os envios não mudam.

### Adicionado

- **Aba Destinos** e `/v1/destinations`: até 3 cabeçalhos por destino, para o cliente que exige
  uma chave. O destino é um host ou URL, com `*` como curinga. Ao salvar, as pendentes alcançadas
  saem na hora com os cabeçalhos.
- **Testar destino:** envia um POST real de teste e mostra o código e a resposta.
- **Pausar e retomar** um destino, com motivo e data de retorno opcionais. Pedidos novos seguem
  aceitos, e o prazo de entrega não corre durante a pausa.
- Filtro por código HTTP (`status_code=403`) na lista, no CSV, nos grupos e nas ações em lote.
- **Reenviar expirados** em lote (`POST /v1/bulk/retry?status=expired&...`), com contagem antes
  (`dry_run=true`).
- Alerta `destination_paused` depois de 24 h de pausa (`ALERT_DESTINATION_PAUSED_SECONDS`).
- `paused` em cada webhook e em `pending` do resumo.

### Alterado

- `destination_failing` diz quando o destino recusou a credencial (401 ou 403) e leva ao cadastro.
- Pendentes de destino pausado ficam fora dos alertas de atraso, falha e prazo.

### Atualização

- Migração 0011 aditiva: tabela `destinations` e coluna `paused_left_ms` em `webhooks`. Atualize
  API e workers juntos; um worker antigo ignora cabeçalhos e pausas.
- Os valores dos cabeçalhos ficam em texto puro no banco e nos backups.

## [1.13.0] - 2026-12-20

### Corrigido

- Swagger UI envia o token Bearer nas rotas autenticadas. Em `/docs`, use **Authorize**
  e cole somente o token. Rotas públicas e a ingestão legada mantêm o acesso anterior.
- Ao emitir supervisores para uma aplicação inexistente ou desativada, o erro 404 orienta
  a consultar as aplicações ativas.
- O MCP preserva as orientações de erros 4xx e o prazo de `Retry-After`. A inicialização
  identifica a versão do Mensageiro. As 12 ferramentas indicam que são de leitura.

### Adicionado

- Recurso MCP `mensageiro://docs/agents.md` com o guia público da instância, incluindo
  o limite de 30 consultas por minuto por token de supervisor e processo.

Atualize o script MCP local junto com a imagem e reinicie o cliente. Sem migração de
banco desde 1.12.0 ou alteração dos contratos de publicação e entrega. Resolve #44.

## [1.12.0] - 2026-12-20

### Adicionado

- Perfil de supervisão de leitura, por aplicação ou global. O administrador emite e revoga
  credenciais com validade limitada. O servidor registra o uso e limita as consultas.
- Painel de supervisão em `/dashboard` com saúde, fila, sucesso inicial, vazão e estimativa de
  drenagem. O escopo global inclui alertas ativos e incidentes encerrados nos últimos 30 dias.
- API operacional e integração MCP local opcional via STDIO, com 12 ferramentas de leitura
  para diagnóstico. Veja [configuração e limites](docs/supervisao.md).
- Cenário opcional de benchmark de ingestão com supervisão simultânea.

### Atualização

- As migrações aditivas 0009 e 0010 criam tabelas de supervisores e incidentes encerrados.
  Nenhuma credencial é criada automaticamente. O histórico começa após a atualização.
- Preserve o banco e as chaves de criptografia antes de atualizar. Para voltar à versão
  anterior, restaure o backup correspondente. Atualize API e workers juntos.
- Os contratos de publicação e entrega e os tokens atuais permanecem válidos.
  O MCP é executado separadamente e não abre portas no serviço.

## [1.11.0] - 2026-12-13

### Adicionado

- Capacidades específicas em whoami e orientação de permissão nas recusas 403, preservando
  can_write, can_publish e as regras existentes. O painel explica o papel ao gerar tokens.

### Corrigido

- Prazo de 15 segundos nas consultas JSON do painel, com dados anteriores preservados e
  indicação de desatualização. Falhas de comunicação em ações indicam resultado incerto.
- Proteção contra submissões repetidas e cliques sintéticos duplicados nas ações do painel.
- Cliente FlaskHub aceita Retry-After numérico ou data HTTP e o preserva nas falhas de lote.

Sem migração de banco ou alteração das permissões de publicação.

## [1.10.0] - 2026-12-13

### Corrigido

- Alertas por cliente agora distinguem a aplicação. A retenção curta e as exclusões de teste
  deixam de atingir identificadores iguais em outros publicadores.
- O spool indica leituras incompletas e a origem de rejeições identificáveis.

### Adicionado

- Saúde por aplicação, tendências confirmadas em duas amostras, consumo e diagnóstico anônimo
  em JSON e Markdown. Cache de agregações e menos consultas no relatório histórico.
- Avisos de vencimento e rotação de credenciais, capacidade e progresso do spool e silêncio
  opcional do publicador.

### Atualização

- Migração 0008 aditiva, com monitor de silêncio desligado. CI testa atualização direta da
  1.8.0 e 1.9.0 nos dois bancos. Veja o [roteiro de atualização](docs/operacao.md).

## [1.9.0] - 2026-12-13

### Adicionado

- Aplicações no painel e na API, tokens de publicação, leitura e ingestão com rotação gradual.
- Isolamento de chaves, usuários, estatísticas e links por aplicação. O histórico, o spool antigo
  e as credenciais de ambiente continuam na aplicação padrão.
- Visão das últimas 24 horas com entregas recuperadas e tentativas extras.

### Atualização

- Faça backup e atualize todos os processos antes de cadastrar outro publicador. A migração 0007
  recria tabelas no SQLite. Veja a [troca gradual no FlaskHub](docs/integracao-flask.md).

## [1.8.0] - 2026-12-11

### Adicionado

- Contrato versionado e dicionário JSON para a análise compartilhada.
- Cobertura e limitações do histórico, amostras de percentis e denominadores explícitos.
- Corte temporal e filtros por apelidos e classe na paginação de eventos.
- Resumo compacto copiável, painel de análise e achados com evidências.
- Comparação de janelas equivalentes, incluindo latência por destino.
- Guia de agentes em `/agents.md` e descoberta em `/v1/info`.
- Orientação estruturada para erros e validação de pedidos sem gravação ou envio.
- Release automático ao entrar na main com uma versão ainda sem tag, após os gates existentes.


## [1.7.1] - 2026-12-11

Correções da revisão de testes da 1.7.0: tudo em português, sem mistura de idiomas (D-75). Sem
migration; a API só ganhou campos.

### Corrigido

- Erro de validação (`422`) no mesmo formato dos outros: `error: "validation_error"` e `message`
  em português (ex.: `parâmetro since: campo obrigatório`). `detail` mantém a lista do FastAPI,
  com o `msg` traduzido. Itens recusados em `/v1/webhooks:batch` também ganham `message`.
- `405` e `404` de rota inexistente em português ("método não permitido nesta rota").
- Plural nos alertas e no log: "1 webhook expirou".
- Painel no celular: alerta com texto longo sem espaço (ex.: `config_warning` com nome de
  variável) alargava a página; agora quebra a linha.
- Datas do painel e do painel compartilhado sempre em pt-BR, no fuso do navegador (antes seguiam o
  idioma do navegador, no meio de textos em português). Severidade, resultado da tentativa e tipo
  de revisão traduzidos.
- `GET /favicon.ico` respondia `404`; os painéis trazem o ícone embutido.
- Página de link inválido do painel compartilhado com estilo e `lang="pt-BR"`.
- `scripts/backtest.py` explica o erro (link vencido, serviço fora, pasta incompleta) e sai com
  código 1, em vez do traceback.

### Alterado

- Painel compartilhado: "Aguardando (total)" deixa claro que inclui as retentativas, e "Mais
  recentes" não repete o que já está em "Precisam de atenção".
- Link de análise: a validade mostra também a hora em UTC; os eventos trazem `gerado_em`, e o
  documento avisa que o resumo pode estar até `ANALYSIS_CACHE_SECONDS` atrás.
- `docs/operacao.md`: `LEASE_MARGIN_SECONDS` e o que acontece quando um worker morre no meio de
  envios (verificado com PostgreSQL e 3 workers: nada se perde, volta em ~40 s).

## [1.7.0] - 2026-12-07

Dados de produção para diagnóstico e backtest, sem acesso ao servidor (D-74). Sem migration;
a API só ganhou rotas e campos.

### Adicionado

- **Link de análise de hoje** (`MENSAGEIRO_ANALYSIS_LINK=true`): um link público que muda todo
  dia, com dados anonimizados (sem payload, URL, chave, `user_id` nem texto de erro). Copie no
  painel (aba Links compartilhados) e cole numa IA: a página explica os dados e sugere perguntas.
  Resumo em JSON e eventos por tentativa, revisão e chave, paginados. Botão **Trocar o link de
  hoje**, lista de quem abriu, auditoria do primeiro acesso de cada IP e alerta
  `analysis_link_misuse` acima de `ANALYSIS_LINK_MAX_IPS` IPs no dia. Rotas
  `GET /v1/analysis-link`, `POST /v1/analysis-link/rotate`, `GET /analysis/{token}`,
  `.../resumo.json` e `.../eventos.json`; comando `mensageiro analysis-link [--rotate]`.
- `scripts/backtest.py`: retrato da janela, contrafactual de políticas de retentativa com os
  dados reais e validação do cenário atual contra o desfecho real.
- Classe do erro (`error_class`: `http_5xx`, `timeout`, `dns`, `tls`...) no detalhe de cada
  tentativa, no relatório de falhas (coluna nova, a última do CSV) e nos grupos
  (`by=error_class`, "por classe do último erro" no painel).
- `avg_delivery_lag_seconds` em cada grupo de `/v1/stats/groups` (coluna "atraso médio").
- `degraded_hosts` em `/v1/stats/summary` e **Destinos degradados** no card Workers (modo `serve`).
- Versão no cabeçalho do painel; resposta do destino expansível no detalhe.
- Runbook de produção e roteiro de diagnóstico em `docs/operacao.md`.
- O comentário de prints no PR lista os arquivos gerados de verdade.

## [1.6.0] - 2026-12-07

Painel mais simples e moderno (D-73). Só o frontend mudou: sem migration, sem mudança na API e
nenhum arquivo Python do serviço alterado.

### Adicionado

- Confirmações em caixa de diálogo própria, no lugar de `confirm()`/`prompt()` do navegador: dizem
  quantos itens a ação alcança (pelo `dry_run`), têm campo de nota para a auditoria e botão
  vermelho nas ações destrutivas.
- Aviso único de resultado (sucesso ou erro) para toda ação, por cima até da gaveta aberta.
- Filtros ativos como chips removíveis; filtros menos usados em **Mais filtros**; seletores
  aplicam na hora.
- Detalhe do webhook numa gaveta modal (fundo escurecido, foco preso, `Esc` e clique fora fecham)
  e no fragmento da URL (`#...&open=<chave>`): dá para mandar o link de um item (D-31).
- Tema claro, escuro ou automático pelo botão do cabeçalho, guardado no navegador.
- Atalhos `/` (busca por chave) e `r` (atualizar); "atualizado há N s" no cabeçalho.
- Situação como selo colorido, chaves em fonte monoespaçada com botão de copiar, cabeçalho de
  tabela fixo e rolagem horizontal das tabelas no celular.
- Painel compartilhado com a mesma paleta e os mesmos selos (comportamento igual).

### Corrigido

- Trocar o filtro rápido podia mostrar o resultado da consulta anterior, que chegava por último.
  Agora a consulta nova cancela a anterior.
- Clicar num indicador sem ação mostrava um aviso de erro.
- Botões de ação ficam desabilitados enquanto a ação roda (sem clique duplo em abortar ou
  exportar).

## [1.5.0] - 2026-12-06

Isolamento por destino (D-72, issue #24). Sem migration e sem mudança de contrato.

### Adicionado

- **Destino que falha perde prioridade até normalizar** (D-72): falha do servidor (sem
  resposta, `5xx`, `429`) deixa o destino degradado, com um envio por vez e um recuo que dobra a
  cada falha seguida (5 s até 5 min; `Retry-After` alonga até o teto). As pendentes dele vão para
  o fim do recuo, sem gastar tentativa, e as dos outros destinos passam na frente. Os degradados
  juntos usam no máximo 25% das vagas. A primeira resposta normal devolve o destino ao normal.
  Destino novo recebe um envio por vez até a primeira resposta. Com 50 destinos que travam, as
  entregas saudáveis em 60 s foram de 0 para 1.198 de 1.200.
- `HOST_DEGRADE_AFTER` (`1`; `0` desliga), `HOST_BACKOFF_SECONDS` (`5`),
  `HOST_BACKOFF_MAX_SECONDS` (`300`) e `DEGRADED_HOSTS_SHARE` (`0.25`).
- Métrica `mensageiro_degraded_hosts`.

### Corrigido

- O processo filho do supervisor (D-71) continuava atendendo depois de um `kill -9` no
  supervisor, dono da porta e do SQLite. Agora ele percebe em ~1 s e para de forma ordenada.

## [1.4.0] - 2026-12-06

Eficiência e memória (D-71). Sem migration e sem mudança de contrato.

### Adicionado

- **Reciclagem do processo** (D-71): a API recicla depois de `MAX_REQUESTS` (50 mil, mais um
  sorteio de até `MAX_REQUESTS_JITTER`) requisições, o worker separado depois de
  `WORKER_MAX_DELIVERIES` tentativas, e qualquer processo acima de `MAX_RSS_MIB` (200 MiB). Usa o
  desligamento ordenado da D-69; no `serve`, um supervisor mínimo segura a porta e sobe o
  processo seguinte só depois que o anterior saiu. Nenhum pedido é recusado na troca (~1 s de
  espera), e a reciclagem espera o banco voltar quando ele está fora. `0` desliga cada limite.
- Métricas `mensageiro_process_rss_bytes` e `mensageiro_recycles_total{reason}`.
- `HTTP_KEEPALIVE_SECONDS` (75 s) e `GC_FREEZE` (`true`).
- Benchmark: perfil `soak` (`--profile soak --soak-minutes 30`), com RSS, PSS e inclinação em
  MiB/h.

### Corrigido

- **`502` esporádico atrás do Caddy**: o uvicorn fechava a conexão ociosa em 5 s, e o Caddy a
  reusava até 2 min. Agora o uvicorn espera 75 s, e os Caddyfiles fecham em 60 s.

### Alterado

- Worker parado não abre transação de escrita a cada segundo: confere com uma leitura se há
  entrega vencida (de 1,15 para 0,15 escrita por segundo).
- Reserva de entregas resolve cada política uma vez e lê só as colunas que usa (CPU da reserva
  no SQLite −20%).
- Manutenção, `/metrics` e `/v1/alerts` compartilham uma avaliação dos alertas (de 67 para 29
  consultas no SQLite quando os três coincidem).
- Painel e link compartilhado não consultam a API em aba escondida; atualizam ao voltar.
- Imagem com `MALLOC_ARENA_MAX=2`.
- No `serve`, o PID 1 do container é o supervisor `python -m mensageiro.recycle` (~15 MiB); o
  smoke do benchmark soma os dois processos em `rss_max_mib` e ganha `pss_max_mib`.
- A demo roda sem reciclagem.

## [1.3.0] - 2026-12-06

Estabilidade (D-63 a D-70) e a issue #22. Tem migration (`0006`: índice em
`revision_created_at` e coluna `alert_state.notified_severity`), aplicada na partida.

### Corrigido

- **Uma entrega com secret que não decifra travava todas as outras** (D-63), inclusive as novas.
  Agora ela vira `expired:undecryptable`, com alerta crítico `undecryptable`, e o `/retry`
  reabre depois de restaurar a chave.
- **Um destino com DNS lento atrasava as entregas de todos** (D-65): o worker fala com o banco
  por threads próprias.
- **PostgreSQL: deadlock entre o worker e a ingestão** (D-65), que mandava PUTs para o spool.
- **Reenvio do que já tinha sido entregue** enquanto a gravação do resultado estava em backoff
  (D-65).
- **PostgreSQL: conexão meio aberta pendurava o worker em silêncio** (D-65): keepalive, prazo de
  lock e de comando nas escritas do worker (`DB_STATEMENT_TIMEOUT_SECONDS`).
- **PostgreSQL: pool de conexões menor que o de threads** fazia o banco saudável parecer fora
  (PUTs no spool, leituras `503`).
- **SQLite: o checkpoint a cada 5 min travava as gravações por até 5 s**; agora é `PASSIVE`.
- **Desligamento passava de 30 s** e o Docker matava o processo com entregas em voo (D-69).
- **Partida com o banco fora entrava em laço de reinício** (D-69): tenta de novo por até 120 s.
- **Worker do `serve` que caía parava as entregas em silêncio** (D-67): agora é reiniciado, e
  `/ready` responde `503 worker_down` enquanto isso.
- **Tempestade de alertas**: alerta que oscila gerava dezenas de notificações (D-66).
- **Memória da observação de banimentos sem limite** (D-68).
- **Banimento manual sem efeito com `AUTH_BAN_MAX_FAILURES=0`** (D-68).
- **`/health` esperava atrás de leituras lentas** e o healthcheck falhava com o serviço saudável.
- **Caddy respondia `502` a cada reinício ou atualização**: agora espera até 30 s.
- **Slowloris derrubava a API sem token** (issue #22, D-70): prazos de leitura no Caddy e `408`
  para corpo que não chega.
- URL com espaço ou caractere de controle era aceita (`422` agora); surrogate solto mostrava o
  erro interno do codec.
- Resumo e alertas varriam as tabelas inteiras a cada 10 s por aba aberta do painel.
- Spool: erro de disco cheio aparecia no log como "no transaction is active".
- A imagem de uma release nova podia vir sem as correções do Debian (camada em cache).
- Testes do PostgreSQL instáveis (uma thread de um teste escrevia no seguinte).

### Alterado

- **SQLite com `synchronous=FULL` por padrão** (D-64): um `201` sobrevive a queda de energia.
  `SQLITE_SYNCHRONOUS=NORMAL` volta ao comportamento antigo.
- Alerta só é dado como resolvido depois de 5 min ausente (`ALERT_RESOLVE_SECONDS`), e a piora só
  notifica acima da gravidade já avisada (D-66).
- `/v1/stats/summary` e `/v1/alerts` com cache de 5 s (`STATS_CACHE_SECONDS`).
- Compose: `stop_grace_period` de 60 s (inclusive no PostgreSQL); no PostgreSQL, o worker usa o
  volume `api-data`. Caddyfiles com `lb_try_duration` e prazos de leitura.
- Trivy: erro da ferramenta não conta como vulnerabilidade; `timeout-minutes` em todos os jobs.

### Adicionado

- Variáveis `SQLITE_SYNCHRONOUS`, `DB_STATEMENT_TIMEOUT_SECONDS`, `STARTUP_DB_WAIT_SECONDS`,
  `HTTP_BODY_TIMEOUT_SECONDS`, `ALERT_RESOLVE_SECONDS` e `STATS_CACHE_SECONDS`.
- Alerta `undecryptable`; situação `expired:undecryptable`.
- Métricas `mensageiro_worker_running`, `mensageiro_worker_crashes_total` e
  `mensageiro_http_body_timeouts_total`.
- `/ready` com `worker`, `spool_pending` e `ingest_db_failure_at`.

## [1.2.1] - 2026-12-06

Revisão do serviço (D-60 a D-62). Sem migration. A 1.2.0 não chegou a ser publicada: a 1.2.1
a substitui como primeira imagem da série 1.x para produção.

### Corrigido

- **PostgreSQL: um NUL (`\u0000`) travava a ingestão** (D-60). Um `user_id`, `event`, URL ou
  label com NUL era tratado como banco fora: o pedido ia para o spool, a consolidação falhava
  para sempre e todo PUT seguinte do processo respondia `202` sem nunca ser aplicado. Agora o
  PUT recusa (`422`), erro de dado não conta mais como queda e a entrada que não entra vai para
  `rejected` sem segurar a fila.
- **PostgreSQL: resposta de erro com NUL parava o worker** (D-60). A gravação do lote de
  resultados falhava para sempre, inclusive as entregas boas de outros destinos. O worker pede
  resposta sem compressão, limpa o NUL e grava um a um quando o banco recusa o lote.
- **`event` com acento nunca era entregue** (D-60): o cabeçalho HTTP só aceita ASCII. O PUT
  recusa; pedidos antigos saem com o evento em percent-encoding.
- **`X-Forwarded-For` aceito de qualquer IP** (D-61), o que anulava a proteção da D-58 com a
  porta exposta. Nova variável `FORWARDED_ALLOW_IPS`, padrão loopback e redes privadas.
- **Compose do PostgreSQL sem `ENCRYPTION_KEYS`: nenhuma entrega saía** (cada worker gerava a
  sua chave). A variável passa a ser obrigatória nele.
- **Cancelar, abortar ou exportar durante o envio** liberava a reserva: a revisão seguinte podia
  sair fora de ordem e um `/retry` mandava a mesma mensagem duas vezes (D-62).
- Banco fora não chegava ao `ALERT_WEBHOOK_URL`; agora notifica depois de 60 s. Alerta que piora
  de aviso para crítico notifica na hora.
- Corpo sem `Content-Length` escapava do limite (`413`).
- Número gigante num filtro respondia `500` ou um falso `503` "banco indisponível"; agora `400`.
- O limite de `/share` contava todos os clientes como o IP do proxy.
- IP banido à mão com outra grafia (`2001:DB8::1`, `::ffff:...`) não pegava.
- Backup que falhava deixava uma cópia `.parcial` do tamanho do banco.
- `ALLOWED_HOSTS` e `ALLOWED_URL_SCHEMES` com maiúsculas recusavam todo PUT.

### Mudado

- Erros `401`, `403`, `404` e `429` também trazem `error` e `message` (o `detail` continua).
- Painel: erros aparecem num aviso, `Esc` fecha o detalhe e as linhas abrem pelo teclado.
- `deploy/.env.example` traz `COMPOSE_FILE`: `docker compose` rodado em `deploy/` pegava o
  compose de demonstração da raiz. Compose do PostgreSQL com `stop_grace_period` na API e
  limites no Caddy e no cloudflared.
- CI e release testam com PostgreSQL 17, como o deploy. Docs de release e desenvolvimento
  atualizados (`gh workflow run`), e um teste confere a tag da imagem nos compose e nos docs.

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

[Não lançado]: https://github.com/nailtongomes/mensageiro/compare/v1.5.0...HEAD
[1.5.0]: https://github.com/nailtongomes/mensageiro/compare/v1.4.0...v1.5.0
[1.4.0]: https://github.com/nailtongomes/mensageiro/compare/v1.3.0...v1.4.0
[1.3.0]: https://github.com/nailtongomes/mensageiro/compare/v1.2.1...v1.3.0
[1.2.1]: https://github.com/nailtongomes/mensageiro/releases/tag/v1.2.1
[1.2.0]: https://github.com/nailtongomes/mensageiro/releases/tag/v1.2.0
[1.1.0]: https://github.com/nailtongomes/mensageiro/compare/v1.0.0...v1.1.0
[1.0.0]: https://github.com/nailtongomes/mensageiro/releases/tag/v1.0.0
