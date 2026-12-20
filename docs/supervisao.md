# Supervisão operacional e MCP

Plano aprovado para adoção gradual, com base na 1.11.0. Atualizar este registro em cada PR.
As versões abaixo são metas. A primeira etapa está em desenvolvimento e ainda não foi publicada.

## Progresso da 1.12

- [x] Migração aditiva 0009. Tabela própria de supervisores, inicialmente vazia.
- [x] Emissão, listagem e revogação pelo administrador no painel e na API. Validade limitada,
  escopo obrigatório por aplicação ou global, último acesso e rotação por sobreposição.
- [x] Identificação em whoami, controle de acesso no servidor, limite por credencial e auditoria.
- [x] Resumo das entregas por aplicação, idade dos dados e sinais de degradação.
- [x] Processo MCP local experimental com uma ferramenta de leitura e teste de ponta a ponta.
- [ ] Visão humana do supervisor. Hoje o painel administrativo só gerencia as credenciais.
- [ ] Acrescentar ao resumo saúde de workers, banco, spool, disco, WAL e último backup
  disponível. Reservar a infraestrutura compartilhada ao escopo global.
- [ ] Mostrar alertas ativos e resolvidos e linha do tempo de incidentes com retenção limitada.
  Incluir saúde das credenciais sem revelar valores, nomes ou IPs.
- [ ] Incluir sucesso na primeira tentativa, estimativa de drenagem com demanda e vazão
  observadas, classificação de falhas e comparação entre períodos.
- [ ] Entregas individuais e auditoria com pseudônimos por aplicação, paginação e limites.
  Omitir texto fornecido por clientes e receptores, mesmo em mensagens de erro.
- [ ] Benchmark com supervisão simultânea e sem supervisão. Comparar p95, p99, CPU,
  memória e contenção de escrita da auditoria antes de habilitar consultas contínuas.

## Como testar a primeira etapa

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

## Contrato e limites

| Operação | Quem pode usar |
|---|---|
| `POST /v1/supervisors` com `{"name":"Plantão","source_id":1,"days":30}` | Administrador. Dias de 1 a 365, padrão 30. O campo source_id é obrigatório. Use null para global |
| `GET /v1/supervisors` e `DELETE /v1/supervisors/{id}` | Administrador |
| `GET /v1/whoami` | Supervisor identifica seu papel e a capacidade operations_summary. global_access permanece falso porque indica acesso ao painel geral |
| `GET /v1/operations/summary` | Exclusivo do supervisor. Bearer sem seletor de aplicação |

Cada consulta autorizada atualiza o último uso e registra ator, operação e horário.
Limite de 30 consultas por minuto por token e processo, com 429 e Retry-After. A revogação
vale para a consulta seguinte. Desativar a aplicação suspende a credencial vinculada.
Sem acesso ao banco para autenticar ou auditar, a supervisão responde 503.

O resumo v1 contém IDs internos de aplicação e métricas agregadas da janela de 15 minutos.
Leia `data_age_seconds`, `sample_limit_reached` e `status` antes de concluir. Uma amostra
insuficiente não prova saúde. O resumo não inclui nomes, destinos, payloads, chaves de
pedido ou mensagens de receptores. Não delegue tokens administrativos ou de leitura global.
O supervisor não publica, executa smoke, reenvia, cancela ou altera configurações.

## Ferramentas previstas

Disponível nesta etapa apenas `get_operational_summary`. Faltam `get_service_health`,
`list_applications`, `get_application_health`, `list_alerts`, `get_delivery_statistics`,
`get_failure_report`, `get_queue_status`, `get_storage_health`, `get_credential_health`,
`get_operational_events` e `compare_periods`. Cada ferramenta requer uma projeção segura,
testes de escopo e limites de custo antes de ser exposta.

## Meta da 1.13

- [ ] Transporte Streamable HTTP opcional, com OAuth e autorização por escopo.
- [ ] Manual operacional como recurso MCP e testes com clientes hospedados.
- [ ] Avaliar agendamento externo e acionamento por alertas com deduplicação.
  Ações corretivas permanecem sob controle humano.

## Verificação

Executados localmente os testes de permissões, isolamento e migração em SQLite e PostgreSQL,
o fluxo de emissão e revogação no navegador e o teste STDIO com a API local. Reproduza com
`uv sync --frozen`, `uv run pytest tests/test_supervision.py tests/test_sources.py tests/test_migrations.py`
e `uv run --script integrations/check_stdio.py` na raiz. O último usa a porta local 18192.
A matriz de CI cobre também atualização direta desde 1.8.0, 1.9.0, 1.10.0 e 1.11.0.
