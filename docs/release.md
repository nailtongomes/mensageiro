# Release e versões

Cada versão é uma tag `vX.Y.Z` no `main`. A tag dispara o workflow `release`, que roda a suíte, o
teste de atualização a partir da versão anterior e o benchmark. Se tudo passar, ele publica a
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
`ghcr.io/nailtongomes/mensageiro:1.0.0@sha256:...`.

## Como lançar

1. No PR, mova os itens de `## [Não lançado]` do `CHANGELOG.md` para `## [X.Y.Z] - AAAA-MM-DD` e
   suba a versão em `pyproject.toml` e `src/mensageiro/__init__.py` (o teste
   `test_version_is_consistent_and_in_changelog` confere os três), depois rode `uv lock`.
2. Faça o merge com o CI verde.
3. Crie a tag no commit do merge e envie:

   ```bash
   git checkout main && git pull
   ```

   ```bash
   git tag -a v1.0.0 -m "mensageiro 1.0.0"
   ```

   ```bash
   git push origin v1.0.0
   ```

4. Acompanhe o workflow `release`. A imagem e a release aparecem no fim.

## Atualizar a produção

1. Faça o backup (`mensageiro backup`, ou `pg_dump` no PostgreSQL) e guarde
   `MENSAGEIRO_ENCRYPTION_KEYS` à parte.
2. Troque a tag da imagem no compose e rode `docker compose pull && docker compose up -d`. As
   migrations rodam na partida (`MENSAGEIRO_AUTO_MIGRATE`, ligado por padrão), e `/ready` fica
   `503` até terminarem.
3. Confira: `GET /health` (versão nova), `POST /v1/smoke` (`200`) e, se quiser,
   `mensageiro adequacy` contra a URL de produção.
4. Para voltar: pare o serviço, restaure o backup e suba a tag anterior.

## Antes da primeira produção: a demo

```bash
docker build -t mensageiro:dev .
```

```bash
docker run --rm -p 8080:8080 mensageiro:dev demo
```

O painel fica em `http://localhost:8080/dashboard` (token `demo`). Os dados são fictícios e os
destinos são `test://`: nada sai para a rede. Uma thread cria pedidos novos a cada ~10 s. Com
`-v $PWD/demo:/data` e `demo --keep`, os dados sobrevivem a um reinício.
