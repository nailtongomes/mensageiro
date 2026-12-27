# mensageiro

[Plano e progresso da supervisão operacional e do MCP](docs/supervisao.md)

Fila persistente de webhooks com **sobrescrita por chave**. Você faz um `PUT` com uma chave
estável (ex.: `42:123`, usuário 42 e pedido 123), uma URL e um payload; o serviço confirma **persistência** e passa
a tentar entregar **a versão mais recente** daquela chave até o destino responder com sucesso
ou o prazo expirar (7 dias por padrão).

Estados intermediários ainda não enviados são descartados de propósito: se `executando` ainda
estava pendente quando chegou `entregue`, só `entregue` é entregue.

- Python + FastAPI, SQLite (padrão) ou PostgreSQL, sem Redis nem broker.
- Assinatura [Standard Webhooks](https://www.standardwebhooks.com/) com secret por chave
  e, se quiser, [um por destino](docs/api.md#secret-por-destino), entregue ao cliente por um link
  de uso único. Guardados criptografados.
- Retentativas persistentes com backoff e variação aleatória, TTL e política ajustável por chave.
- Painel em `/dashboard`, estatísticas com filtros e agrupamentos, alertas em `/v1/alerts`,
  métricas Prometheus em `/metrics`.
- [Diagnóstico preventivo](docs/api.md#prevenção-e-diagnóstico-de-entregas) por aplicação,
  consumo, alertas de rotação e silêncio opcional. Links de análise em JSON e Markdown.
- Limpeza automática e incremental, com janela de deduplicação documentada.
- **[Aplicações](docs/api.md#aplicações-e-tokens)** separam pedidos e clientes pelo token.
  O publicador mantém o mesmo formato de requisição.
- **Spool local durável** aceita o pedido autenticado com `202` se a gravação falhar e
  consolida quando o banco volta. Os tokens de ambiente funcionam mesmo sem o banco.
  Se não conseguir verificar um token do painel, a API responde `503` para a origem repetir.
- **Estado terminal:** marque o estado final com `"terminal": true`; reenvios atrasados da
  origem são ignorados com motivo e podem ser liberados se forem falso positivo.
- **Prestação de contas:** detalhe retido por 7 dias (entregues) e 15 dias (falhas e ignorados),
  configurável; auditoria de ações administrativas.
- **Operação em lote:** abortar por `user_id` ou prefixo de URL, exportar requisições assinadas
  para envio externo (com ou sem transferir a responsabilidade), reativar e reenviar.
- **API primeiro:** relatório de falhas por cliente para automações (ex.: n8n toda segunda), com
  texto pronto em português por cliente; CSV nas listagens, na auditoria e no relatório.
- **Token só de leitura** para consulta, monitoramento e automações; links do painel com os
  filtros na URL.
- **Rajadas sem fila de espera:** PUT `async` com commit em grupo e rota de lote
  (`POST /v1/webhooks:batch`) para transições em massa, com resultado por item.
- **Campos protegidos:** `sensitive_paths` guarda valores como códigos de verificação e CPF
  cifrados e mascarados em toda leitura; o destino recebe o valor real.
- **Painel compartilhado por cliente ou destino:** um link único por `user_id` ou por destino,
  substituível e revogável, só leitura e sem payload, para acompanhar as entregas ou incorporar
  num iframe.
- **Diagnóstico com IA:** um link de análise por dia, público e anonimizado (opt-in), para
  colar numa IA ou rodar o `scripts/backtest.py` com os dados de produção; troca na hora e cada
  acesso fica auditado.
- **Testes em produção:** destinos `test://` resolvidos sem rede e `POST /v1/test-run` (ou
  `mensageiro test-run`) para ver entregas, retentativas, expirações e ignorados no painel;
  canário opcional, retenção curta e fora dos alertas.
- **Versão por data e entrega ordenada:** `source_version` aceita data RFC 3339; empate na mesma
  versão pode ser resolvido pelo serviço (vence o último, auditado); a mesma chave nunca tem dois
  envios em voo ao mesmo tempo.
- **Seguro por padrão:** destino em rede interna é recusado (SSRF, conferido de novo no envio);
  token errado deixa o IP em observação e só bane no limite (ou à mão); `410` encerra a entrega.
- Backup automático do SQLite (diário, com as 7 últimas cópias e uma cópia antes de cada
  migration), `mensageiro backup <arquivo>` para uma cópia conferida na hora e `mensageiro restore`.
- **Recuperação automática:** processo morto ou travado é trocado, disco cheio não exige reinício e a
  fila de um destino sai assim que ele volta. Testado no CI com falhas reais.
- Cada PR recebe um relatório de desempenho (base × PR) e segurança; a `main` guarda o
  histórico no branch `metrics`.

Prints do painel, gerados automaticamente: **https://nailtongomes.github.io/mensageiro/**

## Começo rápido

Demo com dados fictícios, sem rede e sem configurar nada (painel em
`http://localhost:8080/dashboard`, token `demo`):

```bash
docker run --rm -p 8080:8080 ghcr.io/nailtongomes/mensageiro:1.17.0 demo
```

Com o [`compose.yaml`](compose.yaml) de exemplo (mensageiro + receptor de demonstração):

```bash
docker compose up -d
docker compose --profile demo run --rm seed   # opcional: dados de exemplo
```

Painel em `http://localhost:8080/dashboard` (token: `troque-este-token`). Ou só o serviço:

```bash
TOKEN=$(openssl rand -hex 32)
docker run -d --name mensageiro -p 127.0.0.1:8080:8080 \
  -e MENSAGEIRO_API_TOKENS="$TOKEN" \
  -v mensageiro-data:/data \
  ghcr.io/nailtongomes/mensageiro:1.17.0 serve
```

A porta fica só em `127.0.0.1`. Em produção, ponha o proxy reverso na frente (os compose de
[`deploy/`](deploy) trazem o Caddy com os prazos certos): exposto direto, o serviço cai com
conexões lentas ([operação](docs/operacao.md#proxy-reverso-obrigatório-em-produção)).

```bash
curl -X PUT http://localhost:8080/v1/webhooks/42:123 \
  -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"url": "https://example.com/callback",
       "payload": {"order_id": "123", "task_status": "entregue"},
       "user_id": "42",
       "source_version": 5,
       "terminal": true}'
```

```json
{"key": "42:123", "revision": 1, "status": "pending", "changed": true,
 "source_version": 5, "message_id": "msg_...", "ignored": false}
```

Abra `http://localhost:8080/dashboard` e informe o token.

## Documentação

| Documento | Conteúdo |
|---|---|
| [docs/decisoes.md](docs/decisoes.md) | **Decisões já tomadas** e o porquê (leia antes de mudar comportamento) |
| [docs/api.md](docs/api.md) | Contrato HTTP completo: sobrescrita, `source_version`, estado terminal, ignorados, abort em lote, exportação, relatório de falhas, auditoria |
| [docs/operacao.md](docs/operacao.md) | Instalação, configuração, retenção, janela de deduplicação, SQLite, backup, alertas |
| [docs/observabilidade.md](docs/observabilidade.md) | Painel, filtros, agrupamentos, alertas e métricas para painéis externos |
| [docs/benchmarks.md](docs/benchmarks.md) | Metodologia, resultados medidos e limites publicados |
| [docs/desenvolvimento.md](docs/desenvolvimento.md) | Testes, CI, quality gate e processo de release |
| [docs/integracao-n8n.md](docs/integracao-n8n.md) | Aviso semanal de falhas por cliente com n8n |
| [docs/teste-ponta-a-ponta.md](docs/teste-ponta-a-ponta.md) | Teste em produção FlaskHub → mensageiro → n8n: fluxo do n8n pronto, rota do FlaskHub e tabela de diagnóstico |
| [docs/proposta-sqlite-por-cliente.md](docs/proposta-sqlite-por-cliente.md) | Avaliação de SQLite por cliente; descartada (D-34: um banco só) |
| [docs/integracao-flask.md](docs/integracao-flask.md) | Caso de uso principal: app Flask (FlaskHub) com o helper mínimo (sem migração), rota de ingestão para a fila legada e roteiro de adequação |
| [docs/release.md](docs/release.md) e [CHANGELOG.md](CHANGELOG.md) | Versões, tags da imagem, como lançar e atualizar a produção |

## Garantias em uma página

- **Persistência antes da resposta.** O `PUT` só responde 2xx depois do commit: no banco
  (`200`/`201`) ou, com o banco indisponível, no spool local com `fsync` (`202`).
- **Última versão vence.** Conteúdo novo para a mesma chave cria nova revisão, substitui URL e
  payload pendentes e agenda envio imediato. Conteúdo idêntico (hash canônico de URL + payload)
  não cria revisão nem reenvia algo já entregue.
- **`source_version` impede regressão.** Inteiro ou data RFC 3339. Maior: aceita. Igual com
  mesmo conteúdo: repetição sem efeito. Menor: `409`. Igual com conteúdo diferente: `409`, ou
  nova revisão com `on_version_tie: "replace"`.
- **Confirmação atômica.** Cada envio é um snapshot reservado por `(revisão, message_id,
  lease_token)`. A confirmação de uma revisão antiga nunca marca a revisão nova como entregue.
- **Em ordem por chave.** A revisão nova só sai depois que a tentativa em voo da anterior
  termina (no máximo `timeout_seconds` de espera).
- **Pelo menos uma vez.** Uma chamada HTTP iniciada não pode ser desfeita: uma entrega pode
  repetir (ou uma versão anterior chegar depois) após queda do worker. O receptor
  deduplica por `webhook-id` e ignora `source_version` menor que a já aplicada.
- **Prazo.** Pendentes são tentadas até a confirmação ou até `ttl_seconds` (padrão 7 dias). Uma
  revisão pendente nunca é apagada por idade; ela expira para `expired`, aparece nos alertas e
  pode ser reaberta com `/retry`.
- **Falhas previsíveis viram espera, não perda.** Lock ou queda do banco: o `PUT` vai para o
  spool; o worker re-tenta reserva e gravação de resultados com backoff (1s, 2s, 4s... até 30s)
  em vez de descartar um resultado e reenviar.
- **Estado terminal fecha a chave.** Depois de aceito um PUT com `"terminal": true`, PUTs com
  conteúdo diferente respondem `200 {"status": "ignored", "reason": "terminal"}`, ficam guardados
  com o motivo e podem ser liberados (`/v1/ignored/{id}/release`). Nada é descartado em silêncio.
- **Depois da confirmação do destino, acabou.** Uma entrega confirmada não é reenviada. Se uma
  versão nova chega enquanto o destino demora, só a versão nova é enviada dali em diante.

## Licença

[MIT](LICENSE).
