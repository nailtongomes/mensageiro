"""Configuração via variáveis de ambiente (prefixo ``MENSAGEIRO_``)."""

from __future__ import annotations

import ipaddress
import re
from functools import lru_cache
from pathlib import Path
from typing import Annotated, Literal

from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

DAY = 86_400


class ConfigError(ValueError):
    """Configuração que impede a partida, com o texto pronto para quem opera (sem traceback)."""


def _split_csv(value: object) -> object:
    if isinstance(value, str):
        return [item.strip() for item in value.split(",") if item.strip()]
    return value


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="MENSAGEIRO_", extra="ignore")

    # --- Banco -----------------------------------------------------------
    database_url: str = "sqlite:///./data/mensageiro.db"
    data_dir: Path = Path("./data")
    auto_migrate: bool = True
    db_pool_size: int = 10
    sqlite_busy_timeout_ms: int = 5_000
    db_connect_timeout_seconds: float = 5.0
    # Curto: com o banco travado, esperar conexão do pool não pode segurar o PUT (vai ao spool).
    db_pool_timeout_seconds: float = 1.0
    # Espera máxima de um PUT pelo banco principal antes de ir para o spool local.
    ingest_db_timeout_ms: int = 5_000
    # PostgreSQL: limite de lock e de execução das escritas do worker (reserva, resultado,
    # devolução, heartbeat). Sem ele, uma escrita presa num lock ou numa conexão morta segurava
    # o worker sem prazo. 0 desliga. Manutenção, recifragem e migrations não usam este limite.
    db_statement_timeout_seconds: float = Field(default=30.0, ge=0)
    # SQLite: FULL (padrão) faz o fsync do WAL a cada commit; o 200/201 vale mesmo com queda de
    # energia (D-01, D-03). NORMAL é mais rápido, mas os últimos commits podem sumir numa queda
    # do sistema (não do processo).
    sqlite_synchronous: Literal["FULL", "NORMAL"] = "FULL"
    # Spool local: aceita PUTs com o banco principal travado ou fora do ar.
    spool_enabled: bool = True
    spool_dir: Path | None = None  # padrão: <DATA_DIR>/spool
    spool_max_bytes: int = 1024**3
    spool_rejected_retention_seconds: int = 7 * 86_400
    spool_consolidate_interval: float = 1.0
    # Teto curto: testar se o banco voltou é barato, e o spool deve esvaziar logo depois.
    spool_max_backoff_seconds: float = 5.0
    alert_spool_age_seconds: int = 60
    # Backoff do worker quando o banco falha (reserva e gravação de resultados): 1s, 2s, 4s...
    db_retry_max_seconds: float = 30.0

    # --- Segurança -------------------------------------------------------
    default_source: str = Field(default="default", pattern=r"^[a-z][a-z0-9_-]{0,47}$")
    api_tokens: Annotated[list[str], NoDecode] = Field(default_factory=list)
    # Tokens só de leitura (painel de consulta, monitoramento, n8n): GETs e /metrics, sem ações,
    # sem exportação e sem secrets (D-28).
    api_readonly_tokens: Annotated[list[str], NoDecode] = Field(default_factory=list)
    # Tokens só de ingestão, no caminho de POST /v1/ingest/{token} (D-49): para filas legadas
    # que não mandam Authorization. Só criam e atualizam webhooks; não leem nada.
    ingest_tokens: Annotated[list[str], NoDecode] = Field(default_factory=list)
    encryption_keys: Annotated[list[str], NoDecode] = Field(default_factory=list)
    metrics_public: bool = False
    allowed_url_schemes: Annotated[list[str], NoDecode] = Field(
        default_factory=lambda: ["https", "http"]
    )
    allowed_hosts: Annotated[list[str], NoDecode] = Field(default_factory=list)
    # Recusa destinos em rede interna (D-57): IP não público, localhost, nome sem domínio. O
    # worker confere o IP resolvido na hora do envio. Desligue só se o destino for interno.
    block_private_destinations: bool = True
    # Banimento de IP por token inválido (D-51, D-58): o IP fica em observação desde a primeira
    # tentativa errada (alerta auth_failures) e só é banido ao chegar a N tentativas em
    # AUTH_BAN_WINDOW_SECONDS. O banimento vale até alguém remover (painel, API ou CLI). 0 desliga
    # o banimento automático; a observação continua.
    auth_ban_max_failures: int = Field(default=50, ge=0)
    auth_ban_window_seconds: int = Field(default=DAY, ge=1)
    # Nunca banidos (IPs ou redes CIDR). Padrão: loopback e redes privadas, para um proxy
    # interno sem cabeçalho de IP real não virar "o IP de todo mundo".
    auth_ban_allowlist: Annotated[list[str], NoDecode] = Field(
        default_factory=lambda: [
            "127.0.0.0/8",
            "::1/128",
            "10.0.0.0/8",
            "172.16.0.0/12",
            "192.168.0.0/16",
            "fc00::/7",
        ]
    )
    # Cabeçalho com o IP real do cliente, definido pelo proxy de borda (ex.: CF-Connecting-IP
    # atrás do Cloudflare Tunnel). Vazio: o IP da conexão (ou X-Forwarded-For via uvicorn).
    # Só é lido quando a conexão vem de rede privada ou loopback (o proxy, D-58): conexão direta
    # de IP público usa o IP da conexão, e o cabeçalho forjado não vale.
    client_ip_header: str | None = None
    # De quem o uvicorn aceita X-Forwarded-For (IPs ou redes CIDR; "*" = qualquer um). Padrão:
    # loopback e redes privadas, onde ficam o Caddy e o cloudflared. Antes era "*": com a porta
    # exposta, qualquer um trocava o próprio IP e anulava a D-58 (D-61).
    forwarded_allow_ips: Annotated[list[str], NoDecode] = Field(
        default_factory=lambda: [
            "127.0.0.0/8",
            "::1/128",
            "10.0.0.0/8",
            "172.16.0.0/12",
            "192.168.0.0/16",
            "fc00::/7",
        ]
    )
    # Releitura dos banimentos do banco (vale entre processos e após remover pela CLI).
    auth_ban_refresh_seconds: float = Field(default=10.0, ge=0.5)

    # --- Limites de entrada ----------------------------------------------
    max_body_bytes: int = 2 * 1024 * 1024
    max_payload_bytes: int = 1024 * 1024
    max_key_length: int = 255
    max_labels: int = 16
    # Campos protegidos do payload (D-36): no máximo N caminhos por PUT.
    max_sensitive_paths: int = 32

    # --- Política de entrega (padrões; o cliente pode sobrescrever por chave) ---
    success_status_codes: Annotated[list[int], NoDecode] = Field(
        default_factory=lambda: list(range(200, 300))  # qualquer 2xx (D-88)
    )
    retry_schedule: Annotated[list[int], NoDecode] = Field(
        default_factory=lambda: [60, 300, 1800, 7200, 21600]
    )
    retry_max_interval: int = 21_600
    retry_jitter: float = 0.2
    ttl_seconds: int = 7 * DAY
    max_attempts: int | None = None
    timeout_seconds: float = 10.0
    secret_rotation_grace_seconds: int = DAY

    # --- Limites que o cliente não pode ultrapassar -----------------------
    min_retry_interval: int = 1
    max_ttl_seconds: int = 30 * DAY
    max_timeout_seconds: float = 60.0

    # --- Worker ----------------------------------------------------------
    concurrency: int = 32
    per_host_concurrency: int = 8
    # Destino degradado (D-72): depois de N falhas seguidas do servidor (sem resposta, 5xx,
    # 429), um envio por vez, com recuo crescente entre eles; os degradados juntos usam no
    # máximo esta fração das vagas. 0 desliga.
    host_degrade_after: int = Field(default=1, ge=0)
    host_backoff_seconds: float = Field(default=5.0, gt=0)
    host_backoff_max_seconds: float = Field(default=300.0, gt=0)
    degraded_hosts_share: float = Field(default=0.25, gt=0, le=1)
    poll_interval: float = 1.0
    claim_batch: int = 32
    lease_margin_seconds: float = 30.0
    response_excerpt_bytes: int = 1024
    shutdown_grace_seconds: float = 20.0
    # Sem "/": vira "<nome>/<versão do mensageiro>". Com "/" (ex.: "Worker-Pet-N3/v1.0"), vai
    # exatamente como configurado (D-38).
    user_agent: str = "mensageiro"

    # --- API -------------------------------------------------------------
    host: str = "0.0.0.0"  # noqa: S104 - serviço roda em container
    port: int = 8080
    http_limit_concurrency: int | None = None
    # Processos da API no modo "api" (escala com núcleos; ideal com PostgreSQL).
    api_workers: int = 1
    # Threads que executam as rotas síncronas. None = 8 no SQLite, 40 no PostgreSQL.
    threadpool_size: int | None = None
    # Ingestão com commit em grupo (D-35): até N PUTs por transação, M escritores por processo.
    # Escritores: None = 1 no SQLite (um escritor de qualquer forma), 4 no PostgreSQL.
    ingest_batch_max: int = Field(default=128, ge=1, le=5_000)
    ingest_writers: int | None = Field(default=None, ge=1, le=64)
    # Itens por chamada em POST /v1/webhooks:batch (o corpo também respeita MAX_BODY_BYTES).
    max_batch_items: int = Field(default=1_000, ge=1, le=10_000)
    log_level: str = "info"
    # Endereço público do serviço (ex.: https://mensageiro.exemplo.com), usado para montar o link
    # compartilhado. Vazio: usa o endereço da requisição.
    public_url: str | None = None
    # Quem pode incorporar o painel compartilhado em iframe (CSP frame-ancestors, D-44).
    # Ex.: "https://painel.cliente.com https://*.cliente.com". "*" libera qualquer origem;
    # "'none'" proíbe iframe.
    share_frame_ancestors: str = "*"
    # Destinos de teste test:// resolvidos pelo worker sem rede (D-45).
    test_destinations: bool = True
    test_user_id: str = "teste-mensageiro"
    # Modo demonstração (``mensageiro demo``): selo DEMO no painel e em /v1/info.
    demo: bool = False
    # O user_id de teste fica fora dos alertas de expiração, taxa de falha e por cliente.
    alerts_ignore_test_user: bool = True
    # Retenção curta para o user_id de teste (entregues, expiradas e ignorados): 1 dia.
    test_retention_seconds: int = DAY
    # Canário: um test://ok a cada N segundos sob o user_id de teste (0 = desligado). Alerta se
    # não for entregue em TEST_CANARY_MAX_SECONDS.
    test_canary_interval: int = Field(default=0, ge=0)
    test_canary_max_seconds: int = Field(default=120, ge=10)
    # Painel compartilhado: a visão de cada user_id fica em cache por este tempo (segundos), e
    # cada IP pode fazer até N requisições por minuto em /share/*.
    share_view_cache_seconds: float = Field(default=300.0, ge=0)
    share_rate_limit_per_minute: int = Field(default=120, ge=0)
    # Link de análise (D-74): dados de produção anonimizados num link público que troca todo dia
    # (UTC). Desligado por padrão. Alerta quando o link do dia é aberto por mais IPs que o
    # limite; o resumo fica em cache por ANALYSIS_CACHE_SECONDS.
    analysis_link: bool = False
    analysis_link_max_ips: int = Field(default=3, ge=1)
    analysis_cache_seconds: float = Field(default=600.0, ge=0)

    # --- Versão da origem (D-46) -----------------------------------------
    # Mesma source_version com conteúdo diferente: "reject" (409, D-05) ou "replace" (vence o
    # último a chegar, auditado). O PUT pode escolher com on_version_tie.
    version_tie: Literal["reject", "replace"] = "reject"

    # --- Retenção / prune ------------------------------------------------
    maintenance_interval: float = 30.0
    prune_batch: int = 500
    # Prestação de contas: por quanto tempo o detalhe (payload, tentativas, labels, histórico)
    # fica disponível no painel e na API depois que a chave sai de pending.
    retention_delivered_seconds: int = 7 * DAY  # entregues
    retention_failed_seconds: int = 15 * DAY  # expiradas, canceladas, abortadas, exportadas
    retention_ignored_seconds: int = 15 * DAY  # pedidos ignorados (contado da última repetição)
    audit_retention_seconds: int = 90 * DAY  # ações administrativas
    attempt_retention_seconds: int = 15 * DAY
    max_attempts_kept_per_key: int = 20
    max_revisions_kept_per_key: int = 20
    dedup_window_seconds: int = 30 * DAY
    sqlite_checkpoint_interval: float = 300.0
    sqlite_incremental_vacuum_pages: int = 2_000

    # --- Backup automático (SQLite, D-54) ----------------------------------
    # Cópia online conferida a cada N segundos (0 desliga), guardando as BACKUP_KEEP mais
    # recentes em BACKUP_DIR (padrão: <DATA_DIR>/backup). Antes de aplicar uma migration num
    # banco existente, uma cópia "pre-migracao-*" (as 3 últimas ficam). PostgreSQL: pg_dump.
    backup_interval_seconds: int = Field(default=DAY, ge=0)
    backup_keep: int = Field(default=7, ge=1)
    backup_dir: Path | None = None
    backup_before_migrate: bool = True

    # --- Alertas ---------------------------------------------------------
    alert_worker_stale_seconds: int = 90
    alert_backlog_due: int = 1_000
    alert_delivery_lag_seconds: int = 300
    alert_stuck_pending_seconds: int = DAY
    alert_expiring_within_seconds: int = DAY
    alert_failure_rate: float = 0.5
    alert_failure_rate_min_attempts: int = 20
    alert_failure_window_seconds: int = 900
    alert_destination_min_attempts: int = 3
    alert_db_size_bytes: int = 5 * 1024**3
    # Espaço livre no volume de DATA_DIR (banco, spool, backups): aviso abaixo de N% livre,
    # crítico abaixo da metade disso (D-55).
    alert_disk_free_percent: float = Field(default=10.0, ge=0, le=100)
    # Avisos de configuração (alerta config_warning, D-55) que você decidiu aceitar, por código.
    config_warnings_ignore: Annotated[list[str], NoDecode] = Field(default_factory=list)
    alert_webhook_url: str | None = None
    alert_webhook_format: str = "json"  # json | text | slack
    alert_repeat_seconds: int = 6 * 3600
    # Alerta por cliente: N ou mais entregas do mesmo user_id falhando há mais de X segundos.
    alert_client_failing_min: int = Field(default=5, ge=1)
    alert_client_failing_seconds: int = Field(default=1_800, ge=60)
    # Destino pausado há mais de N segundos (D-82), para ninguém esquecer.
    alert_destination_paused_seconds: int = Field(default=86_400, ge=0)

    # --- Estabilidade da API, alertas e partida (1.3.0) ----------------------
    # Um alerta só é dado como resolvido (e notificado "resolvido") depois de N segundos sem
    # aparecer: um alerta que oscila não vira uma tempestade de "disparou/resolvido". 0 = na hora.
    alert_resolve_seconds: int = Field(default=300, ge=0)
    # Cache curto de /v1/stats/summary e /v1/alerts: cada aba do painel pede a cada 10 s, e as
    # agregações leem as tabelas. 0 desliga.
    stats_cache_seconds: float = Field(default=5.0, ge=0)
    # Na partida, espera o banco (conexão + migrations) por até N segundos, com novas tentativas,
    # antes de desistir. Com o PostgreSQL ainda subindo, o serviço não entra em reinício em laço.
    startup_db_wait_seconds: float = Field(default=120.0, ge=0)
    # Prazo para receber o corpo inteiro de uma requisição (cliente lento ou parado): 408.
    http_body_timeout_seconds: float = Field(default=30.0, gt=0)

    # --- Eficiência (1.4.0) ---------------------------------------------------
    # Quanto o uvicorn mantém aberta uma conexão parada entre requisições (keep-alive). Precisa
    # ficar ACIMA do tempo que o proxy reverso guarda conexões ociosas com o mensageiro (os
    # Caddyfiles de deploy/ usam 60 s; o padrão do Caddy é 2 min): com o padrão do uvicorn (5 s),
    # o proxy reaproveitava uma conexão que o uvicorn acabara de fechar e o PUT voltava 502.
    http_keepalive_seconds: float = Field(default=75.0, gt=0)

    # --- Reciclagem do processo e teto de memória (1.4.0, D-71) -------------------
    # API (serve/api): recicla o processo depois de N requisições + sorteio de 0 a JITTER (os
    # processos não reciclam juntos). Para de reservar, drena e sai; o supervisor sobe outro com
    # a porta aberta. 0 desliga.
    max_requests: int = Field(default=50_000, ge=0)
    max_requests_jitter: int = Field(default=10_000, ge=0)
    # Modo worker: recicla depois de N tentativas de entrega + sorteio; o Docker sobe outro. No
    # serve, o worker recicla junto com a API (vale MAX_REQUESTS). 0 desliga.
    worker_max_deliveries: int = Field(default=50_000, ge=0)
    worker_max_deliveries_jitter: int = Field(default=10_000, ge=0)
    # Teto de memória residente por processo, conferido a cada 30 s (só Linux): acima dele,
    # recicla do mesmo jeito. 0 desliga.
    max_rss_mib: int = Field(default=200, ge=0)
    # Vigia (D-86): processo vivo que fica este tempo sem dar sinal é encerrado, e outro sobe no
    # lugar. 0 desliga.
    watchdog_seconds: int = Field(default=30, ge=0)
    # gc.freeze() depois da partida: o coletor deixa de percorrer o que vive o processo inteiro.
    gc_freeze: bool = True

    @field_validator(
        "api_tokens",
        "api_readonly_tokens",
        "ingest_tokens",
        "auth_ban_allowlist",
        "forwarded_allow_ips",
        "encryption_keys",
        "allowed_url_schemes",
        "allowed_hosts",
        "retry_schedule",
        "config_warnings_ignore",
        mode="before",
    )
    @classmethod
    def _csv(cls, value: object) -> object:
        return _split_csv(value)

    @field_validator("success_status_codes", mode="before")
    @classmethod
    def _codes(cls, value: object) -> object:
        """Códigos separados por vírgula; ``2xx`` vale por 200 a 299."""
        items = _split_csv(value)
        if not isinstance(items, list):
            return items
        codes: list[object] = []
        for item in items:
            family = re.fullmatch(r"([1-5])xx", str(item).lower())
            start = int(family[1]) * 100 if family else 0
            codes.extend(range(start, start + 100) if family else [item])
        return codes

    @field_validator("database_url")
    @classmethod
    def _database_url(cls, value: str) -> str:
        value = value.strip()
        if value.startswith("postgres://"):  # apelido comum; o SQLAlchemy só conhece o nome todo
            value = "postgresql://" + value.removeprefix("postgres://")
        # A URL não aparece na mensagem: pode ter a senha.
        if not re.match(r"(sqlite|postgresql)(\+\w+)?://", value):
            raise ValueError(
                "use sqlite:////caminho/mensageiro.db ou postgresql://usuario:senha@host/banco"
            )
        return value

    @field_validator("sqlite_synchronous", mode="before")
    @classmethod
    def _synchronous(cls, value: object) -> object:
        return value.strip().upper() if isinstance(value, str) else value

    @field_validator("alert_webhook_format")
    @classmethod
    def _fmt(cls, value: str) -> str:
        if value not in {"json", "text", "slack"}:
            raise ValueError("alert_webhook_format deve ser json, text ou slack")
        return value

    @field_validator("share_frame_ancestors")
    @classmethod
    def _ancestors(cls, value: str) -> str:
        # Vai direto para o cabeçalho CSP: nada que feche a diretiva ou quebre a linha.
        value = " ".join(value.split())
        if not value or any(c in value for c in ';,"\\') or not value.isprintable():
            raise ValueError("share_frame_ancestors: origens separadas por espaço, sem ';' nem ','")
        return value

    @field_validator("public_url")
    @classmethod
    def _public_url(cls, value: str | None) -> str | None:
        if not value:
            return None
        if not value.startswith(("https://", "http://")):
            raise ValueError("public_url deve começar com https:// ou http://")
        return value.rstrip("/")

    @model_validator(mode="after")
    def _check(self) -> Settings:
        if not self.retry_schedule:
            raise ValueError("retry_schedule não pode ser vazio")
        if not self.success_status_codes:
            raise ValueError("success_status_codes não pode ser vazio")
        if set(self.api_tokens) & set(self.api_readonly_tokens):
            raise ValueError("um token não pode estar em api_tokens e api_readonly_tokens")
        if set(self.ingest_tokens) & (set(self.api_tokens) | set(self.api_readonly_tokens)):
            raise ValueError("um token de ingestão não pode ser também token da API")
        if any(len(t) < 16 for t in self.ingest_tokens):
            raise ValueError("ingest_tokens: use tokens com 16 caracteres ou mais (gen-token)")
        for name in ("auth_ban_allowlist", "forwarded_allow_ips"):
            for net in getattr(self, name):
                if name == "forwarded_allow_ips" and net == "*":
                    continue
                try:
                    ipaddress.ip_network(net, strict=False)
                except ValueError as exc:
                    raise ValueError(f"{name}: rede inválida {net!r}") from exc
        # Comparados em minúsculas com a URL: "HTTPS" ou "API.Cliente.com" recusavam todo PUT.
        self.allowed_url_schemes = [v.lower() for v in self.allowed_url_schemes]
        self.allowed_hosts = [v.lower() for v in self.allowed_hosts]
        if 0 < self.max_rss_mib < 64:
            raise ValueError("max_rss_mib: 0 (desligado) ou 64 ou mais")
        longest = max(self.retention_delivered_seconds, self.retention_failed_seconds)
        if self.dedup_window_seconds < longest:
            raise ValueError(
                "dedup_window_seconds deve ser maior ou igual às retenções de entregues e falhas"
            )
        return self

    @property
    def is_sqlite(self) -> bool:
        return self.database_url.startswith("sqlite")

    @property
    def threadpool_threads(self) -> int:
        """Threads das rotas síncronas da API: THREADPOOL_SIZE ou 8 (SQLite) / 40 (PostgreSQL)."""
        return self.threadpool_size or (8 if self.is_sqlite else 40)

    @property
    def ingest_writer_threads(self) -> int:
        """Escritores da ingestão (D-35): INGEST_WRITERS ou 1 (SQLite) / 4 (PostgreSQL)."""
        return self.ingest_writers or (1 if self.is_sqlite else 4)

    @property
    def db_pool_max_connections(self) -> int:
        """Conexões que um processo pode precisar ao mesmo tempo: rotas síncronas, escritores
        da ingestão, worker, consolidador do spool, releitura dos banimentos e folga.

        O pool (``DB_POOL_SIZE`` fixas + excedentes) cobre esse total. Antes eram 10 + 10 com
        40 threads: com o banco saudável, a 21ª requisição simultânea esperava conexão por
        ``DB_POOL_TIMEOUT_SECONDS`` e o PUT ia para o spool como se o banco tivesse caído.
        """
        worker_threads = 6  # executor próprio do worker (worker.WORKER_DB_THREADS)
        background = 2  # consolidador do spool e releitura dos banimentos
        margin = 4  # manutenção com o lock de líder, alertas, chamadas aninhadas
        needed = self.threadpool_threads + self.ingest_writer_threads + worker_threads
        return max(2 * self.db_pool_size, needed + background + margin)

    @property
    def backup_path(self) -> Path:
        return self.backup_dir or self.data_dir / "backup"


@lru_cache
def get_settings() -> Settings:
    return Settings()
