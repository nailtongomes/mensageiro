# mensageiro

Fila persistente de webhooks com **sobrescrita por chave**. Você faz um `PUT` com uma chave
estável (ex.: `order:123`), uma URL e um payload; o serviço confirma **persistência** e passa
a tentar entregar **a versão mais recente** daquela chave até o destino responder com sucesso
ou o prazo expirar (7 dias por padrão).

Estados intermediários ainda não enviados são descartados de propósito: se `executando` ainda
estava pendente quando chegou `entregue`, só `entregue` é entregue.

- Python + FastAPI, SQLite (padrão) ou PostgreSQL, sem Redis nem broker.
- Assinatura [Standard Webhooks](https://www.standardwebhooks.com/) com secret por chave,
  guardado criptografado.
- Retentativas persistentes com backoff e variação aleatória, TTL e política ajustável por chave.
- Painel em `/dashboard`, estatísticas com filtros e agrupamentos, alertas em `/v1/alerts`,
  métricas Prometheus em `/metrics`.
- Limpeza automática e incremental, com janela de deduplicação documentada.
- **Sempre aceita o pedido:** com o banco travado ou fora do ar, o `PUT` vai para um spool
  local durável (`202`) e é consolidado sozinho quando o banco volta.
- Cada PR recebe um relatório de desempenho (base × PR) e segurança; a `main` guarda o
  histórico no branch `metrics`.

## Começo rápido

```bash
docker run -d --name mensageiro -p 8080:8080 \
  -e MENSAGEIRO_API_TOKENS="$(openssl rand -hex 32)" \
  -v mensageiro-data:/data \
  ghcr.io/nailtongomes/mensageiro:latest serve
```

```bash
curl -X PUT http://localhost:8080/v1/webhooks/order:123 \
  -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"url": "https://example.com/callback",
       "payload": {"order_id": "123", "task_status": "entregue"},
       "source_version": 5,
       "labels": {"user_id": "42"}}'
```

```json
{"key": "order:123", "revision": 1, "status": "pending", "changed": true,
 "source_version": 5, "message_id": "msg_..."}
```

Abra `http://localhost:8080/dashboard` e informe o token.

## Documentação

| Documento | Conteúdo |
|---|---|
| [docs/api.md](docs/api.md) | Contrato HTTP completo, regras de sobrescrita, `source_version`, entrega e assinatura |
| [docs/operacao.md](docs/operacao.md) | Instalação, configuração, retenção, janela de deduplicação, SQLite, backup, alertas |
| [docs/observabilidade.md](docs/observabilidade.md) | Painel, filtros, agrupamentos, alertas e métricas para painéis externos |
| [docs/benchmarks.md](docs/benchmarks.md) | Metodologia, resultados medidos e limites publicados |
| [docs/desenvolvimento.md](docs/desenvolvimento.md) | Testes, CI, quality gate e processo de release |
| [docs/integracao-flask.md](docs/integracao-flask.md) | Sugestão de uso a partir de um app Flask (exemplo, não requisito) |

## Garantias em uma página

- **Persistência antes da resposta.** O `PUT` só responde 2xx depois do commit: no banco
  (`200`/`201`) ou, com o banco indisponível, no spool local com `fsync` (`202`).
- **Última versão vence.** Conteúdo novo para a mesma chave cria nova revisão, substitui URL e
  payload pendentes e agenda envio imediato. Conteúdo idêntico (hash canônico de URL + payload)
  não cria revisão nem reenvia algo já entregue.
- **`source_version` impede regressão.** Maior: aceita. Igual com mesmo conteúdo: repetição sem
  efeito. Igual com conteúdo diferente ou menor: `409`.
- **Confirmação atômica.** Cada envio é um snapshot reservado por `(revisão, message_id,
  lease_token)`. A confirmação de uma revisão antiga nunca marca a revisão nova como entregue.
- **Pelo menos uma vez.** Uma chamada HTTP iniciada não pode ser desfeita: uma versão anterior em
  trânsito ainda pode chegar, e uma entrega pode repetir após queda do worker. O receptor
  deduplica por `webhook-id` e ignora `source_version` menor que a já aplicada.
- **Prazo.** Pendentes são tentadas até a confirmação ou até `ttl_seconds` (padrão 7 dias). Uma
  revisão pendente nunca é apagada por idade; ela expira para `expired`, aparece nos alertas e
  pode ser reaberta com `/retry`.
- **Falhas previsíveis viram espera, não perda.** Lock ou queda do banco: o `PUT` vai para o
  spool; o worker re-tenta reserva e gravação de resultados com backoff (1s, 2s, 4s... até 30s)
  em vez de descartar um resultado e reenviar.
- **Depois da confirmação do destino, acabou.** Uma entrega confirmada não é reenviada. Se uma
  versão nova chega enquanto o destino demora, só a versão nova é enviada dali em diante.

## Licença

Ainda não definida pelo proprietário do repositório.
