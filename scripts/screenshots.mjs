// Prints do painel com dados de demonstração. Chamado por scripts/screenshots.py.
// Uso: node scripts/screenshots.mjs <base_url> <token> <pasta_saida> [token_somente_leitura]
import { createHmac } from "node:crypto";
import { createRequire } from "node:module";
const require = createRequire(import.meta.url);
const { chromium } = require("playwright");

const [base, token, out, readonlyToken] = process.argv.slice(2);
const browser = await chromium.launch({ executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH });
const errors = [];

async function page(colorScheme = "light", tok = token) {
  const ctx = await browser.newContext({ viewport: { width: 1440, height: 900 }, deviceScaleFactor: 2, colorScheme });
  await ctx.addInitScript((t) => window.localStorage.setItem("mensageiro.token", t), tok);
  const p = await ctx.newPage();
  p.on("pageerror", (e) => errors.push(e.stack || String(e)));
  p.on("console", (m) => { if (m.type() === "error") errors.push(m.text()); });
  return p;
}
async function ready(p, path = "/dashboard") {
  await p.goto(base + path);
  await p.waitForSelector("#kpis .kpi");
  await p.waitForSelector("#list tr");
  await p.waitForTimeout(400);
}

const p = await page();
await ready(p);
await p.screenshot({ path: `${out}/painel.png`, fullPage: true });

await p.selectOption("#g-by", "user_id");
await p.waitForTimeout(400);
await p.fill("#f-user", "102");
await p.click("#f-apply");
await p.waitForTimeout(500);
await p.evaluate(() => window.scrollTo(0, 0));  // página inteira: cabeçalho fixo no topo
await p.screenshot({ path: `${out}/filtro-usuario.png`, fullPage: true });

// Filtro ativo vira chip removível.
const chips = await p.locator("#f-chips button").count();
if (chips !== 1) errors.push("esperava 1 chip de filtro, veio " + chips);
await p.locator("#f-chips button").first().click();
await p.waitForTimeout(300);
if ((await p.inputValue("#f-user")) !== "") errors.push("remover o chip não limpou o filtro");
await p.click("#f-clear");
await p.waitForTimeout(300);
await p.evaluate(() => openDetail("107:5601"));
await p.waitForSelector("#drawer[open]");
await p.waitForTimeout(300);
await p.screenshot({ path: `${out}/detalhe.png` });
if (!(await p.evaluate(() => location.hash.includes("open=107%3A5601")))) errors.push("detalhe aberto não foi para a URL");
await p.keyboard.press("Escape");
await p.waitForSelector("#drawer", { state: "hidden" });

await p.click('.tabs button[data-tab="ignored"]');
await p.selectOption("#i-status", "");
await p.click("#i-apply");
await p.waitForSelector("#ignored tr td");
await p.waitForTimeout(300);
await p.locator(".tabs").scrollIntoViewIfNeeded();
await p.screenshot({ path: `${out}/ignorados.png` });

await p.click('.tabs button[data-tab="audit"]');
await p.waitForSelector("#audit tr td");
await p.waitForTimeout(300);
await p.locator(".tabs").scrollIntoViewIfNeeded();
await p.screenshot({ path: `${out}/auditoria.png` });

const dark = await page("dark");
await ready(dark);
await dark.screenshot({ path: `${out}/painel-escuro.png` });

if (readonlyToken) {
  // Link com filtros no fragmento da URL + token só de leitura: sem botões de ação.
  const ro = await page("light", readonlyToken);
  await ready(ro, "/dashboard#tab=webhooks&user=102&gby=user_id&gsort=failing");
  await ro.waitForTimeout(400);
  const state = await ro.evaluate(() => ({
    user: document.getElementById("f-user").value,
    by: document.getElementById("g-by").value,
    readonly: document.body.classList.contains("readonly"),
    abortVisible: document.getElementById("a-abort").offsetParent !== null,
  }));
  if (state.user !== "102" || state.by !== "user_id" || !state.readonly || state.abortVisible) {
    errors.push("estado da URL ou modo somente leitura não aplicado: " + JSON.stringify(state));
  }
  await ro.evaluate(() => window.scrollTo(0, 0));
  await ro.screenshot({ path: `${out}/somente-leitura.png`, fullPage: true });
}

// Painel compartilhado (D-44): link de um cliente, aberto sem token, como num iframe.
const created = await fetch(base + "/v1/shares/102", {
  method: "POST", headers: { authorization: "Bearer " + token },
});
if (created.status !== 201) errors.push("criar link compartilhado: HTTP " + created.status);
const link = await created.json();
const shctx = await browser.newContext({ viewport: { width: 1100, height: 760 }, deviceScaleFactor: 2 });
const sh = await shctx.newPage();
sh.on("pageerror", (e) => errors.push(e.stack || String(e)));
sh.on("console", (m) => { if (m.type() === "error") errors.push(m.text()); });
await sh.goto(base + link.path);
await sh.waitForSelector("#kpis .kpi");
await sh.waitForSelector("#recent tr td");
await sh.waitForTimeout(300);
await sh.screenshot({ path: `${out}/compartilhado.png`, fullPage: true });
// Dentro de um iframe de outra origem (frame-ancestors padrão "*").
await sh.setContent(`<body style="margin:0;font:14px system-ui;background:#e9edf3">
  <div style="padding:10px 16px"><b>Intranet do cliente</b> · monitoramento</div>
  <iframe src="${base}${link.path}?atualizar=60" style="width:100%;height:700px;border:0"></iframe></body>`);
const frame = sh.frameLocator("iframe");
await frame.locator("#recent tr td").first().waitFor();
await sh.waitForTimeout(300);
await sh.screenshot({ path: `${out}/compartilhado-iframe.png` });

// Gerar o link pelo painel (D-48): filtro de user_id + "Compartilhar painel deste cliente…".
await p.click('.tabs button[data-tab="webhooks"]');
await p.evaluate(() => { document.getElementById("f-user").value = "103"; });
await p.click("#a-share");
await p.waitForSelector("#ask[open]");
await p.waitForTimeout(200);
await p.screenshot({ path: `${out}/confirmacao.png` });
await p.click("#ask-ok");
await p.waitForSelector("#drawer[open]");
await p.waitForTimeout(300);
await p.screenshot({ path: `${out}/compartilhar.png` });
await p.click("#drawer-close");
await p.click('.tabs button[data-tab="shares"]');
await p.waitForSelector("#shares tr td");
await p.waitForTimeout(300);
await p.locator(".tabs").scrollIntoViewIfNeeded();
await p.screenshot({ path: `${out}/links-compartilhados.png` });

// Link de análise de hoje (D-74): a gaveta mostra o link; ele abre sem token e explica os dados.
await p.click("#s-analysis");
await p.waitForSelector("#drawer[open] pre");
const analysisUrl = (await p.locator("#drawer pre").first().textContent()).trim();
const doc = await fetch(analysisUrl);
const docText = await doc.text();
if (doc.status !== 200 || !docText.includes("Perguntas sugeridas")) errors.push(`link de análise: ${doc.status}`);
const resumo = await fetch(analysisUrl + "/resumo.json");
if (resumo.status !== 200 || !(await resumo.json()).destinos) errors.push(`resumo do link de análise: ${resumo.status}`);
await p.reload();
await p.click('.tabs button[data-tab="shares"]');
await p.click("#s-analysis");
await p.waitForSelector("#drawer[open] td.mono");  // o acesso acima aparece na lista
await p.waitForTimeout(300);
await p.screenshot({ path: `${out}/link-analise.png` });
await p.click("#drawer-close");
await p.waitForSelector("#drawer", { state: "hidden" });
if (!/^v\d/.test(await p.locator("#version").textContent())) errors.push("versão fora do cabeçalho");

// Detalhe com falhas: a coluna de classe do erro (D-74) aparece na tabela de tentativas.
await p.evaluate(() => openDetail("102:5101"));
await p.waitForSelector("#drawer[open] td:has-text('http_5xx')");
await p.keyboard.press("Escape");
await p.waitForSelector("#drawer", { state: "hidden" });
await p.waitForFunction(() => !location.hash.includes("open="));  // o reload abaixo não reabre

// Bloqueios (D-51, D-58): três tentativas com token errado de um IP de documentação (fica em
// observação) e um IP banido à mão.
for (let i = 0; i < 3; i++) {
  await fetch(base + "/v1/webhooks/x:1", {
    method: "PUT",
    headers: { authorization: "Bearer chave-errada", "x-demo-client-ip": "203.0.113.7", "content-type": "application/json" },
    body: "{}",
  });
}
await fetch(base + "/v1/bans/198.51.100.23", { method: "POST", headers: { authorization: "Bearer " + token } });
await p.reload();
await p.click('.tabs button[data-tab="bans"]');
await p.waitForSelector("#bans tr td");
await p.waitForSelector("#watching tr td");
await p.waitForTimeout(300);
await p.evaluate(() => document.querySelector(".tabs").scrollIntoView({ block: "start" }));
await p.screenshot({ path: `${out}/bloqueios.png` });

// Liberar um ignorado pela caixa de confirmação, com nota; a nota chega à auditoria.
await p.click('.tabs button[data-tab="ignored"]');
await p.selectOption("#i-status", "ignored");
await p.locator("#ignored button.primary").first().click();
await p.waitForSelector("#ask[open]");
await p.fill("#ask-note", "liberado pelo teste dos prints");
await p.click("#ask-ok");
await p.waitForSelector("#toast:popover-open");
await p.click('.tabs button[data-tab="audit"]');
await p.waitForSelector("#audit td:has-text('liberado pelo teste dos prints')");

// Destinos (D-82): cadastrar com cabeçalho, testar, pausar e retomar pelo painel.
await p.click('.tabs button[data-tab="destinations"]');
await p.click("#d-new");
await p.fill("#d-pattern", " 127.0.0.1 ");
await p.locator("#d-form input").nth(1).fill("X-Api-Key");
await p.locator("#d-form input").nth(2).fill("chave-combinada");
await p.waitForFunction(() => /Alcança|Nenhuma/.test(document.getElementById("d-reach").textContent));
await p.waitForTimeout(200);
await p.screenshot({ path: `${out}/destino-cadastro.png` });
await p.click("#d-save");
await p.waitForSelector("#destinations td:has-text('chave-combinada')");
await p.locator("#destinations button:has-text('Testar')").click();
await p.click("#ask-ok");
await p.waitForSelector("#drawer[open] dd:has-text('X-Api-Key')");
await p.click("#drawer-close");
// Assinatura do destino (D-85): gerar, enviar o link, abrir como cliente e conferir nos dois lados.
await p.locator("#destinations button:has-text('Configurar…')").click();
await p.click("#g-create");
await p.click("#g-link");
const secretLink = await p.locator("#drawer #issued").textContent();
if (!secretLink.includes("/assinatura#sec_")) errors.push("link do secret inesperado: " + secretLink);
await p.waitForTimeout(300);
await p.evaluate(() => document.getElementById("toast").hidePopover());
await p.screenshot({ path: `${out}/assinatura.png` });
await p.click("#g-show");
const signingSecret = await p.locator("#g-secret").textContent();
const client = await (await browser.newContext({ viewport: { width: 1000, height: 900 } })).newPage();
client.on("pageerror", (e) => errors.push("página da assinatura: " + e.message));
await client.goto(secretLink);
await client.waitForSelector("#guide pre");
await client.screenshot({ path: `${out}/assinatura-cliente-fechado.png` });
await client.click("#open");
await client.waitForSelector("#secret:has-text('whsec_')");
if ((await client.locator("#secret").textContent()) !== signingSecret) errors.push("o link mostrou outro secret");
const stamp = Math.floor(Date.now() / 1000), sentBody = '{"pedido":123,"status":"pago"}';
const mac = createHmac("sha256", Buffer.from(signingSecret.slice(6), "base64")).update(`msg_print.${stamp}.${sentBody}`).digest("base64");
const received = `webhook-id: msg_print\nwebhook-timestamp: ${stamp}\nwebhook-signature: v1,${mac}`;
await client.fill("#headers", received);
await client.fill("#body", '{ "pedido": 123, "status": "pago" }');
await client.click("#check");
await client.waitForSelector("#result:has-text('reformatado')");
await client.screenshot({ path: `${out}/assinatura-cliente.png`, fullPage: true });
await client.setViewportSize({ width: 390, height: 844 });
if (await client.evaluate(() => document.documentElement.scrollWidth > innerWidth)) errors.push("página da assinatura larga demais no celular");
await client.screenshot({ path: `${out}/assinatura-cliente-celular.png` });
await client.reload();
await client.click("#open");
await client.waitForSelector("#error:has-text('já foi aberto')");
await client.context().close();
await p.fill("#g-headers", received);
await p.fill("#g-body", sentBody);
await p.click("#g-check button");
await p.waitForSelector("#g-result:has-text('a assinatura confere')");
await p.locator("#g-result").scrollIntoViewIfNeeded();
await p.screenshot({ path: `${out}/assinatura-conferir.png` });
await p.click("#g-rotate");
await p.click("#ask-ok");
await p.waitForSelector("#g-previous");
await p.click("#drawer-close");
await p.waitForFunction(() => !document.getElementById("drawer").textContent.includes("whsec_"));  // some ao fechar
await p.waitForSelector("#destinations button:has-text('Ativa…')");
await p.locator("#destinations button:has-text('Pausar')").click();
await p.fill("#d-reason", "manutenção do cliente");
await p.click("#d-pause");
await p.waitForSelector("#destinations td:has-text('pausado')");
await p.waitForTimeout(400);
await p.evaluate(() => { document.getElementById("toast").hidePopover(); document.querySelector(".tabs").scrollIntoView({ block: "start" }); });
await p.screenshot({ path: `${out}/destinos.png` });
// A aba se atualiza com o resto do painel, e as pausadas têm situação própria (D-83).
await Promise.all([p.waitForResponse((r) => r.url().endsWith("/v1/destinations")), p.click("#refresh")]);
await p.click('.tabs button[data-tab="webhooks"]');
await p.click("#f-clear");
await p.selectOption("#f-situation", "paused");
await p.click("#f-apply");
await p.waitForSelector("#list td:has-text('pausado')");
if (await p.locator("#list td:has-text('aguardando')").count()) errors.push("pausada listada como aguardando");
const [abort] = await Promise.all([p.waitForRequest((r) => r.url().includes("/v1/bulk/abort")), p.click("#a-abort")]);
if (!abort.url().includes("situation=paused")) errors.push("abortar ignorou a situação filtrada: " + abort.url());
await p.waitForSelector("#ask[open]");
await p.keyboard.press("Escape");
await p.click("#f-clear");
await p.click('.tabs button[data-tab="destinations"]');
await p.locator("#destinations button:has-text('Retomar')").click();
await p.waitForSelector("#destinations td:has-text('ativo')");
// Lote (D-84): pausa pela aba Webhooks, com o destino filtrado e ainda sem cadastro.
await p.click('.tabs button[data-tab="webhooks"]');
await p.click("#a-pause");
await p.waitForSelector("#toast:has-text('Filtre por host')");
await p.evaluate(() => { document.getElementById("f-more").open = true; });
const { items: [late] } = await (await fetch(base + "/v1/webhooks?status=pending&host=127.0.0.1&limit=1", { headers: { authorization: "Bearer " + token } })).json();
const target = late.url.split("/").slice(0, 4).join("/");  // esquema, host e o primeiro trecho do caminho
await p.fill("#f-url", target);
await p.click("#f-apply");
await p.click("#a-pause");
await p.waitForSelector("#drawer[open] :text('todos os clientes')");
await p.fill("#d-reason", "migração do cliente");
await p.waitForTimeout(300);
await p.screenshot({ path: `${out}/pausar-pelo-filtro.png` });
await p.click("#d-pause");
await p.waitForSelector("#toast:has-text('Destino pausado')");
// Lote na aba Destinos: seleciona todos, pausa e retoma juntos; a seleção resiste à atualização.
await p.click('.tabs button[data-tab="destinations"]');
await p.waitForSelector(`#destinations td:has-text('${target}*')`);
await p.check("#d-all");
await Promise.all([p.waitForResponse((r) => r.url().endsWith("/v1/destinations")), p.click("#refresh")]);
await p.waitForSelector("#d-selected:has-text('2 selecionado(s)')");
await p.waitForTimeout(200);
await p.evaluate(() => { document.getElementById("toast").hidePopover(); document.querySelector(".tabs").scrollIntoView({ block: "start" }); });
await p.screenshot({ path: `${out}/destinos-lote.png` });
await p.click("#d-pause-many");
await p.click("#d-pause");
await p.waitForSelector("#toast:has-text('2 destinos pausados')");
await p.waitForFunction(() => document.querySelectorAll("#destinations .sit.warning").length === 2);
// "Tentar pendentes agora" diz que o destino está pausado, em vez de só "0 antecipadas".
await p.click('.tabs button[data-tab="webhooks"]');
await p.click("#a-retry");
await p.waitForSelector("#toast:has-text('de destino pausado')");
await p.click("#a-resume");
await p.waitForSelector("#toast:has-text('seguem paradas por outro cadastro')");
await p.click('.tabs button[data-tab="destinations"]');
await p.check("#d-all");
await p.click("#d-resume-many");
await p.waitForSelector("#toast:has-text('2 destinos retomados')");
await p.waitForFunction(() => !document.querySelector("#destinations .sit.warning"));
// Link compartilhado por destino: gera pelo filtro, abre sem token e aparece na aba de links.
await p.click('.tabs button[data-tab="webhooks"]');
await p.click("#a-share");
await p.waitForSelector("#ask-text:has-text('todos os clientes')");
await p.click("#ask-ok");
const destinationLink = await p.locator("#drawer[open] pre").first().textContent();
await p.click("#drawer-close");
const outsider = await (await browser.newContext({ viewport: { width: 1280, height: 900 } })).newPage();
await outsider.goto(destinationLink);
await outsider.waitForSelector(`#who:has-text('destino ${target}*')`);
await outsider.waitForSelector("#recent td.key");
await outsider.screenshot({ path: `${out}/link-do-destino.png` });
await outsider.context().close();
await p.click('.tabs button[data-tab="shares"]');
await p.waitForSelector(`#shares td:has-text('${target}*')`);
await p.locator("#shares tr:has-text('127.0.0.1') button:has-text('Revogar')").click();
await p.click("#ask-ok");
await p.waitForSelector("#toast:has-text('Link revogado')");
if ((await fetch(destinationLink)).status !== 404) errors.push("link de destino revogado ainda abre");
await p.click('.tabs button[data-tab="destinations"]');
for (let left = 2; left; left--) {
  await p.waitForFunction((n) => document.querySelectorAll("#destinations input").length === n, left);
  await p.locator("#destinations button:has-text('Remover')").first().click();
  await p.click("#ask-ok");
}
await p.waitForSelector("#destinations td:has-text('Nenhum destino cadastrado')");
await p.click('.tabs button[data-tab="webhooks"]');
await p.click("#f-clear");

// Tema manual: o botão alterna e fica guardado no navegador.
await p.click("#theme");
const theme = await p.evaluate(() => [document.documentElement.dataset.theme, localStorage.getItem("mensageiro.tema")]);
if (theme[0] !== "light" || theme[1] !== "light") errors.push("tema manual não aplicado: " + theme);

// Celular: tabelas rolam na horizontal, sem estourar a página.
const mctx = await browser.newContext({ viewport: { width: 390, height: 844 }, deviceScaleFactor: 2 });
await mctx.addInitScript((t) => window.localStorage.setItem("mensageiro.token", t), token);
const m = await mctx.newPage();
m.on("pageerror", (e) => errors.push(e.stack || String(e)));
m.on("console", (msg) => { if (msg.type() === "error") errors.push(msg.text()); });
await ready(m);
const overflow = await m.evaluate(() => document.documentElement.scrollWidth - window.innerWidth);
const headerHeight = await m.evaluate(() => document.querySelector("header").offsetHeight);
if (headerHeight > 60) errors.push(`cabeçalho do celular com ${headerHeight}px`);
if (overflow > 0) errors.push(`página do celular estoura ${overflow}px na horizontal`);
// Alerta com texto longo sem espaço (ex.: config_warning com nome de variável) quebra a linha.
const alertOverflow = await m.evaluate(() => {
  const long = "MENSAGEIRO_BLOCK_PRIVATE_DESTINATIONS=false".repeat(2);
  const el = h("div", { class: "alert warning" }, h("b", {}, long), h("span", { class: "pill warning" }, "atenção"),
    h("span", { class: "msg" }, long));
  document.getElementById("alerts").append(el);
  const extra = document.documentElement.scrollWidth - window.innerWidth;
  el.remove();
  return extra;
});
if (alertOverflow > 0) errors.push(`alerta com texto longo estoura ${alertOverflow}px no celular`);
await m.screenshot({ path: `${out}/celular.png` });

// Análise compartilhada: dados, filtros, cópia, links e largura no celular.
const analysisInfo = await (await fetch(base + "/v1/analysis-link", {headers: {authorization: "Bearer " + token}})).json();
const analysisPage = await page();
await analysisPage.goto(base + analysisInfo.path + "/painel?dias=1");
await analysisPage.waitForFunction(() => !document.querySelector("#copiar").disabled);
if (!(await analysisPage.locator("#compacto").inputValue()).includes("Resumo de operação")) errors.push("resumo compacto ausente");
await analysisPage.screenshot({path: `${out}/analise.png`, fullPage: true});
await analysisPage.selectOption("#dias", "7");
await analysisPage.locator("#periodo button").click();
await analysisPage.waitForFunction(() => !document.querySelector("#copiar").disabled && location.search === "?dias=7");
if (!(await analysisPage.locator("#json").getAttribute("href")).includes("dias=7")) errors.push("período não propagado");
await analysisPage.context().grantPermissions(["clipboard-read", "clipboard-write"]);
await analysisPage.locator("#copiar").click();
await analysisPage.waitForFunction(() => document.querySelector("#status").textContent === "Resumo copiado.");
if (!(await analysisPage.evaluate(() => navigator.clipboard.readText())).includes("/resumo.json?dias=7")) errors.push("cópia incompleta");
await analysisPage.setViewportSize({width: 390, height: 844});
if (await analysisPage.evaluate(() => document.documentElement.scrollWidth > innerWidth)) errors.push("análise estoura no celular");
await analysisPage.screenshot({path: `${out}/analise-celular.png`, fullPage: true});

const apps = await page();
await ready(apps);
await apps.click("#supervisors");
await apps.fill("#sup-name","Plantão");
await apps.selectOption("#sup-scope","1");
await apps.click("#sup-create");
await apps.waitForSelector("#issued");
async function verifySupervisor(credential, global) {
  const view = await page("light","");
  const routes = [];
  view.on("request", req => {
    const path = new URL(req.url()).pathname;
    if (path.startsWith("/v1/")) routes.push(path);
  });
  await view.goto(base+"/dashboard");
  await view.fill("#token",credential);
  await view.click("#enter");
  await view.waitForSelector("#op-detail .kpi");
  if (global) await view.getByText("Incidentes encerrados · 30 dias").waitFor();
  if (await view.isVisible("#app") || await view.isVisible("#refresh") ||
      await view.evaluate(()=>!!localStorage.getItem("mensageiro.token"))) errors.push("isolamento da supervisão");
  if (routes.some(r=>r!=="/v1/whoami" && (!r.startsWith("/v1/operations/") || (!global && r.includes("infrastructure"))))) errors.push("consulta fora do escopo");
  if (/null|undefined|\[object /.test(await view.innerText("#operations"))) errors.push("conteúdo incorreto na supervisão");
  if (global) await view.screenshot({path:out+"/supervisao.png",fullPage:true});
  await view.setViewportSize({width:390,height:844});
  if (await view.evaluate(()=>document.documentElement.scrollWidth>innerWidth)) errors.push("supervisão estoura no celular");
  await view.click("#logout");
  await view.waitForSelector("#login");
  if (await view.locator("#operations .kpi").count()) errors.push("dados após encerrar supervisão");
  await view.close();
}
await verifySupervisor(await apps.textContent("#issued"),false);
await apps.locator("#drawer-tools button").first().click();
await apps.getByRole("button",{name:"Revogar",exact:true}).click();
await apps.click("#ask-ok");
await apps.getByText("Revogada",{exact:true}).waitFor();
const globalKey = await apps.request.post(base+"/v1/supervisors",{headers:{Authorization:"Bearer "+token},data:{name:"Global",source_id:null}});
const globalData = await globalKey.json();
await verifySupervisor(globalData.token,true);
await apps.request.delete(base+"/v1/supervisors/"+globalData.id,{headers:{Authorization:"Bearer "+token}});
await apps.keyboard.press("Escape");
await apps.click("#applications");
await apps.waitForSelector("#source-name");
await apps.waitForTimeout(250);
await apps.screenshot({path:out+"/aplicacoes.png"});
await apps.click("#usage-report");
await apps.getByText("Consumo por aplicação", {exact:true}).waitFor();
await apps.locator("#drawer-tools button").first().click();
await apps.fill("#source-name", "Loja");
await apps.fill("#source-slug", "loja");
await apps.getByText("Criar aplicação", {exact:true}).click();
await apps.fill("#silence-minutes", "60");
await apps.click("#save-monitor");
await apps.getByRole("button",{name:"Loja",exact:true}).click();
if (await apps.inputValue("#silence-minutes") !== "60") errors.push("monitor não persistiu");
await apps.fill("#credential-name", "Integração");
if (!(await apps.locator("#permission-help").innerText()).includes("Links de clientes")) errors.push("publicador sem orientação de administração");
let issuedRequests = 0;
await apps.route("**/v1/sources/2/tokens", async route => {
  issuedRequests++;
  await new Promise(resolve => setTimeout(resolve, 150));
  await route.continue();
});
await apps.locator("#issue").evaluate(button => {
  button.dispatchEvent(new MouseEvent("click", {bubbles:true}));
  button.dispatchEvent(new MouseEvent("click", {bubbles:true}));
});
await apps.waitForSelector("#issued");
if (issuedRequests !== 1) errors.push("clique duplicado gerou mais de um token");
await apps.getByText("Todas", {exact:true}).click();
await apps.getByRole("button",{name:"Loja",exact:true}).click();
await apps.getByRole("button",{name:"Revogar",exact:true}).click();
await apps.click("#ask-ok");
await apps.getByText("Revogado", {exact:true}).waitFor();
await apps.getByText("Abrir painel", {exact:true}).click();
await apps.waitForURL(/app=2/);
await apps.waitForSelector("#kpis .kpi");
if (await apps.inputValue("#source") !== "2") errors.push("aplicação incorreta");
// Consultas substituídas continuam silenciosas; prazos e falhas de escrita são distintos.
const network = await page();
await ready(network);
await network.locator("#auto").uncheck();
await network.clock.install();
for (const method of ["GET", "POST"]) {
  let pendingRoute;
  const requested = new Promise(resolve => { pendingRoute = resolve; });
  let calls = 0;
  await network.route("**/v1/quick-test", route => { calls++; pendingRoute(route); });
  const result = network.evaluate(method => api("/v1/quick-test", {method}).then(() => "sucesso", e => e.message), method);
  const route = await requested;
  await network.clock.fastForward(16000);
  const message = await result;
  if (!message.includes(method === "GET" ? "Tempo de consulta excedido" : "Resultado incerto")) errors.push("timeout sem orientação: " + message);
  if (calls !== 1) errors.push("operação repetida automaticamente");
  await route.abort().catch(() => {});
  await network.unroute("**/v1/quick-test");
}
await network.evaluate(async () => {
  const controller = new AbortController(); controller.abort();
  try { await api("/v1/quick-test", {signal:controller.signal}); }
  catch (e) { if (e.name === "AbortError") return; }
  throw new Error("cancelamento de consulta não preservou AbortError");
});
const lost = await network.evaluate(async () => {
  const original = window.fetch;
  window.fetch = async () => new Response("<html>502</html>", {status:502});
  try { await api("/v1/quick-test", {method:"POST"}); }
  catch (e) { return e.message; }
  finally { window.fetch = original; }
});
if (!lost?.includes("Resultado incerto")) errors.push("502 administrativo sem resultado incerto");
// Submissão repetida não atravessa a confirmação de criação de link.
await network.clock.resume();
await network.locator("[data-tab=shares]").click();
await network.fill("#s-user", "cliente-quick-wins");
let shareReads = 0;
await network.route("**/v1/shares", async route => {
  shareReads++; await new Promise(resolve => setTimeout(resolve, 150)); await route.continue();
});
await network.locator("#s-form").evaluate(form => {
  form.dispatchEvent(new Event("submit", {bubbles:true,cancelable:true}));
  form.dispatchEvent(new Event("submit", {bubbles:true,cancelable:true}));
});
await network.waitForSelector("#ask-ok");
if (shareReads !== 1) errors.push("submissão duplicada iniciou mais de uma criação");
await network.click("#ask-ok");
await network.getByText("Link do cliente cliente-quick-wins", {exact:true}).waitFor();
await browser.close();
if (errors.length) {
  console.error("erros no navegador:\n" + errors.join("\n"));
  process.exit(1);
}
console.log("prints em " + out);
