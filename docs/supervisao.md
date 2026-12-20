# Supervisão operacional e MCP

Plano aprovado para adoção gradual, com base na 1.11.0. Atualizar este registro em cada PR.
A versão 1.12.0 inclui o painel e a API de supervisão. O adaptador MCP local continua experimental.

## Escopo da 1.12.0

- [x] Migração aditiva 0009. Tabela própria de supervisores, inicialmente vazia.
- [x] Emissão, listagem e revogação pelo administrador no painel e na API. Validade limitada,
  escopo obrigatório por aplicação ou global, último acesso e rotação por sobreposição.
- [x] Identificação em whoami, controle de acesso no servidor, limite por credencial e auditoria.
- [x] Resumo das entregas por aplicação, idade dos dados e sinais de degradação.
- [x] Processo MCP local experimental com doze ferramentas de leitura e teste de ponta a ponta.
- [x] Painel de supervisão com seletor de aplicação e incidentes para o escopo global.
- [x] Consultas globais de workers, banco, spool, disco, WAL e backup automático.
- [x] Alertas ativos agrupados e validade das credenciais sem valores, nomes ou IPs.
- [x] Migração aditiva 0010 e histórico de incidentes encerrados por 30 dias.
- [x] Classificação de falhas por aplicação.
- [x] Diagnóstico por aplicação, fila e comparação entre períodos.
- [x] Sucesso na primeira tentativa e estimativa de drenagem com demanda e vazão observadas.

## Medição local na 1.12.0

Reproduza em ambiente isolado com SQLite e o receptor local.

```sh
uv run python -m bench.run --backend sqlite --profile full --only ingest_new_keys supervision --out comparacao.json
```

Uma rodada por cenário com 64 clientes, 20.000 PUTs e banco novo a cada execução.
O segundo cenário consulta o detalhe da aplicação enquanto publica, com dois segundos
de pausa após cada consulta. Cada acesso inclui autenticação e escrita de auditoria.

| Medida | Sem supervisão | Com supervisão |
|---|---:|---:|
| PUTs por segundo | 409,8 | 398,1 |
| p95 de ingestão em ms | 195,45 | 211,84 |
| p99 de ingestão em ms | 217,53 | 249,28 |
| CPU média do serviço | 98,2% | 99,8% |
| Pico de RSS em MiB | 112,3 | 116,1 |

Ambos entregaram 20.000 pedidos sem duplicatas, erros de ingestão ou uso do spool.
As 20 consultas retornaram HTTP 200, com p95 de 1,07 s. A medição inclui a escrita
de auditoria, mas não isola o tempo de espera pelo banco. Uma rodada local não
estabelece capacidade de produção. A atualização do painel permanece manual.

## Próximas etapas

- [ ] Entregas individuais e auditoria com pseudônimos por aplicação, paginação e limites.
  A auditoria atual não registra a aplicação em cada linha. Definir uma origem inequívoca
  antes de expor eventos por aplicação. Omitir texto de clientes e receptores.
- [ ] Medir contenção de escrita da auditoria separadamente e repetir com PostgreSQL
  antes de habilitar consultas contínuas.

## Como testar a 1.12.0

1. Em ambiente de homologação atualizado, abra **Supervisores** como administrador.
   Escolha uma aplicação e uma validade. O escopo global inclui também aplicações futuras.
2. Guarde o valor mostrado uma única vez em um gerenciador de segredos. O banco conserva
   apenas o hash da credencial aleatória. Para rotacionar, emita outra, teste e revogue a antiga.
3. Configure o cliente MCP para iniciar o processo abaixo, ajustando o caminho absoluto.
   Injete no processo somente as variáveis necessárias. Use `MENSAGEIRO_URL` com a origem
   HTTPS do serviço, sem caminho ou parâmetros, e `MENSAGEIRO_SUPERVISOR_TOKEN` com o
   valor emitido. HTTP só é aceito para localhost e loopback. A primeira execução via uv
   requer acesso ao índice de pacotes ou cache preenchido.

```sh
uv run --script /caminho/mensageiro/integrations/mensageiro_mcp.py
```

O SDK fica no ambiente isolado do script. O processo usa STDIO e não abre porta.
O cliente chama `get_operational_summary` sem argumentos. O agente não escolhe o servidor,
a credencial ou a rota. O processo só consulta a API e não agenda atividades sozinho.

## Painel humano

Entre em `/dashboard` com o token de supervisão. Use **Sair** para encerrar. O painel
mantém o token de supervisão digitado apenas em memória. Ao recarregar, entre novamente.
Escolha a aplicação pelo ID. **Atualizar** consulta os dados manualmente e o horário
de coleta indica a idade do diagnóstico. O perfil global também vê alertas ativos e
encerramentos dos últimos 30 dias. O painel de supervisão não oferece ações de escrita.

O detalhe da aplicação, `get_delivery_statistics` e `get_queue_status` incluem `flow`.
Os cálculos usam a janela de 15 minutos do diagnóstico e excluem o usuário de teste
da aplicação padrão.

- `first_attempt_success_rate` é a fração entregue entre primeiras tentativas retidas
  com resultado entregue ou falha. Sem tentativas elegíveis, retorna null. Consulte
  `first_attempts` antes de interpretar a taxa.
- `arrivals_per_minute` aproxima a demanda contando as revisões atuais criadas na
  janela por minuto. Sobrescritas podem reduzir essa contagem.
- `estimated_drain_seconds` divide a fila vencida pela diferença entre entregas e
  entradas por segundo, arredondando para cima. Fila vazia resulta em zero.
  Com menos de 20 entregas, amostra limitada ou saldo não positivo, uma fila
  pendente fica sem previsão. A estimativa pressupõe ritmo constante e não inclui
  agendamentos futuros nem reservas ativas.

## Contrato e limites

| Operação | Quem pode usar |
|---|---|
| `POST /v1/supervisors` com `{"name":"Plantão","source_id":1,"days":30}` | Administrador. Dias de 1 a 365, padrão 30. O campo source_id é obrigatório. Use null para global |
| `GET /v1/supervisors` e `DELETE /v1/supervisors/{id}` | Administrador |
| `GET /v1/whoami` | Supervisor identifica seu papel e as capacidades operations_summary e operations_application. global_access permanece falso porque indica acesso ao painel geral |
| `GET /v1/operations/summary` | Exclusivo do supervisor. Bearer sem seletor de aplicação |
| `GET /v1/operations/applications/{sid}` | Supervisor global ou vinculado à aplicação consultada |

Cada consulta autorizada atualiza o último uso e registra ator, operação e horário.
Limite de 30 consultas por minuto por token e processo, com 429 e Retry-After. A revogação
vale para a consulta seguinte. Desativar a aplicação suspende a credencial vinculada.
Sem acesso ao banco para autenticar ou auditar, a supervisão responde 503.

O resumo v1 contém IDs internos de aplicação e métricas agregadas da janela de 15 minutos.
Leia `data_age_seconds`, `sample_limit_reached` e `status` antes de concluir. Uma amostra
insuficiente não prova saúde. O resumo não inclui nomes, destinos, payloads, chaves de
pedido ou mensagens de receptores. Não delegue tokens administrativos ou de leitura global.
O supervisor não publica, executa smoke, reenvia, cancela ou altera configurações.

## Ferramentas locais

Comece por `get_operational_summary` ou `list_applications` sem argumentos. A segunda
retorna somente IDs, estado e idade do diagnóstico. Para investigar, informe um
`source_id` inteiro a uma das ferramentas abaixo.

| Ferramenta | Uso |
|---|---|
| `get_application_health` | Estado, tendência e recomendações |
| `get_queue_status` | Pedidos vencidos disponíveis para tentativa e maior atraso em segundos no instante da coleta. Exclui reservas ativas e pedidos futuros |
| `get_delivery_statistics` | Tentativas, entregas, fração de falhas, p95 em ms e vazão por minuto |
| `compare_periods` | Últimos 15 minutos e os 60 imediatamente anteriores |

Compare taxas e vazão quando `comparable` for verdadeiro. Os totais cobrem durações
diferentes. Fila e atraso são instantâneos, sem série histórica. Latência é um indicador
para investigação em conjunto com falhas e atraso. Cada chamada consome uma consulta.
O diagnóstico global pode demorar até 30 segundos para incluir aplicações novas.
Nesse intervalo o detalhe pode retornar 404. Fora do escopo, mesmo IDs inexistentes
retornam 403. A comparação reutiliza o diagnóstico existente e preserva o resumo v1.

### Infraestrutura compartilhada

Somente com `capabilities.operations_infrastructure` em whoami. As quatro ferramentas
não recebem argumentos. Usam `GET /v1/operations/infrastructure/{section}` e exigem
supervisão global. A separação mantém o custo e o contrato do resumo por aplicação.

| Ferramenta | section | Como interpretar |
|---|---|---|
| `get_service_health` | service | Workers com heartbeat recente, total registrado, fila, backend e tamanho do banco. Confira generated_at |
| `get_storage_health` | storage | Espaço do volume de dados, WAL local SQLite em bytes, spool e backup automático. null indica dado indisponível ou inaplicável |
| `list_alerts` | alerts | Contagens ativas por código e gravidade, sem mensagens ou identificadores |
| `get_credential_health` | credentials | Tokens de aplicações e supervisores sem revogação, incluindo vencidos, sem validade e a vencer em sete dias |

`queried_at` é o instante da consulta em milissegundos Unix. Serviço e alertas usam o
cache de estatísticas. Se o banco cair, a própria autenticação pode retornar 503.
Backup externo fica fora da medição. Sem last_ok_at não há confirmação de cópia boa.
Validade não garante acesso, pois a aplicação pode estar desativada. Credenciais
legadas de configuração ficam fora das contagens.

### Investigação de falhas e recuperação

Com `operations_failures`, passe o `source_id` autorizado a `get_failure_report`
(`GET /v1/operations/applications/{sid}/failures`). A consulta conta as últimas
2.000 tentativas com falha iniciadas nos últimos 15 minutos e ainda retidas.
Cada tentativa conta separadamente. Confira `sample_limit_reached` antes de
interpretar o total. A amostra pode diferir do diagnóstico em cache. O resultado
agrupa classes como http_429, http_5xx, timeout, dns e tls sem texto de erro.

Com supervisão global, use `get_operational_events` sem argumentos
(`GET /v1/operations/infrastructure/events`). A lista `resolved` contém até
100 encerramentos dos últimos 30 dias, do mais recente ao mais antigo.
Se `truncated` for verdadeiro, há mais registros no período. Consulte
`list_alerts` separadamente para verificar condições ativas.

O histórico começa com os encerramentos processados após a migração 0010.
A manutenção remove registros antigos em lotes. Cada item mostra o código,
a última gravidade, a primeira e a última observação e o encerramento em ms Unix.
O encerramento inclui a espera contra oscilações e pode atrasar enquanto houver
reenvio de notificação pendente. Não indica a hora exata da recuperação.
O histórico não guarda mensagens, destinatários ou o sufixo do identificador.
Alertas que não passam pelo estado persistente, como indisponibilidade do próprio
banco, ficam fora do histórico.

## Versão 1.13.0

- [x] Autenticação Bearer no Swagger UI. Em `/docs`, use **Authorize** com o valor
  do token sem prefixo. Confira o papel em `GET /v1/whoami`. Para emitir uma credencial
  consulte `GET /v1/sources` como administrador e escolha uma aplicação ativa.
- [x] As 12 ferramentas anunciam `readOnlyHint`. O servidor STDIO informa a versão
  do adaptador do Mensageiro no handshake. Ao atualizar a API, substitua também
  `integrations/mensageiro_mcp.py` pela cópia da mesma tag e reinicie o cliente MCP.
- [x] O recurso Markdown `mensageiro://docs/agents.md` consulta `/agents.md`
  na origem configurada, sem enviar o token. O guia inclui o limite de supervisão.
- [x] Erros de ferramenta preservam o status HTTP, os campos `message` e `next_action`
  em 4xx e o cabeçalho `Retry-After` quando disponível. Em 403, confira o escopo.
  Em 429, aguarde o prazo indicado antes de tentar novamente.

## Etapas futuras

- [ ] Transporte Streamable HTTP opcional, com OAuth e autorização por escopo.
- [ ] Testes com clientes hospedados.
- [ ] Avaliar agendamento externo e acionamento por alertas com deduplicação.
  Ações corretivas permanecem sob controle humano.

## Verificação

Executados localmente os testes de permissões, isolamento e migração em SQLite e PostgreSQL,
o fluxo de emissão e revogação no navegador e o teste STDIO com a API local. Reproduza com
`uv sync --frozen`, `uv run pytest tests/test_agents_113.py tests/test_supervision.py tests/test_sources.py tests/test_migrations.py`
e `uv run --script integrations/check_stdio.py` na raiz. O último usa a porta local 18192.
A matriz de CI cobre também atualização direta desde 1.8.0, 1.9.0, 1.10.0, 1.11.0 e 1.12.0.
