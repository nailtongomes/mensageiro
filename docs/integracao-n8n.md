# Integração com n8n: aviso semanal de falhas por cliente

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
     n8n (o token não fica no fluxo).
4. **Split Out** no campo `users`: um item por cliente (`user_id`, `total`, `counts`, `items`).
5. Busque o e-mail do cliente pelo `user_id` no seu sistema (HTTP Request para a sua API ou
   consulta ao banco).
6. **Send Email** com o resumo. Exemplo de corpo (expressão):

   ```text
   Olá! Na última semana, {{$json.total}} notificação(ões) para o seu endpoint não foram
   confirmadas:
   {{ $json.items.map(i => `- pedido ${i.key}: ${i.kind === 'expired' ? 'sem confirmação (' + i.detail + ')' : 'reenvio ignorado'} em ${new Date(i.at).toLocaleString('pt-BR')}`).join('\n') }}
   Verifique se o endpoint responde 200.
   ```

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
