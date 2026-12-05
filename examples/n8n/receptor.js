// Receptor de teste do mensageiro (nó Code do fluxo "mensageiro: receptor E2E").
// Confere a assinatura (Standard Webhooks), a ordem por chave e responde ao mensageiro.
// JavaScript puro: não precisa liberar o módulo crypto (NODE_FUNCTION_ALLOW_BUILTIN) no n8n.
//
// Na URL do webhook (o FlaskHub monta isso no teste):
//   ?falhar=N     responde 503 nas N primeiras tentativas (testa retentativa)
//   ?status=410   responde sempre esse código (testa 410, 404, 500...)
//   ?verify_code=X  responde 422 se o payload não trouxer esse verify_code (campo protegido
//                   chega com o valor real no destino, D-36)
//
// A resposta vai para o mensageiro: em falha, o trecho aparece no painel (detalhe do webhook,
// "resposta"), então cada recusa diz o motivo.

// Segredo do teste: o mesmo de MENSAGEIRO_E2E_SECRET no FlaskHub (whsec_...).
const SEGREDO = 'whsec_COLE_AQUI_O_SEGREDO_DO_TESTE';
const TOLERANCIA_SEGUNDOS = 300; // relógio do n8n x do mensageiro
const LOG_MAX = 300; // entradas guardadas para GET .../mensageiro-e2e-log

// ------------------------------------------------------------------ SHA-256 e HMAC
function sha256(bytes) {
  const K = [
    0x428a2f98, 0x71374491, 0xb5c0fbcf, 0xe9b5dba5, 0x3956c25b, 0x59f111f1, 0x923f82a4, 0xab1c5ed5,
    0xd807aa98, 0x12835b01, 0x243185be, 0x550c7dc3, 0x72be5d74, 0x80deb1fe, 0x9bdc06a7, 0xc19bf174,
    0xe49b69c1, 0xefbe4786, 0x0fc19dc6, 0x240ca1cc, 0x2de92c6f, 0x4a7484aa, 0x5cb0a9dc, 0x76f988da,
    0x983e5152, 0xa831c66d, 0xb00327c8, 0xbf597fc7, 0xc6e00bf3, 0xd5a79147, 0x06ca6351, 0x14292967,
    0x27b70a85, 0x2e1b2138, 0x4d2c6dfc, 0x53380d13, 0x650a7354, 0x766a0abb, 0x81c2c92e, 0x92722c85,
    0xa2bfe8a1, 0xa81a664b, 0xc24b8b70, 0xc76c51a3, 0xd192e819, 0xd6990624, 0xf40e3585, 0x106aa070,
    0x19a4c116, 0x1e376c08, 0x2748774c, 0x34b0bcb5, 0x391c0cb3, 0x4ed8aa4a, 0x5b9cca4f, 0x682e6ff3,
    0x748f82ee, 0x78a5636f, 0x84c87814, 0x8cc70208, 0x90befffa, 0xa4506ceb, 0xbef9a3f7, 0xc67178f2,
  ];
  const H = [0x6a09e667, 0xbb67ae85, 0x3c6ef372, 0xa54ff53a, 0x510e527f, 0x9b05688c, 0x1f83d9ab, 0x5be0cd19];
  const len = bytes.length;
  const total = Math.ceil((len + 9) / 64) * 64;
  const m = new Uint8Array(total);
  m.set(bytes);
  m[len] = 0x80;
  const view = new DataView(m.buffer);
  view.setUint32(total - 8, Math.floor(len / 0x20000000));
  view.setUint32(total - 4, (len * 8) >>> 0);
  const w = new Array(64);
  const ror = (x, n) => (x >>> n) | (x << (32 - n));
  for (let off = 0; off < total; off += 64) {
    for (let t = 0; t < 16; t++) w[t] = view.getUint32(off + t * 4);
    for (let t = 16; t < 64; t++) {
      const s0 = ror(w[t - 15], 7) ^ ror(w[t - 15], 18) ^ (w[t - 15] >>> 3);
      const s1 = ror(w[t - 2], 17) ^ ror(w[t - 2], 19) ^ (w[t - 2] >>> 10);
      w[t] = (w[t - 16] + s0 + w[t - 7] + s1) >>> 0;
    }
    let [a, b, c, d, e, f, g, h] = H;
    for (let t = 0; t < 64; t++) {
      const t1 = (h + (ror(e, 6) ^ ror(e, 11) ^ ror(e, 25)) + ((e & f) ^ (~e & g)) + K[t] + w[t]) >>> 0;
      const t2 = ((ror(a, 2) ^ ror(a, 13) ^ ror(a, 22)) + ((a & b) ^ (a & c) ^ (b & c))) >>> 0;
      h = g; g = f; f = e; e = (d + t1) >>> 0; d = c; c = b; b = a; a = (t1 + t2) >>> 0;
    }
    [a, b, c, d, e, f, g, h].forEach((v, i) => { H[i] = (H[i] + v) >>> 0; });
  }
  const out = new Uint8Array(32);
  const outView = new DataView(out.buffer);
  H.forEach((v, i) => outView.setUint32(i * 4, v));
  return out;
}

function hmacSha256(key, message) {
  let k = key.length > 64 ? sha256(key) : key;
  const padded = new Uint8Array(64);
  padded.set(k);
  const inner = new Uint8Array(64 + message.length);
  const outer = new Uint8Array(64 + 32);
  for (let i = 0; i < 64; i++) {
    inner[i] = padded[i] ^ 0x36;
    outer[i] = padded[i] ^ 0x5c;
  }
  inner.set(message, 64);
  outer.set(sha256(inner), 64);
  return sha256(outer);
}

function iguais(a, b) {
  if (a.length !== b.length) return false;
  let diff = 0;
  for (let i = 0; i < a.length; i++) diff |= a.charCodeAt(i) ^ b.charCodeAt(i);
  return diff === 0;
}

// "v1,<base64> v1,<base64>": durante a rotação do segredo vêm duas assinaturas.
function conferirAssinatura(segredo, id, timestamp, corpo, cabecalho) {
  if (!segredo || !segredo.startsWith('whsec_') || segredo.includes('COLE_AQUI')) {
    return { ok: false, motivo: 'segredo não configurado no nó Code do n8n (SEGREDO)' };
  }
  const chave = Uint8Array.from(Buffer.from(segredo.slice(6), 'base64'));
  const mensagem = Uint8Array.from(Buffer.from(`${id}.${timestamp}.${corpo}`, 'utf8'));
  const esperado = Buffer.from(hmacSha256(chave, mensagem)).toString('base64');
  const recebidas = String(cabecalho || '').split(' ').filter(Boolean);
  for (const assinatura of recebidas) {
    const [versao, valor] = assinatura.split(',', 2);
    if (versao === 'v1' && valor && iguais(valor, esperado)) return { ok: true, motivo: null };
  }
  return {
    ok: false,
    motivo: 'assinatura inválida: o segredo do n8n não é o mesmo do FlaskHub (MENSAGEIRO_E2E_SECRET)',
  };
}

// ------------------------------------------------------------------ requisição
const item = $input.first();
const req = item.json;
const h = req.headers || {};
const query = req.query || {};
const id = h['webhook-id'];
const timestamp = h['webhook-timestamp'];
const chaveMensageiro = h['x-mensageiro-key'] || '';
const revisao = Number(h['x-mensageiro-revision'] || 0);
const tentativa = Number(h['x-mensageiro-attempt'] || 1);

// Corpo exatamente como chegou (opção "Raw Body" do nó Webhook). Sem ela, o JSON é remontado:
// funciona para o payload do FlaskHub (sem números com casas decimais), mas o certo é o bruto.
let corpo = null;
let origemCorpo = 'bruto';
if (item.binary && item.binary.data) {
  const buffer = await this.helpers.getBinaryDataBuffer(0, 'data');
  corpo = buffer.toString('utf8');
}
if (corpo === null) {
  corpo = JSON.stringify(req.body ?? null);
  origemCorpo = 'remontado (ligue Raw Body no nó Webhook)';
}
let payload = req.body;
if (payload === undefined || typeof payload !== 'object') {
  try { payload = JSON.parse(corpo); } catch (e) { payload = null; }
}

// ------------------------------------------------------------------ decisão
const agora = Math.floor(Date.now() / 1000);
let status = 200;
let motivo = null;
let assinatura = 'ok';

if (!id || !timestamp) {
  status = 400;
  motivo = 'sem os cabeçalhos webhook-id/webhook-timestamp: a requisição não veio do mensageiro';
  assinatura = 'ausente';
} else {
  const conferida = conferirAssinatura(SEGREDO, id, timestamp, corpo, h['webhook-signature']);
  if (!conferida.ok) {
    status = conferida.motivo.startsWith('segredo') ? 500 : 401;
    motivo = conferida.motivo;
    assinatura = status === 500 ? 'sem segredo' : 'inválida';
  } else if (Math.abs(agora - Number(timestamp)) > TOLERANCIA_SEGUNDOS) {
    status = 401;
    motivo = `webhook-timestamp ${timestamp} fora da tolerância de ${TOLERANCIA_SEGUNDOS}s (relógio do servidor?)`;
  } else if (query.status) {
    status = Number(query.status);
    motivo = `status forçado pelo teste (?status=${query.status})`;
  } else if (query.verify_code && payload?.verify_code !== query.verify_code) {
    status = 422;
    motivo = `verify_code chegou como ${JSON.stringify(payload?.verify_code)}, esperado o valor real`;
  } else if (query.falhar && tentativa <= Number(query.falhar)) {
    status = 503;
    motivo = `falha controlada pelo teste: tentativa ${tentativa} de ${query.falhar}`;
  }
}

// ------------------------------------------------------------------ ordem e registro
// O registro só é gravado com o fluxo ATIVO (URL /webhook/, não /webhook-test/). É informativo:
// duas execuções simultâneas gravam o static data uma por cima da outra, e uma entrada pode
// sumir. O que vale é a resposta acima (200 só com assinatura e conteúdo conferidos).
const memoria = $getWorkflowStaticData('global');
memoria.ultimas = memoria.ultimas || {};
memoria.log = memoria.log || [];
let ordem = 'ok';
const anterior = memoria.ultimas[chaveMensageiro];
if (status === 200 && anterior) {
  if (revisao < anterior.revisao) ordem = `fora de ordem: revisão ${revisao} depois da ${anterior.revisao}`;
  else if (anterior.webhook_id === id) ordem = 'repetida (mesmo webhook-id já aceito)';
}
if (status === 200) memoria.ultimas[chaveMensageiro] = { revisao, webhook_id: id };

const registro = {
  em: new Date().toISOString(),
  chave: chaveMensageiro,
  revisao,
  tentativa,
  webhook_id: id || null,
  evento: h['x-mensageiro-event'] || null,
  source_version: h['x-mensageiro-source-version'] || null,
  resposta: status,
  motivo,
  assinatura,
  corpo: origemCorpo,
  ordem,
  atraso_segundos: timestamp ? agora - Number(timestamp) : null,
  task_status: payload?.data?.task_status ?? null,
  verify_code: payload?.verify_code ?? null,
  user_agent: h['user-agent'] || null,
};
memoria.log.push(registro);
if (memoria.log.length > LOG_MAX) memoria.log.splice(0, memoria.log.length - LOG_MAX);

const resposta = status === 200
  ? { ok: true, recebido: registro }
  : { ok: false, motivo, recebido: registro };
return [{ json: { status, resposta } }];
