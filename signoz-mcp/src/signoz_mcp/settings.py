from __future__ import annotations

from functools import lru_cache

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    api_key: str = Field(default="", validation_alias="SIGNOZ_MCP_API_KEY")
    host: str = Field(default="127.0.0.1", validation_alias="SIGNOZ_MCP_HOST")
    port: int = Field(default=8098, validation_alias="SIGNOZ_MCP_PORT")
    timeout_seconds: float = Field(default=90.0, validation_alias="SIGNOZ_MCP_TIMEOUT_SECONDS")
    # Longest wait for a free pooled connection; exhaustion fails as SZ_POOL_TIMEOUT.
    pool_timeout_seconds: float = Field(
        default=5.0, validation_alias="SIGNOZ_MCP_POOL_TIMEOUT_SECONDS", gt=0,
    )
    # Consecutive pool/request timeouts after which the shared HTTP client is rebuilt.
    client_reset_after_failures: int = Field(
        default=3, validation_alias="SIGNOZ_MCP_CLIENT_RESET_AFTER_FAILURES", ge=1,
    )
    # Callers waiting for a free execution slot; 0 rejects as soon as all slots are busy.
    queue_limit: int = Field(default=32, validation_alias="SIGNOZ_MCP_QUEUE_LIMIT", ge=0)
    max_concurrent_runs: int = Field(default=8, validation_alias="SIGNOZ_MCP_MAX_CONCURRENT_RUNS")
    # Total budget for a plain JSON caller; kept below the 60s proxy read timeout.
    plain_total_timeout_seconds: float = Field(
        default=50.0, validation_alias="SIGNOZ_MCP_PLAIN_TOTAL_TIMEOUT_SECONDS", gt=0,
    )
    # Keep-alive interval for event-stream callers on long calls.
    heartbeat_seconds: float = Field(
        default=15.0, validation_alias="SIGNOZ_MCP_HEARTBEAT_SECONDS", gt=0,
    )
    # Background SELECT 1 probe: regular interval, interval after a failure, and per-probe timeout.
    probe_interval_seconds: float = Field(
        default=30.0, validation_alias="SIGNOZ_MCP_PROBE_INTERVAL_SECONDS", gt=0,
    )
    probe_retry_seconds: float = Field(
        default=5.0, validation_alias="SIGNOZ_MCP_PROBE_RETRY_SECONDS", gt=0,
    )
    probe_timeout_seconds: float = Field(
        default=5.0, validation_alias="SIGNOZ_MCP_PROBE_TIMEOUT_SECONDS", gt=0,
    )
    # Consecutive upstream failures that open the circuit; 0 never opens it.
    breaker_failures: int = Field(default=3, validation_alias="SIGNOZ_MCP_BREAKER_FAILURES", ge=0)
    # Ask ClickHouse to enforce the query time limit server-side as well.
    server_side_limit: bool = Field(default=False, validation_alias="SIGNOZ_MCP_SERVER_SIDE_LIMIT")
    cache_ttl_seconds: float = Field(default=300.0, validation_alias="SIGNOZ_MCP_CACHE_TTL_SECONDS")
    cache_max_entries: int = Field(default=128, validation_alias="SIGNOZ_MCP_CACHE_MAX_ENTRIES")
    cache_max_entry_bytes: int = Field(
        default=512 * 1024, validation_alias="SIGNOZ_MCP_CACHE_MAX_ENTRY_BYTES", ge=0,
    )
    cache_max_total_bytes: int = Field(
        default=16 * 1024 * 1024, validation_alias="SIGNOZ_MCP_CACHE_MAX_TOTAL_BYTES", ge=0,
    )
    history_cache_ttl_seconds: float = Field(
        default=120.0, validation_alias="SIGNOZ_MCP_HISTORY_CACHE_TTL_SECONDS",
    )
    cacheable_commands: str = Field(
        default="services,schema",
        validation_alias="SIGNOZ_MCP_CACHEABLE_COMMANDS",
    )
    singleflight_enabled: bool = Field(
        default=True,
        validation_alias="SIGNOZ_MCP_SINGLEFLIGHT_ENABLED",
    )
    # Absolute windows (start/end) and long relative windows are capped here.
    max_window_days: float = Field(default=31.0, validation_alias="SIGNOZ_MCP_MAX_WINDOW_DAYS")
    # Count/aggregate structured tools split windows longer than the threshold
    # into chunk_hours sub-windows and merge the results.
    chunk_threshold_hours: float = Field(
        default=48.0,
        validation_alias="SIGNOZ_MCP_CHUNK_THRESHOLD_HOURS",
    )
    chunk_hours: float = Field(default=24.0, validation_alias="SIGNOZ_MCP_CHUNK_HOURS")
    chunk_concurrency: int = Field(default=4, validation_alias="SIGNOZ_MCP_CHUNK_CONCURRENCY")
    chunk_row_limit: int = Field(default=10000, validation_alias="SIGNOZ_MCP_CHUNK_ROW_LIMIT")
    # Total budget for event-stream callers; plain JSON callers use plain_total_timeout_seconds.
    total_timeout_seconds: float = Field(
        default=180.0,
        validation_alias="SIGNOZ_MCP_TOTAL_TIMEOUT_SECONDS",
    )
    # Adds ts_bucket_start predicates (SigNoz logs v2 / traces v3 primary key)
    # so ClickHouse can skip granules outside the window.
    ts_bucket_pruning: bool = Field(default=True, validation_alias="SIGNOZ_MCP_TS_BUCKET_PRUNING")
    log_compact_denylist: str = Field(
        default=(
            "host.ip,host.mac,host.id,host.arch,host.image.id,os.type,os.description,os.version,"
            "process.pid,process.parent_pid,process.owner,process.executable.name,"
            "process.executable.path,process.command,process.command_line,process.command_args,"
            "process.runtime.name,process.runtime.version,process.runtime.description,"
            "telemetry.sdk.name,telemetry.sdk.language,telemetry.sdk.version,telemetry.auto.version,"
            "k8s.pod.uid,k8s.node.uid,k8s.replicaset.uid,k8s.deployment.uid,container.id,"
            "log.file.path,log.iostream,logtag"
        ),
        validation_alias="SIGNOZ_MCP_LOG_COMPACT_DENYLIST",
    )
    log_max_field_chars: int = Field(default=4000, validation_alias="SIGNOZ_MCP_LOG_MAX_FIELD_CHARS")
    log_max_response_chars: int = Field(
        default=50_000, validation_alias="SIGNOZ_MCP_LOG_MAX_RESPONSE_CHARS", ge=1024,
    )
    signoz_url: str = Field(default="", validation_alias="SIGNOZ_URL")
    signoz_api_key: str = Field(default="", validation_alias="SIGNOZ_API_KEY")

    @property
    def cacheable_command_set(self) -> set[str]:
        return {
            command.strip()
            for command in self.cacheable_commands.split(",")
            if command.strip()
        }

    @property
    def log_compact_denyset(self) -> frozenset[str]:
        return frozenset(
            key.strip() for key in self.log_compact_denylist.split(",") if key.strip()
        )

    @property
    def max_window_hours(self) -> float:
        return max(1.0, float(self.max_window_days) * 24.0)


@lru_cache
def get_settings() -> Settings:
    return Settings()
