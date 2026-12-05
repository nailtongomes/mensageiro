---
title: mensageiro
---

# mensageiro

Fila persistente de webhooks com **sobrescrita por chave**. Você faz um `PUT` com uma chave
estável (ex.: `42:123` para o pedido 123 do usuário 42), a URL do cliente e o payload; o serviço
confirma a persistência e tenta entregar **a versão mais recente** até o destino responder com
sucesso ou o prazo de 7 dias acabar.

- Sempre aceita o pedido: com o banco travado ou fora do ar, o `PUT` vai para um spool local.
- Estado terminal: depois de `"terminal": true`, reenvios atrasados da origem são ignorados
  com motivo e podem ser liberados se forem falso positivo.
- API primeiro: tudo que o painel mostra vem da API (relatórios, exportação, ações em lote).

Código e instruções: [github.com/nailtongomes/mensageiro](https://github.com/nailtongomes/mensageiro).

## Painel

Os prints abaixo são gerados automaticamente a cada merge na `main`, com dados de
demonstração ([`scripts/demo_seed.py`](https://github.com/nailtongomes/mensageiro/blob/main/scripts/demo_seed.py)).

**Visão geral:** saúde, alertas, situações agrupadas e a lista paginada de webhooks.

![Painel](prints/painel.png)

**Agrupado por usuário e filtrado por `user_id`:** as ações em lote (tentar agora, abortar,
exportar, exportar e assumir o envio) valem para o filtro atual.

![Filtro por usuário](prints/filtro-usuario.png)

**Detalhe de uma chave sobrescrita três vezes:** só a última versão foi enviada; o histórico
de revisões e tentativas fica disponível durante a retenção.

![Detalhe](prints/detalhe.png)

**Ignorados:** pedidos que chegaram depois de um estado terminal, com motivo, contagem de
repetições e os botões para liberar (falso positivo) ou descartar.

![Ignorados](prints/ignorados.png)

**Auditoria:** quem fez cada ação administrativa, quando e com qual nota.

![Auditoria](prints/auditoria.png)

**Somente leitura, aberto por um link com filtros:** os filtros ficam no endereço
(`/dashboard#tab=webhooks&user=102&gby=user_id`), e um token de
`MENSAGEIRO_API_READONLY_TOKENS` vê tudo e baixa CSV, sem botões de ação.

![Somente leitura](prints/somente-leitura.png)

**Painel compartilhado de um cliente:** um link único por `user_id`, sem token, para o cliente
acompanhar as próprias entregas ou incorporar num iframe do painel interno. Só leitura, sem
payload; gerar de novo substitui o link anterior.

![Painel compartilhado](prints/compartilhado.png)

![Painel compartilhado num iframe](prints/compartilhado-iframe.png)

**Gerar o link pelo painel:** filtre pelo `user_id` e use *Compartilhar painel deste cliente…*;
a aba *Links compartilhados* lista os links ativos, com gerar de novo e revogar.

![Gerar link compartilhado](prints/compartilhar.png)

![Links compartilhados](prints/links-compartilhados.png)

**Tema escuro** (segue o sistema operacional):

![Painel escuro](prints/painel-escuro.png)

## Bloqueios

IPs banidos por tentativas com token inválido. Valem até alguém remover (D-51).

![Bloqueios](prints/bloqueios.png)

## Documentação

| Documento | Conteúdo |
|---|---|
| [API](docs/api.md) | Contrato HTTP, sobrescrita, lote, campos protegidos, estado terminal, ignorados, exportação |
| [Operação](docs/operacao.md) | Instalação, configuração, retenção, spool, backup |
| [Observabilidade](docs/observabilidade.md) | Painel, filtros, agrupamentos, relatórios, alertas |
| [Integração Flask (FlaskHub)](docs/integracao-flask.md) | Caso de uso principal: avisos de mudança de estado, outbox e circuit breaker |
| [Integração com n8n](docs/integracao-n8n.md) | Relatório semanal de falhas por cliente |
| [Decisões](docs/decisoes.md) | Decisões já tomadas e o porquê |
| [Proposta: SQLite por cliente](docs/proposta-sqlite-por-cliente.md) | Avaliação de bancos auxiliares por cliente (descartada, D-34) |
| [Benchmarks](docs/benchmarks.md) | Metodologia e limites medidos |
| [Desenvolvimento](docs/desenvolvimento.md) | Testes, CI, relatório por PR, release |
