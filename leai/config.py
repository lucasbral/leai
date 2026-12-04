from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator

DEFAULT_OBJECT_TYPES = [
    "tables",
    "views",
    "mviews",
    "procedures",
    "functions",
    "packages",
    "types",
    "triggers",
    "sequences",
    "indexes",
    "synonyms",
]


class GatewayEndpointsConfig(BaseModel):
    model_config = ConfigDict(extra="ignore")
    sync_path: str = "/infer/completions"
    async_submit_path: str = "/infer/async/generate"
    async_progress_path: str = "/infer/progress/{request_id}"
    async_results_path: str = "/infer/results/{request_id}"
    async_cancel_path: str = "/infer/cancel/{request_id}"
    extract_sync_path: str = "/extraction/sync"
    extract_async_path: str = "/extraction/async"
    extract_progress_path: str = "/extraction/progress/{request_id}"
    extract_results_path: str = "/extraction/results/{request_id}"
    extract_cancel_path: str = "/extraction/cancel/{request_id}"
    rag_index_path: str = "/rag/indexar"
    rag_list_path: str = "/rag/documentos"
    rag_search_path: str = "/rag/buscar"
    rag_delete_path: str = "/rag/documentos/{request_id}"


class AIProviderConfig(BaseModel):
    model_config = ConfigDict(extra="ignore")
    protocol: str | None = None
    api_key: str | None = None
    base_url: str | None = None
    model: str | None = None
    temperature: float | None = None
    timeout: float | None = None
    num_ctx: int | None = None
    max_tokens: int | None = None
    top_p: float | None = None
    keep_alive: str | None = None
    options: dict[str, Any] = Field(default_factory=dict)
    endpoints: GatewayEndpointsConfig | None = None
    execution_mode: str = "auto"
    sync_char_limit: int = 8000
    sync_timeout: float = 45.0
    poll_interval: float = 2.5
    max_poll_time: float = 900.0
    max_retries: int = 5
    tool_calling: str = "json_schema"
    ssl_verify: bool = True
    ca_bundle: str | None = None
    traceparent: bool = True
    headers: dict[str, str] = Field(default_factory=dict)


class AIConfig(BaseModel):
    model_config = ConfigDict(extra="ignore")
    default_provider: str = "openai"
    temperature: float = 0.2
    timeout: float = 300.0
    num_ctx: int | None = None
    max_tokens: int | None = None
    top_p: float | None = None
    keep_alive: str | None = None
    max_history_turns: int = 15
    max_agent_iterations: int = 10
    max_subagent_iterations: int = 5
    providers: dict[str, AIProviderConfig] = Field(default_factory=dict)


class GitConfig(BaseModel):
    model_config = ConfigDict(extra="ignore")
    enabled: bool = True
    auto_pull_on_start: bool = False
    remote: str = "origin"
    branch: str = "main"
    tracked_paths: list[str] = Field(default_factory=lambda: ["annotations", "docs", "raw", "leai.yml"])


class SeaweedFSConfig(BaseModel):
    model_config = ConfigDict(extra="ignore")
    enabled: bool = False
    endpoint_url: str = ""
    bucket: str = "leai"
    access_key: str | None = None
    secret_key: str | None = None
    region_name: str = "us-east-1"
    raw_prefix: str = "raw"
    annotations_prefix: str = "annotations"
    auto_create_bucket: bool = True
    no_cache: bool = False
    incremental: bool = True


class StorageConfig(BaseModel):
    model_config = ConfigDict(extra="ignore")
    seaweedfs: SeaweedFSConfig = Field(default_factory=SeaweedFSConfig)


class WikiJsConfig(BaseModel):
    model_config = ConfigDict(extra="ignore")
    enabled: bool = False
    url: str = ""
    token: str = ""
    locale: str = "en"
    ssl_verify: bool = True


DEFAULT_RAG_OBJECT_TYPES = [
    "tables",
    "views",
    "mviews",
    "procedures",
    "functions",
    "packages",
    "triggers",
]


class RagConfig(BaseModel):
    model_config = ConfigDict(extra="ignore")
    enabled: bool = False
    provider: str = "gateway"
    manifest_path: Path = Field(default=Path("./.leai/rag_manifest.json"))
    workers: int = 2
    delay: float = 0.0
    sync_on_update: bool = False
    object_types: list[str] = Field(default_factory=lambda: list(DEFAULT_RAG_OBJECT_TYPES))
    include_annotations: bool = True
    split_packages: bool = True
    package_split_threshold: int = 8000

    @field_validator("object_types", mode="before")
    @classmethod
    def _validate_rag_object_types(cls, v: Any) -> list[str]:
        if v is None:
            return list(DEFAULT_RAG_OBJECT_TYPES)
        if isinstance(v, str):
            return [v.lower()]
        return [str(item).lower() for item in v]


class LeaiConfig(BaseModel):
    model_config = ConfigDict(extra="ignore")

    dsn: str = ""
    schemas: list[str] = Field(default_factory=list)
    rawPath: Path = Field(default=Path("./raw"))
    annotationsPath: Path = Field(default=Path("./annotations"))
    docPath: Path = Field(default=Path("./docs"))
    include: list[str] = Field(default_factory=list)
    exclude: list[str] = Field(default_factory=list)
    object_types: list[str] = Field(default_factory=lambda: list(DEFAULT_OBJECT_TYPES))
    docs: dict[str, dict[str, str]] = Field(default_factory=dict)
    ai: AIConfig = Field(default_factory=AIConfig)
    git: GitConfig = Field(default_factory=GitConfig)
    storage: StorageConfig = Field(default_factory=StorageConfig)
    wiki: WikiJsConfig = Field(default_factory=WikiJsConfig)
    rag: RagConfig = Field(default_factory=RagConfig)
    update_check: bool = True
    language: str = Field(default="en-US", description="Interface language: 'en-US' or 'pt-BR'")
    updates_log_path: Path = Field(default=Path("./logs/updates"))
    generate_update_log: bool = Field(default=True)

    @field_validator("include", "exclude", mode="before")
    @classmethod
    def _validate_filters(cls, v: Any) -> list[str]:
        if v is None:
            return []
        if isinstance(v, str):
            return [v]
        return list(v)

    @field_validator("object_types", mode="before")
    @classmethod
    def _validate_object_types(cls, v: Any) -> list[str]:
        if v is None:
            return list(DEFAULT_OBJECT_TYPES)
        if isinstance(v, str):
            return [v]
        return list(v)

    @property
    def schema_name(self) -> str:
        return self.schemas[0] if self.schemas else ""

    @property
    def is_all_schemas(self) -> bool:
        return any(s.upper() == "ALL" for s in self.schemas)


class ConfigError(ValueError):
    pass


def expand_env_vars(text: str) -> str:
    """Expands environment variables with support for ${VAR:-default} and standard $VAR / ${VAR}."""

    def _replace_default(match: re.Match) -> str:
        var_name = match.group(1)
        default_val = match.group(2) if match.group(2) is not None else ""
        return os.environ.get(var_name, default_val)

    pattern = re.compile(r"\$\{([A-Za-z0-9_]+):-([^}]*)\}")
    text = pattern.sub(_replace_default, text)
    return os.path.expandvars(text)


def resolve_config_path(config_path: Path | str = Path("leai.yml")) -> Path:
    """Resolves configuration file path with fallback to user home directories (~/leai/leai.yml, ~/.leai/leai.yml)."""
    path = Path(config_path).expanduser()
    if path.exists():
        return path.resolve()

    # If the user explicitly passed a non-default path (e.g. custom filename or directory), do not fallback
    is_default_target = path.name == "leai.yml" and len(path.parts) == 1

    if not is_default_target:
        raise ConfigError(f"Config file not found: {config_path}")

    # Search in user directories
    home = Path.home()
    candidates = [
        home / "leai" / "leai.yml",
        home / ".leai" / "leai.yml",
    ]

    for cand in candidates:
        if cand.exists():
            from rich.console import Console

            Console(stderr=True).print(f"[dim]ℹ Usando configuração do usuário: {cand.resolve()}[/dim]")
            return cand.resolve()

    raise ConfigError(
        f"Config file not found: {config_path}. "
        f"Searched in current directory ({Path.cwd()}) and user home (~/leai/leai.yml, ~/.leai/leai.yml). "
        f"Run 'leai init' to create one."
    )


def load_config(config_path: Path | str = Path("leai.yml")) -> LeaiConfig:
    resolved_path = resolve_config_path(config_path)

    raw_text = resolved_path.read_text(encoding="utf-8")
    expanded_text = expand_env_vars(raw_text)
    raw = yaml.safe_load(expanded_text)
    if not isinstance(raw, dict):
        raise ConfigError("Invalid config format: expected a YAML mapping")

    if os.environ.get("LEAI_DSN"):
        raw["dsn"] = os.environ["LEAI_DSN"]

    if os.environ.get("LEAI_AI_TIMEOUT"):
        try:
            if "ai" not in raw or not isinstance(raw["ai"], dict):
                raw["ai"] = {}
            raw["ai"]["timeout"] = float(os.environ["LEAI_AI_TIMEOUT"])
        except ValueError:
            pass

    raw_schemas = raw.get("schemas") or raw.get("schema")
    if not raw_schemas:
        raise ConfigError("Must define 'schema' or 'schemas' in leai.yml")

    parsed_schemas: list[str] = []

    if isinstance(raw_schemas, str):
        parsed_schemas = [raw_schemas.strip().upper()]
    elif isinstance(raw_schemas, list):
        for s in raw_schemas:
            parsed_schemas.append(str(s).strip().upper())

    raw["schemas"] = parsed_schemas

    # Environment variables overrides for SeaweedFS
    storage_dict = raw.setdefault("storage", {})
    if isinstance(storage_dict, dict):
        sw_dict = storage_dict.setdefault("seaweedfs", {})
        if isinstance(sw_dict, dict):
            if os.environ.get("LEAI_SEAWEED_ENABLED"):
                sw_dict["enabled"] = os.environ["LEAI_SEAWEED_ENABLED"].strip().lower() in ("true", "1", "yes")
            if os.environ.get("LEAI_SEAWEED_ENDPOINT"):
                sw_dict["endpoint_url"] = os.environ["LEAI_SEAWEED_ENDPOINT"]
            if os.environ.get("LEAI_SEAWEED_BUCKET"):
                sw_dict["bucket"] = os.environ["LEAI_SEAWEED_BUCKET"]
            if os.environ.get("LEAI_SEAWEED_ACCESS_KEY"):
                sw_dict["access_key"] = os.environ["LEAI_SEAWEED_ACCESS_KEY"]
            if os.environ.get("LEAI_SEAWEED_SECRET_KEY"):
                sw_dict["secret_key"] = os.environ["LEAI_SEAWEED_SECRET_KEY"]
            if os.environ.get("LEAI_SEAWEED_NO_CACHE"):
                sw_dict["no_cache"] = os.environ["LEAI_SEAWEED_NO_CACHE"].strip().lower() in ("true", "1", "yes")
            if os.environ.get("LEAI_SEAWEED_INCREMENTAL"):
                sw_dict["incremental"] = os.environ["LEAI_SEAWEED_INCREMENTAL"].strip().lower() in ("true", "1", "yes")

    # Environment variables overrides for Wiki
    wiki_dict = raw.setdefault("wiki", {})
    if isinstance(wiki_dict, dict):
        if os.environ.get("LEAI_WIKI_ENABLED"):
            wiki_dict["enabled"] = os.environ["LEAI_WIKI_ENABLED"].strip().lower() in ("true", "1", "yes")
        if os.environ.get("LEAI_WIKI_URL"):
            wiki_dict["url"] = os.environ["LEAI_WIKI_URL"]
        if os.environ.get("LEAI_WIKI_TOKEN"):
            wiki_dict["token"] = os.environ["LEAI_WIKI_TOKEN"]
        elif os.environ.get("WIKI_TOKEN") and not wiki_dict.get("token"):
            wiki_dict["token"] = os.environ["WIKI_TOKEN"]
        if os.environ.get("LEAI_WIKI_LOCALE"):
            wiki_dict["locale"] = os.environ["LEAI_WIKI_LOCALE"]
        if os.environ.get("LEAI_WIKI_SSL_VERIFY"):
            wiki_dict["ssl_verify"] = os.environ["LEAI_WIKI_SSL_VERIFY"].strip().lower() in ("true", "1", "yes")

    if os.environ.get("LEAI_NO_UPDATE_CHECK"):
        raw["update_check"] = os.environ["LEAI_NO_UPDATE_CHECK"].strip().lower() not in ("true", "1", "yes")

    try:
        config = LeaiConfig.model_validate(raw)
    except Exception as exc:  # pydantic provides detailed message
        raise ConfigError(f"Invalid config file: {exc}") from exc

    config.rawPath = (resolved_path.parent / config.rawPath).resolve()
    config.docPath = (resolved_path.parent / config.docPath).resolve()
    config.annotationsPath = (resolved_path.parent / config.annotationsPath).resolve()
    if not config.updates_log_path.is_absolute():
        config.updates_log_path = (resolved_path.parent / config.updates_log_path).resolve()
    if not config.rag.manifest_path.is_absolute():
        config.rag.manifest_path = (resolved_path.parent / config.rag.manifest_path).resolve()
    config.include = [item.upper() for item in config.include]
    config.exclude = [item.upper() for item in config.exclude]
    config.object_types = [item.lower() for item in config.object_types]
    return config
