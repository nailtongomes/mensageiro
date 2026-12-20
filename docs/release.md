# Release e versões

Cada versão é uma tag `vX.Y.Z` no `main`. O workflow `release` (pelo botão *Run workflow* ou por
um `git push` da tag) roda a suíte, o teste de atualização a partir da versão anterior e o
benchmark. Se tudo passar, ele publica a
imagem multi-arquitetura (amd64 e arm64) em `ghcr.io/nailtongomes/mensageiro`, com SBOM,
proveniência e atestado, e cria a release no GitHub (D-53).

## Versões (SemVer)

| Mudança | Versão | Exemplo |
|---|---|---|
| Correção sem mudança de contrato | patch: `1.0.1` | bug no worker, texto de alerta |
| Campo, rota, opção ou variável nova (compatível) | minor: `1.1.0` | `GET /v1/info` ganha um campo |
| Algo deixa de funcionar como antes para quem já integra | major: `2.0.0` | rota removida, cabeçalho renomeado |
| Pré-release para testar em produção | `1.1.0-rc.1` | não recebe `latest` nem `1.1` |

Migration nova é, no mínimo, minor, e só avança: a 1.1 migra o banco da 1.0, mas a 1.0 não lê
um banco já migrado pela 1.1. Para voltar, restaure o backup feito antes da atualização.

## Tags da imagem

Uma release `v1.2.3` publica `1.2.3`, `1.2`, `1`, `latest` e `sha-<commit>`. Em produção, fixe a
versão exata (`:1.2.3`) no compose. Atualizar é trocar a tag de propósito, depois de ler o
`CHANGELOG.md`. Evite `latest`: um `docker compose pull` não deve trocar a versão sem você saber.

Para fixar também o conteúdo (imune a uma tag republicada), use o digest que aparece na release:
`ghcr.io/nailtongomes/mensageiro:1.13.0@sha256:...`.

## Como lançar

1. No PR, mova os itens de `## [Não lançado]` do `CHANGELOG.md` para `## [X.Y.Z] - AAAA-MM-DD` e
   atualize também `server._mcp_server.version` em `integrations/mensageiro_mcp.py` (o teste STDIO confere o valor).
   Suba a versão em `pyproject.toml` e `src/mensageiro/__init__.py` (o teste
   `test_version_is_consistent_and_in_changelog` confere os três), depois rode `uv lock`. Troque
   também a tag da imagem (`ghcr.io/nailtongomes/mensageiro:X.Y.Z`) nos compose, no
   `deploy/.env.example` e nos docs; `test_image_tag_matches_version` aponta o que faltar.
2. Faça o merge com o CI verde.
3. O release inicia automaticamente após o merge de uma versão nova ([D-78](decisoes.md)).
   Para retomar uma publicação que falhou, use a aba **Actions** → workflow **release** → **Run
   workflow**, com a branch `main`. O workflow lê a versão do `pyproject.toml`, confere a seção
   no `CHANGELOG.md` e recusa uma versão que já tem tag. A tag `vX.Y.Z` só é criada no fim,
   junto com a release, se tudo passar. Pelo celular (app do GitHub) ou pela linha de comando:

   ```bash
   gh workflow run release.yml --ref main
   ```

   Também vale criar e enviar a tag do commit do merge, como antes:

   ```bash
   git tag -a vX.Y.Z -m "mensageiro X.Y.Z" <commit-do-merge>
   ```

   ```bash
   git push origin vX.Y.Z
   ```

4. Acompanhe o workflow `release`. A imagem e a release aparecem no fim.

## Manutenção contínua

- O Dependabot abre PRs das dependências Python (semanal), das GitHub Actions e das imagens do
  Dockerfile e dos compose (mensal). A imagem do mensageiro e as versões maiores do PostgreSQL
  ficam de fora: atualizar o PostgreSQL de versão maior exige dump e restore.
- O workflow `varredura semanal` passa a imagem da última release pelo Trivy e as dependências
  travadas pelo pip-audit toda segunda. Achou algo com correção: abre (ou comenta) a issue
  "Varredura semanal: vulnerabilidades com correção disponível". Se for só pacote do Debian,
  basta lançar uma versão patch: o build do release refaz o `apt-get upgrade` mesmo com a imagem
  base igual (`APT_REFRESH` muda a cada execução; o CI refaz uma vez por dia). Quando a varredura
  volta a passar, a issue é fechada sozinha. Erro do próprio Trivy ou do pip-audit (limite de
  download da base, rede) faz o job falhar sem abrir a issue: rode de novo.

## Atualizar a produção

1. Com SQLite, a partir da 1.1.0 a cópia antes da migration é automática
   (`/data/backup/pre-migracao-*`, [D-54](decisoes.md)); confira se há espaço em disco. Com
   PostgreSQL, faça o `pg_dump`. Guarde `MENSAGEIRO_ENCRYPTION_KEYS` à parte.
2. Troque a tag da imagem no compose e rode `docker compose pull && docker compose up -d` na
   pasta `deploy/`. O `.env` tem `COMPOSE_FILE` (a partir da 1.2.1): sem ele, o Compose sobe
   para a raiz do repositório e usa o compose de demonstração. As
   migrations rodam na partida (`MENSAGEIRO_AUTO_MIGRATE`, ligado por padrão), antes de a porta
   abrir: durante a parada, as migrations e a cópia pré-migração, a conexão é recusada. O Caddy
   segura as requisições e tenta de novo por até 30 s ([operação](operacao.md#proxy-reverso-obrigatório-em-produção));
   uma cópia grande que passe disso vira `502` até o serviço subir.
3. Confira: `GET /health` (versão nova), `POST /v1/smoke` (`200`) e, se quiser,
   `mensageiro adequacy` contra a URL de produção.
4. Para voltar: pare o serviço, restaure a cópia `pre-migracao-*` (ou o `pg_dump`) e suba a tag
   anterior (ver [operação](operacao.md#backup)).

## Antes da primeira produção: a demo

```bash
docker build -t mensageiro:dev .
```

```bash
docker run --rm -p 8080:8080 mensageiro:dev demo
```

O painel fica em `http://localhost:8080/dashboard` (token `demo`). Os dados são fictícios e os
destinos são `test://`: nada sai para a rede. Uma thread cria pedidos novos a cada ~10 s. Para
os dados sobreviverem a um reinício, use um volume nomeado e `demo --keep`:

```bash
docker run --rm -p 127.0.0.1:8080:8080 -v mensageiro-demo:/data mensageiro:dev demo --keep
```

Uma pasta do host (`-v $PWD/demo:/data`) é criada pelo Docker como root, e o container roda
como o usuário `10001`: a demo não consegue gravar. Se quiser a pasta, rode antes
`sudo chown 10001:10001 demo`.

### Release automático a partir da 1.8.0

Ao fazer merge na main com uma versão sem tag, o workflow `release` inicia automaticamente os
mesmos gates do disparo manual. Atualize juntos `pyproject.toml`, `src/mensageiro/__init__.py`,
`uv.lock` e `CHANGELOG.md` no PR. Pushes de uma versão já publicada pulam a publicação.
O botão manual permanece disponível para retomar uma publicação que falhou.
