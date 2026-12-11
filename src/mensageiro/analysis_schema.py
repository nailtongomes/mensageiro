"""Contrato público da análise, independente da versão do aplicativo."""

SCHEMA = {
    "schema_version": 1,
    "compatibilidade": "Campos novos são aditivos; mudança incompatível incrementa schema_version.",
    "unidades": {
        "eventos": "epoch em milissegundos UTC",
        "resumo": "ISO 8601 UTC",
        "ms": "milissegundos",
        "_s": "segundos",
        "taxas": "fração de 0 a 1",
    },
    "ausencia": "null significa desconhecido ou sem amostra; zero é uma contagem observada.",
    "privacidade": "Apelidos HMAC estáveis; sem payload, URL real, segredo ou texto de erro.",
    "resumo": {
        "versao": "Versão do serviço; independente de schema_version.",
        "gerado_em": "Instante de cálculo do resumo; pode vir do cache.",
        "janela": "dias, desde inclusivo e ate exclusivo, em UTC.",
        "agora": "Estado operacional no cálculo do resumo, não um histórico da janela.",
        "por_dia": "Contagens por data UTC e percentis de atraso e duração.",
        "por_hora_ultimas_48h": "Contagens por hora UTC, limitadas à janela pedida.",
        "carga": (
            "Percentis de volume nos minutos com tráfego e tamanho dos payloads em caracteres."
        ),
        "configuracao": (
            "Política global atual, que pode diferir da política histórica e por chave."
        ),
        "destinos": "Agregados por host anonimizado, não por URL individual.",
        "clientes": "Agregados pelo user_id anonimizado.",
        "ignorados_por_motivo": "Contagens por motivo entre os registros ainda disponíveis.",
        "totais": (
            "Por métrica, atual, anterior, diferenca e variacao_percentual; base zero dá null."
        ),
        "comparacao": "Janela anterior de duração igual, contagens e latência por destino.",
        "cobertura": "Retenção configurada, primeiras observações disponíveis e limitações.",
        "achados": (
            "Regras determinísticas com código, severidade, apelido, evidência e investigação."
        ),
        "metodologia": "Definições dos denominadores, latências, estados e exclusão de testes.",
    },
    "percentis": {
        "p50": "Mediana",
        "p95": "Percentil 95",
        "p99": "Percentil 99",
        "amostras": "Quantidade de observações usadas",
        "max": "Máximo observado",
    },
    "eventos": {
        "tipo": "tentativas, revisoes ou chaves",
        "corte": "Limite superior exclusivo fixado na primeira página, em epoch ms UTC.",
        "desde": "Limite inferior inclusivo derivado do corte e de dias, em ISO UTC.",
        "gerado_em": "Instante da consulta, independente do corte fixado.",
        "proximo": "URL da próxima página com filtros e corte preservados; null encerra.",
        "itens": "Eventos por id crescente; estados e retenção podem mudar durante a leitura.",
        "id": "Identificador de paginação dentro do tipo de evento.",
        "chave": "Apelido estável da chave",
        "destino": "Apelido estável do host",
        "cliente": "Apelido do user_id; null quando ausente",
        "rev": "Número da revisão",
        "n": "Número da tentativa",
        "inicio": "Início da tentativa em epoch ms",
        "ms": "Duração da tentativa",
        "http": "Status HTTP; null sem resposta",
        "ok": "Sucesso conforme a política de entrega",
        "resultado": "Desfecho da tentativa ou revisão",
        "classe": "Categoria estável do erro; null no sucesso ou sem erro classificável",
        "teste": "Se pertence ao user_id reservado para testes",
        "tipo_revisao": "Campo tipo no item",
        "criada": "Cadastro em epoch ms",
        "terminal": "Se a chave ou revisão fecha novos estados",
        "status": "Estado atual da chave",
        "motivo_fim": "Motivo do estado final",
        "tentativas": "Número de tentativas da revisão atual",
        "revisao_criada": "Cadastro da revisão em epoch ms",
        "fim": "Conclusão em epoch ms",
        "expira": "Prazo em epoch ms",
        "politica": "Política efetiva da chave; null usa padrão atual",
        "payload_caracteres": "Tamanho do JSON em caracteres, sem seu conteúdo",
    },
    "filtros": {
        "destino": "destino- e 8 hex",
        "cliente": "cliente- e 8 hex",
        "chave": "chave- e 12 hex",
        "classe": "Somente tipo=tentativas",
    },
    "consistencia": "Corte fixa a janela temporal. Retenção, atualizações e commits concorrentes "
    "podem alterar os dados; não é um snapshot transacional entre páginas.",
}
