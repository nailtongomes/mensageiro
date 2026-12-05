# Teste de ponta a ponta em produção: FlaskHub → mensageiro → n8n

Kit para conferir, no ambiente real, que o caminho inteiro funciona: o FlaskHub publica, o
mensageiro entrega assinado, em ordem e com retentativa, e um fluxo do n8n recebe e confere.
Quando algo falha, o relatório diz **qual etapa** quebrou, mostra a resposta do n8n e dá uma
dica do que corrigir.

| Peça | Arquivo | O que faz |
|---|---|---|
| Fluxo do n8n | [`examples/n8n/mensageiro-e2e.json`](../examples/n8n/mensageiro-e2e.json) | Recebe o webhook, confere a assinatura e a ordem, responde e guarda um registro |
| Código do fluxo | [`examples/n8n/receptor.js`](../examples/n8n/receptor.js), [`registro.js`](../examples/n8n/registro.js) | O JavaScript dos nós Code, legível e testado (o JSON é gerado por `scripts/n8n_workflow.py`) |
| Teste | [`examples/flaskhub/e2e.py`](../examples/flaskhub/e2e.py) | Publica pedidos fictícios, espera e avalia. Roda como script ou dentro do FlaskHub |
| Rota do FlaskHub | [`examples/flaskhub/e2e_blueprint.py`](../examples/flaskhub/e2e_blueprint.py) | `POST /admin/mensageiro/e2e` e `GET /admin/mensageiro/e2e/<run>` |

Os pedidos são **fictícios** e usam o `user_id` de teste (`TEST_USER_ID`, padrão
`teste-mensageiro`): ficam fora dos alertas e são apagados pela retenção curta
([D-48](decisoes.md)). São montados pelo mesmo `build_put` do cliente do
FlaskHub ([integração Flask](integracao-flask.md)), então o teste também confere o montador.
Testado com n8n 3.4.4 e mensageiro 1.2.0.

## Cenários

| Cenário | O que publica | O n8n faz | Passa quando |
|---|---|---|---|
| `simples` | 1 pedido `pendente` | confere a assinatura e responde `200` | `delivered` em 1 tentativa |
| `sequencia` | `pendente` → `executando` → `entregue`, em sequência rápida | registra a ordem | `delivered`, o n8n nunca vê um estado mais velho depois de um mais novo e o último é `entregue` |
| `sensivel` | pedido `falhou` com `verify_code` e CPF marcados como sensíveis | `422` se o `verify_code` não chegar com o valor real | `delivered`; no mensageiro o campo aparece mascarado ([D-36](decisoes.md)) |
| `retentativa` | 1 pedido, `retry_schedule: [2]` | `503` nas 2 primeiras tentativas (`?falhar=2`) | `delivered` na 3ª tentativa |
| `gone` | 1 pedido | `410` (`?status=410`) | encerrado na hora como `expired:gone` ([D-59](decisoes.md)) |

Cada execução tem um `run` próprio (14 caracteres). As chaves ficam
`teste-mensageiro:e2e-<run>-<cenário>`: procure por elas no painel. O teste leva uns 10 s.

## 1. Preparar o n8n

1. Gere o segredo do teste (`whsec_...`). Guarde: ele vai no n8n e no FlaskHub.

   ```bash
   python examples/flaskhub/e2e.py --gerar-segredo
   ```

2. No n8n: **Workflows → Import from File** e escolha `examples/n8n/mensageiro-e2e.json`
   (ou, no servidor, `n8n import:workflow --input=mensageiro-e2e.json`).
3. Abra o nó **Conferir assinatura e registrar** e troque a primeira constante:

   ```javascript
   const SEGREDO = 'whsec_COLE_AQUI_O_SEGREDO_DO_TESTE';
   ```

   O código é JavaScript puro (SHA-256 e HMAC no próprio nó): não precisa liberar o módulo
   `crypto` no n8n.
4. **Publique/ative** o fluxo. Use a URL de produção, `https://<seu-n8n>/webhook/mensageiro-e2e`,
   e não a de teste (`/webhook-test/...`): a de teste só responde com o editor aberto e não grava
   o registro.
5. Confira que o fluxo responde (lista vazia na primeira vez):

   ```bash
   curl -s https://n8n.exemplo.com/webhook/mensageiro-e2e-log
   ```

**URL pública, não interna.** Desde a 1.2.0 o mensageiro recusa destino em rede interna
([D-57](decisoes.md)): `http://n8n:5678/...`, `http://10.0.0.5/...` ou `http://localhost/...`
voltam `400` no `PUT`. Use o endereço público do n8n, com `https`. Se o n8n só existe na rede
interna, o teste avisa ("destino bloqueado"); a saída é `BLOCK_PRIVATE_DESTINATIONS=false` com
`ALLOWED_HOSTS` restrito, como explica a D-57. O `GET /v1/info` mostra a política em
`block_private_destinations` e `allowed_hosts_restricted`.

## 2. Configurar o FlaskHub

Variáveis de ambiente (as duas primeiras o cliente do FlaskHub já usa):

| Variável | Exemplo | Para quê |
|---|---|---|
| `MENSAGEIRO_URL` | `https://mensageiro.exemplo.com` | API do mensageiro |
| `MENSAGEIRO_TOKEN` | token da API | Publicar e ler o resultado (não use um token só de leitura) |
| `MENSAGEIRO_E2E_N8N_URL` | `https://n8n.exemplo.com/webhook/mensageiro-e2e` | Destino dos webhooks de teste |
| `MENSAGEIRO_E2E_SECRET` | `whsec_...` | O mesmo segredo colado no n8n |
| `MENSAGEIRO_E2E_N8N_LOG_URL` | (opcional) | Registro do n8n; padrão: a URL acima com `-log` no fim |
| `MENSAGEIRO_E2E_ADMIN_TOKEN` | 32+ caracteres aleatórios | Protege a rota do FlaskHub (cabeçalho `X-E2E-Token`) |

Copie `e2e.py` e `e2e_blueprint.py` para o pacote do FlaskHub, ao lado de
`mensageiro_client.py`, e registre a rota:

```python
from .e2e_blueprint import bp as mensageiro_e2e

app.register_blueprint(mensageiro_e2e)
```

Se o FlaskHub já tem um decorator de administrador, troque `_admin_only` por ele.

## 3. Rodar

**Pela rota do FlaskHub.** Espera até 20 s (máximo 25, para não estourar o timeout do gunicorn)
e responde `200` se passou ou `502` se algo falhou. Um monitor externo pode chamar a rota.

```bash
curl -s -X POST https://flaskhub.exemplo.com/admin/mensageiro/e2e \
     -H "X-E2E-Token: $MENSAGEIRO_E2E_ADMIN_TOKEN" -H "content-type: application/json" \
     -d '{"cenarios": ["simples", "sequencia", "sensivel", "retentativa", "gone"], "esperar": 20}' \
  | jq -r .texto
```

O corpo é opcional (padrão: todos os cenários). A resposta traz `ok`, `run`, `passos`,
`cenarios` (com `situacao`, `tentativas`, `problemas`, `avisos`, `painel`) e `texto`, o resumo
legível. Se o tempo acabou antes das entregas, reavalie sem publicar nada:

```bash
curl -s https://flaskhub.exemplo.com/admin/mensageiro/e2e/<run> \
     -H "X-E2E-Token: $MENSAGEIRO_E2E_ADMIN_TOKEN" | jq -r .texto
```

**Pela linha de comando**, de qualquer máquina com as variáveis acima (só precisa de `httpx`):

```bash
python examples/flaskhub/e2e.py                       # todos os cenários, espera até 60 s
python examples/flaskhub/e2e.py --cenarios simples    # só um
python examples/flaskhub/e2e.py --run 1205175950e1eb  # reavalia um teste já publicado
python examples/flaskhub/e2e.py --json                # relatório completo em JSON
```

Saída de um teste que passou (mensageiro e n8n 3.4.4 locais):

```text
E2E 1205175950e1eb: OK (8.2s, mensageiro 1.2.0)
  [ok] mensageiro: versão 1.2.0, banco sqlite, user_id de teste teste-mensageiro, destinos internos liberados
  [ok] n8n: fluxo de teste ativo (http://127.0.0.1:5678/webhook/mensageiro-e2e-log)
  [ok] publicar simples: pendente: 201
  [ok] publicar sequencia: pendente: 201; executando: 200; entregue: 200
  [ok] publicar sensivel: falhou: 201
  [ok] publicar retentativa: executando: 201
  [ok] publicar gone: executando: 201
  [ok] simples: delivered, 1 tentativa(s), 0.1s; n8n recebeu 1
  [ok] sequencia: delivered, 1 tentativa(s), 0.1s; n8n recebeu 2
  [ok] sensivel: delivered, 1 tentativa(s), 0.1s; n8n recebeu 1
  [ok] retentativa: delivered, 3 tentativa(s), 3.8s; n8n recebeu 3
  [ok] gone: expired:gone, 1 tentativa(s), 0.1s; n8n recebeu 1
```

Em `sequencia`, "n8n recebeu 2" não é erro: o mensageiro junta revisões que ainda não saíram e
entrega só a mais nova ([D-47](decisoes.md)). O que importa é a ordem.

E de um que falhou (segredo diferente nos dois lados):

```text
E2E 1205175959e7e5: FALHOU (8.2s, mensageiro 1.2.0)
  [ok] mensageiro: versão 1.2.0, banco sqlite, user_id de teste teste-mensageiro, destinos internos liberados
  [ok] n8n: fluxo de teste ativo (http://127.0.0.1:5678/webhook/mensageiro-e2e-log)
  [ok] publicar simples: pendente: 201
  [X ] simples: retrying, 1 tentativa(s); n8n recebeu 1
        - situação retrying, esperado delivered
        - n8n recusou a assinatura 1 vez(es)
        resposta do n8n: {"ok":false,"motivo":"assinatura inválida: o segredo do n8n não é o mesmo do FlaskHub (MENSAGEIRO_E2E_SECRET)", ...
        dica: o segredo do nó Code do n8n é diferente de MENSAGEIRO_E2E_SECRET; copie de novo (inteiro, com o whsec_)
        painel: http://127.0.0.1:8085/dashboard#key=teste-mensageiro%3Ae2e-1205175959e7e5-simples
```

## 4. Onde olhar quando falha

Siga o caminho do pedido: **FlaskHub → mensageiro → n8n**. O relatório já diz em qual ponto parou.

| Sintoma no relatório | Causa provável | O que fazer |
|---|---|---|
| `[X ] mensageiro: 401` | `MENSAGEIRO_TOKEN` errado | Confira o token. Cada erro conta para o banimento: veja a aba **Bloqueios** do painel ([D-58](decisoes.md)) |
| `[X ] mensageiro: 403` | IP do FlaskHub banido | Painel → Bloqueios → remover; depois corrija o token |
| `[X ] n8n: 404` | Fluxo não publicado ou URL `/webhook-test/` | Publique o fluxo e use `/webhook/mensageiro-e2e` |
| `[X ] publicar ...: 400 destino em rede interna` | URL interna do n8n (D-57) | Use a URL pública do n8n (seção 1) |
| `assinatura inválida` (n8n `401`) | Segredo diferente nos dois lados | Copie o `whsec_` inteiro de novo para o nó Code |
| `segredo não configurado` (n8n `500`) | Constante `SEGREDO` não trocada | Cole o segredo no nó Code e publique de novo |
| `webhook-timestamp fora da tolerância` | Relógio de um dos servidores errado | Confira o NTP (`timedatectl`) |
| `3xx` | n8n redirecionando (`http` → `https`) | Use a URL final, com `https` ([D-07](decisoes.md)) |
| `5xx` sem "falha controlada" | Erro dentro do fluxo | n8n → **Executions** → abra a execução e veja o nó em vermelho |
| `timeout` / `ConnectError` / DNS | n8n fora do ar ou inacessível pelo servidor do mensageiro | De dentro do contêiner do mensageiro: `curl -sv <URL do n8n>` |
| `destino bloqueado: ... resolve para ...` | O nome público do n8n resolve para IP interno (DNS dentro da rede) | Ajuste o DNS ou siga a D-57 com `ALLOWED_HOSTS` |
| `situação pending`/`retrying` sem tentativa | Worker parado ou atrasado | `GET /ready` e o alerta `worker_down` no painel |
| `verify_code chegou como "***"` (n8n `422`) | Campo sensível mascarado antes do envio | Bug: o destino deve receber o valor real (D-36); abra uma issue |
| Avisos sobre o registro do n8n | Execuções simultâneas no n8n | Só informativo; veja abaixo |

Para cada chave, o link **painel** do relatório abre o detalhe no mensageiro: tentativas, código
de resposta, trecho da resposta do n8n e erro de conexão.

No n8n, o registro do receptor mostra o que chegou (assinatura, ordem, atraso, tentativa):

```bash
curl -s "https://n8n.exemplo.com/webhook/mensageiro-e2e-log?run=<run>" | jq .
curl -s "https://n8n.exemplo.com/webhook/mensageiro-e2e-log?limpar=1"   # apaga o registro
```

E dá para chamar o receptor à mão, sem o mensageiro. Ele deve responder `400` (sem os
cabeçalhos do Standard Webhooks), o que já prova que o fluxo está publicado:

```bash
curl -s -X POST https://n8n.exemplo.com/webhook/mensageiro-e2e -H "content-type: application/json" -d '{}'
```

## Limites do kit

- **O registro do n8n é informativo.** Ele usa o *static data* do fluxo, que só é gravado com o
  fluxo ativo, e duas execuções simultâneas gravam uma por cima da outra. Por isso os cenários
  rodam um de cada vez e o veredito vem do mensageiro: o n8n só responde `200` depois de
  conferir assinatura e conteúdo. Divergências no registro viram avisos, não falhas.
- **Corpo bruto.** O nó Webhook vem com *Raw Body* ligado, para a assinatura ser conferida sobre
  os bytes exatos. Se alguém desligar, o receptor remonta o JSON e o registro mostra
  `corpo: remontado`; funciona para estes pedidos, mas não é o certo.
- **Não é carga.** São poucos pedidos por execução. Para desempenho, veja
  [benchmarks](benchmarks.md).

## Manutenção do kit

O JSON do fluxo é gerado a partir dos `.js`. Depois de mudar o código do receptor:

```bash
python scripts/n8n_workflow.py
```

`tests/test_e2e_kit.py` confere que o JSON está em dia, roda o `receptor.js` no Node com
requisições assinadas pelo mensageiro (se houver `node` na máquina) e roda o teste inteiro contra
um n8n simulado, inclusive os diagnósticos de falha.
