// Registro do receptor de teste (nó Code de GET .../webhook/mensageiro-e2e-log).
// ?run=<id do teste> filtra pelas chaves daquele teste; ?limpar=1 apaga o registro.
const query = $input.first().json.query || {};
const memoria = $getWorkflowStaticData('global');
if (query.limpar === '1') {
  memoria.log = [];
  memoria.ultimas = {};
}
const log = memoria.log || [];
const filtro = query.run ? `-${query.run}-` : null;
const itens = filtro ? log.filter((r) => String(r.chave).includes(filtro)) : log.slice(-50);
return [{ json: { status: 200, resposta: { total: itens.length, itens } } }];
