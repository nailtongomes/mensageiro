# Integração com n8n: aviso semanal de falhas por cliente

> Para usar o n8n como **destino** de teste dos webhooks (conferir assinatura, ordem e
> retentativa em produção), veja o [teste de ponta a ponta](teste-ponta-a-ponta.md).

O mensageiro não envia e-mail nem guarda contatos dos seus clientes ([D-21](decisoes.md)). Um
fluxo externo pede as falhas pela API e avisa cada cliente. Exemplo com n8n, toda segunda às 8h.

## Fluxo

1. **Schedule Trigger**: semanal, segunda-feira, 08:00.
2. **Code** (calcula o período, últimos 7 dias):

   ```javascript
   const until = Date.now();
   const since = until - 7 * 24 * 60 * 60 * 1000;
   return [{ json: { since, until } }];
   ```

3. **HTTP Request**:
   - Método `GET`, URL
     `https://mensageiro.seu-dominio.com/v1/reports/failures?since={{$json.since}}&until={{$json.until}}&kinds=expired,ignored`
   - Autenticação: *Header Auth* com `Authorization: Bearer <token>`, guardada como credencial do
     n8n (o token não fica no fluxo). Use um token **só de leitura**
     (`MENSAGEIRO_API_READONLY_TOKENS`, [D-28](decisoes.md)): o fluxo não precisa agir.
   - Fuso dos horários no texto: `&tz_offset_minutes=-180` (padrão, Brasília).
4. **Split Out** no campo `users`: um item por cliente (`user_id`, `total`, `counts`, `items`,
   `summary_text`).
5. Busque o e-mail do cliente pelo `user_id` no seu sistema (HTTP Request para a sua API ou
   consulta ao banco).
6. **Send Email** com o texto pronto que o relatório já traz por cliente
   ([D-33](decisoes.md)). Exemplo de corpo (expressão):

   ```text
   Olá!

   {{ $json.summary_text }}

   Verifique se o seu endpoint está no ar e respondendo 200. Qualquer dúvida, responda este
   e-mail.
   ```

   `summary_text` fica assim (sem payload, URL nem detalhes internos; até 20 itens e "e mais N"):

   ```text
   Entre 30/11/2026 08:00 e 07/12/2026 08:00 (UTC-03:00), 2 notificações tiveram problema: 1 não entregue, 1 atualização ignorada.

   - 06/12 14:32 · 42:123 (pedido.pago): não confirmado pelo seu endpoint após 31 tentativas (última resposta HTTP 500)
   - 05/12 09:10 · 42:124: atualização chegou depois de um estado final do pedido e foi ignorada
   ```

   Se preferir montar o seu texto, os dados estão em `items` (veja a tabela abaixo). Para anexar
   uma planilha, peça o mesmo relatório com `&format=csv&user_id={{$json.user_id}}`.

## O que vem no relatório

| `kind` | Significado | O cliente precisa agir? |
|---|---|---|
| `expired` | O endpoint não confirmou (só `200` conta) dentro do prazo de 7 dias | Sim: o endpoint estava fora ou respondendo erro. `detail` traz o último erro. |
| `ignored` | Reenvio que chegou depois de um estado terminal (ou conflito do spool) | Normalmente não; é informativo. Exclua com `kinds=expired` se preferir. |
| `aborted` / `exported` | Abortado ou transferido por você no painel/API | Depende do motivo (veja a nota na auditoria). |

Outras chamadas úteis para monitoramento externo:

- `GET /v1/alerts`: `status` `ok`/`warning`/`critical` (bom para Uptime Kuma ou um fluxo de
  alerta).
- `GET /v1/stats/groups?by=user_id&situation=retrying&sort=failing`: clientes com endpoint
  falhando agora (antes de expirar).
- `GET /v1/webhooks?user_id=42&situation=retrying`: detalhes de um cliente.

`truncated: true` significa que o período tem mais itens que `limit` (padrão 1.000, máximo
10.000): reduza o período ou filtre por `user_id`.
