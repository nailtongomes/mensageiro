# Como validar a assinatura dos webhooks

Cada webhook chega assinado, no padrão [Standard Webhooks](https://www.standardwebhooks.com/). Com
o secret combinado, seu sistema confere que o envio veio de nós e que ninguém alterou o conteúdo.

## O que chega em cada envio

- `webhook-id`: identifica a mensagem. Uma nova tentativa repete o mesmo id.
- `webhook-timestamp`: hora do envio, em segundos.
- `webhook-signature`: uma ou mais assinaturas `v1,<base64>`, separadas por espaço.

## A conta

1. Junte `{webhook-id}.{webhook-timestamp}.{corpo}`, com os pontos. O corpo são os bytes recebidos.
2. A chave é o trecho do secret depois de `whsec_`, decodificado de base64.
3. Calcule o HMAC-SHA256 e codifique o resultado em base64.
4. Aceite se o resultado for igual a **qualquer uma** das assinaturas recebidas, sem o `v1,`.
5. Recuse se o horário tiver mais de 5 minutos de diferença do seu relógio.

## Python

```python
import base64
import hashlib
import hmac
import time


def assinatura_valida(secret, cabecalhos, corpo):
    """corpo: os bytes recebidos (Flask: request.get_data(); FastAPI: await request.body())."""
    cab = {nome.lower(): valor for nome, valor in cabecalhos.items()}
    ident, quando = cab.get("webhook-id", ""), cab.get("webhook-timestamp", "")
    if not quando.isdecimal() or abs(time.time() - int(quando)) > 300:
        return False
    chave = base64.b64decode(secret.removeprefix("whsec_"))
    conta = hmac.new(chave, f"{ident}.{quando}.".encode() + corpo, hashlib.sha256).digest()
    esperada = b"v1," + base64.b64encode(conta)
    recebidas = cab.get("webhook-signature", "").encode().split()
    return any(hmac.compare_digest(esperada, recebida) for recebida in recebidas)
```

## Node.js

```javascript
const crypto = require("node:crypto");

// corpo: o Buffer recebido. No Express, use express.raw({ type: "application/json" }) na rota.
function assinaturaValida(secret, cabecalhos, corpo) {
  const ident = cabecalhos["webhook-id"] || "";
  const quando = cabecalhos["webhook-timestamp"] || "";
  if (!/^\d+$/.test(quando) || Math.abs(Date.now() / 1000 - Number(quando)) > 300) return false;
  const chave = Buffer.from(secret.replace(/^whsec_/, ""), "base64");
  const conta = crypto.createHmac("sha256", chave).update(`${ident}.${quando}.`).update(corpo);
  const esperada = Buffer.from("v1," + conta.digest("base64"));
  return (cabecalhos["webhook-signature"] || "").split(" ").some((recebida) => {
    const outra = Buffer.from(recebida);
    return outra.length === esperada.length && crypto.timingSafeEqual(outra, esperada);
  });
}
```

## PHP

```php
// $servidor: $_SERVER. $corpo: file_get_contents('php://input').
function assinatura_valida(string $secret, array $servidor, string $corpo): bool
{
    $ident = $servidor['HTTP_WEBHOOK_ID'] ?? '';
    $quando = $servidor['HTTP_WEBHOOK_TIMESTAMP'] ?? '';
    if (!ctype_digit($quando) || abs(time() - (int) $quando) > 300) {
        return false;
    }
    $chave = base64_decode(preg_replace('/^whsec_/', '', $secret));
    $conta = hash_hmac('sha256', "$ident.$quando.$corpo", $chave, true);
    $esperada = 'v1,' . base64_encode($conta);
    foreach (explode(' ', $servidor['HTTP_WEBHOOK_SIGNATURE'] ?? '') as $recebida) {
        if (hash_equals($esperada, $recebida)) {
            return true;
        }
    }
    return false;
}
```

## Erros mais comuns

- **Usar o JSON depois de interpretado.** Converter e gerar de novo muda espaços e acentos. Leia o
  corpo bruto antes de tudo.
- **Usar o secret como texto.** Tire o `whsec_` e decodifique o base64.
- **Comparar o cabeçalho inteiro.** Ele pode ter mais de uma assinatura, principalmente durante a
  troca do secret.
- **Relógio do servidor atrasado.** Ative a sincronização de horário (NTP).

## Como responder

1. Confira a assinatura. Se não conferir, responda `401`: o envio será tentado de novo.
2. Guarde o webhook no seu banco ou na sua fila. Se o `webhook-id` já foi recebido, é uma repetição:
   só confirme.
3. Responda `200` (ou outro código 2xx) em até {prazo} segundos.
4. Processe depois de responder.

Responda só **depois de guardar**: confirmado, o webhook não é enviado de novo. E não espere o
processamento terminar: passou do prazo, o envio conta como falha e chega repetido.

Guarde o secret como uma senha: no cofre ou numa variável de ambiente, nunca no código.
