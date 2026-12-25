from __future__ import annotations

import math
import os
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv

from pauk.person_resolution_defaults import MERGE_FROM, SEPARATE_BELOW

ROOT_DIR = Path(__file__).resolve().parent.parent
load_dotenv(ROOT_DIR / ".env")

OPENALEX_RPS = 30
OPENALEX_PUBLIC_RPS = 10
ORCID_RPS = 12
CROSSREF_RPS = 10
CROSSREF_CONCURRENCY = 3
CROSSREF_PUBLIC_RPS = 5
CROSSREF_PUBLIC_CONCURRENCY = 1
PDF_CONCURRENCY = 8
PDF_HOST_CONCURRENCY = 2
PDF_CONNECT_TIMEOUT = 5.0
PDF_READ_TIMEOUT = 15.0
PDF_DOWNLOAD_DEADLINE = 120.0
PDF_RETRIES = 2
PDF_MAX_RETRY_WAIT = 120.0
PDF_HOST_RPS = {
    "etl.fa.ru": 1.0,
    "nanojournal.ifmo.ru": 1.0,
    "newtechology.mkgtu.ru": 1.0,
    "ntv.elpub.ru": 1.0,
    "vestnik.dgtu.ru": 1.0,
    "www.fsjour.com": 1.0,
    "www.pharmjournal.ru": 1.0,
    "www.vestnik-vsuet.ru": 1.0,
}
PERSONS_CONCURRENCY = 8
LINK_RELEVANCE_CONCURRENCY = 8
PERSON_RESOLUTION_MAX_PAIRS = 20_000
SEMANTIC_SCHOLAR_RPS = 1
ARXIV_RPS = 1 / 15

def _path_setting(name: str, default: Path) -> Path:
    configured = os.getenv(name)
    if not configured:
        return default
    path = Path(configured)
    return path if path.is_absolute() else ROOT_DIR / path

@dataclass(frozen=True)
class Settings:
    data_dir: Path = Path(os.getenv("PAUK_DATA_DIR") or ROOT_DIR / "data")
    openalex_api_key: str = os.getenv("OPENALEX_API_KEY", "")
    openalex_rps: float = float(os.getenv("PAUK_OPENALEX_RPS") or OPENALEX_RPS)
    orcid_rps: float = float(os.getenv("PAUK_ORCID_RPS") or ORCID_RPS)
    orcid_client_id: str = os.getenv("ORCID_CLIENT_ID", "")
    orcid_client_secret: str = field(default=os.getenv("ORCID_CLIENT_SECRET", ""), repr=False)
    persons_concurrency: int = int(os.getenv("PAUK_PERSONS_CONCURRENCY") or PERSONS_CONCURRENCY)
    crossref_rps: float = float(os.getenv("PAUK_CROSSREF_RPS") or CROSSREF_RPS)
    crossref_concurrency: int = int(os.getenv("PAUK_CROSSREF_CONCURRENCY") or CROSSREF_CONCURRENCY)
    crossref_mailto: str = os.getenv("CROSSREF_MAILTO", "")
    semantic_scholar_api_key: str = os.getenv("SEMANTIC_SCHOLAR_API_KEY", "")
    semantic_scholar_rps: float = float(os.getenv("PAUK_SEMANTIC_SCHOLAR_RPS") or SEMANTIC_SCHOLAR_RPS)
    github_token: str = os.getenv("GITHUB_TOKEN", "")
    openrouter_api_key: str = field(default=os.getenv("OPENROUTER_API_KEY", ""), repr=False)
    cloudru_api_key: str = field(default=os.getenv("CLOUDRU_API_KEY", ""), repr=False)
    cloudru_base_url: str = os.getenv("PAUK_CLOUDRU_BASE_URL") or "https://foundation-models.api.cloud.ru/v1"
    cloudru_model: str = os.getenv("PAUK_CLOUDRU_MODEL") or "GigaChat/GigaChat-4-708B-A41"
    cloudru_person_resolution_max_tokens: int = int(
        os.getenv("PAUK_CLOUDRU_PERSON_RESOLUTION_MAX_TOKENS") or "8192"
    )
    llm_model: str = os.getenv("PAUK_LLM_MODEL") or "qwen/qwen-2.5-72b-instruct"
    person_resolution_model: str = (
        os.getenv("PAUK_PERSON_RESOLUTION_MODEL") or "qwen/qwen3-next-80b-a3b-instruct"
    )
    reports_model: str = os.getenv("PAUK_REPORTS_MODEL") or "anthropic/claude-haiku-5.5"
    claude_cli_model: str = os.getenv("PAUK_CLAUDE_CLI_MODEL") or "claude-haiku-5-5"
    codex_cli_model: str = os.getenv("PAUK_CODEX_CLI_MODEL", "")
    llm_provider: str = os.getenv("PAUK_LLM_PROVIDER") or "cloudru"
    link_relevance_concurrency: int = int(os.getenv("PAUK_LINK_RELEVANCE_CONCURRENCY") or LINK_RELEVANCE_CONCURRENCY)
    link_relevance_provider: str = os.getenv("PAUK_LINK_RELEVANCE_PROVIDER", "")
    author_names_provider: str = os.getenv("PAUK_AUTHOR_NAMES_PROVIDER", "")
    versions_provider: str = os.getenv("PAUK_VERSIONS_PROVIDER", "")
    reports_provider: str = os.getenv("PAUK_REPORTS_PROVIDER", "")
    person_resolution_provider: str = os.getenv("PAUK_PERSON_RESOLUTION_PROVIDER", "")
    person_resolution_enabled: bool = os.getenv(
        "PAUK_PERSON_RESOLUTION_ENABLED", "true"
    ).lower() in ("1", "true", "yes")
    person_resolution_logreg_model_path: Path = _path_setting(
        "PAUK_PERSON_RESOLUTION_LOGREG_MODEL_PATH",
        ROOT_DIR / "pauk" / "graph" / "artifacts" / "person_resolution_logreg.pkl",
    )
    person_resolution_concurrency: int = int(
        os.getenv("PAUK_PERSON_RESOLUTION_CONCURRENCY", "8")
    )
    person_resolution_batch_size: int = int(os.getenv("PAUK_PERSON_RESOLUTION_BATCH_SIZE", "1"))
    person_resolution_max_pairs: int = int(os.getenv("PAUK_PERSON_RESOLUTION_MAX_PAIRS") or PERSON_RESOLUTION_MAX_PAIRS)
    author_names_concurrency: int = int(os.getenv("PAUK_AUTHOR_NAMES_CONCURRENCY", "8"))
    person_resolution_separate_below: float = float(
        os.getenv("PAUK_PERSON_RESOLUTION_SEPARATE_BELOW", str(SEPARATE_BELOW))
    )
    person_resolution_merge_from: float = float(
        os.getenv("PAUK_PERSON_RESOLUTION_MERGE_FROM", str(MERGE_FROM))
    )
    openrouter_proxy_url: str = os.getenv("OPENROUTER_PROXY_URL", "")
    mcp_token: str = os.getenv("PAUK_MCP_TOKEN", "")
    mcp_neo4j_uri: str = os.getenv("PAUK_MCP_NEO4J_URI", "")
    mcp_neo4j_user: str = os.getenv("PAUK_MCP_NEO4J_USER", "")
    mcp_neo4j_password: str = os.getenv("PAUK_MCP_NEO4J_PASSWORD", "")
    mcp_neo4j_database: str = os.getenv("PAUK_MCP_NEO4J_DATABASE", "")
    mcp_dataset_policy: str = os.getenv("PAUK_MCP_DATASET_POLICY", "")
    mcp_port: int = int(os.getenv("PAUK_MCP_PORT", "8091"))
    mcp_submissions_enabled: bool = os.getenv("PAUK_MCP_SUBMISSIONS_ENABLED", "").lower() in ("1", "true", "yes")
    mcp_mongo_uri: str = os.getenv("PAUK_MCP_MONGO_URI", "")
    mcp_mongo_db: str = os.getenv("PAUK_MCP_MONGO_DB", "")
    neo4j_uri: str = os.getenv("NEO4J_URI", "bolt://localhost:7687")
    neo4j_user: str = os.getenv("NEO4J_USER", "neo4j")
    neo4j_password: str = os.getenv("NEO4J_PASSWORD", "")
    rag_embedding_model: str = os.getenv("PAUK_RAG_EMBEDDING_MODEL", "Qwen/Qwen3-Embedding-0.6B")
    search_embedding_model: str = os.getenv("PAUK_SEARCH_EMBEDDING_MODEL", "BAAI/bge-m3")
    mongo_uri: str = os.getenv("MONGO_URI", "mongodb://localhost:27017")
    mongo_db: str = os.getenv("MONGO_DB", "pauk")
    request_timeout: int = int(os.getenv("PAUK_REQUEST_TIMEOUT", "30"))
    # The admin panel's session cookie. Off by default so the panel works
    # over plain HTTP inside the VPN; turn it on wherever it is served
    # over TLS, and the browser stops sending the cookie unencrypted.
    admin_secure_cookie: bool = os.getenv("PAUK_ADMIN_SECURE_COOKIE", "").lower() in ("1", "true", "yes")
    pdf_crawler_url: str = os.getenv("PAUK_PDF_CRAWLER_URL", "")
    code_links_concurrency: int = int(os.getenv("PAUK_CODE_LINKS_CONCURRENCY") or PDF_CONCURRENCY)
    pdf_host_concurrency: int = int(os.getenv("PAUK_PDF_HOST_CONCURRENCY") or PDF_HOST_CONCURRENCY)
    pdf_connect_timeout: float = float(os.getenv("PAUK_PDF_CONNECT_TIMEOUT") or PDF_CONNECT_TIMEOUT)
    pdf_read_timeout: float = float(os.getenv("PAUK_PDF_READ_TIMEOUT") or PDF_READ_TIMEOUT)
    pdf_download_deadline: float = float(os.getenv("PAUK_PDF_DOWNLOAD_DEADLINE") or PDF_DOWNLOAD_DEADLINE)
    pdf_retries: int = int(os.getenv("PAUK_PDF_RETRIES") or PDF_RETRIES)
    pdf_max_retry_wait: float = float(os.getenv("PAUK_PDF_MAX_RETRY_WAIT") or PDF_MAX_RETRY_WAIT)
    # Official ITMO staff records (personal data, never committed).
    # None means <static_dir>/russian_names.csv.
    russian_names_file: str | None = os.getenv("PAUK_RUSSIAN_NAMES_FILE") or None

    def __post_init__(self) -> None:
        for name in ("code_links_concurrency", "pdf_host_concurrency", "pdf_retries"):
            value = getattr(self, name)
            minimum = 0 if name == "pdf_retries" else 1
            if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
                raise ValueError(f"{name} must be an integer >= {minimum}")
        for name in ("pdf_connect_timeout", "pdf_read_timeout", "pdf_download_deadline", "pdf_max_retry_wait"):
            value = getattr(self, name)
            if isinstance(value, bool) or not math.isfinite(value) or value < 0 or (name != "pdf_max_retry_wait" and value == 0):
                raise ValueError(f"invalid {name}")
        for name in ("persons_concurrency", "link_relevance_concurrency", "person_resolution_max_pairs"):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, int) or value < 1:
                raise ValueError(f"{name} must be a positive integer")

    def provider_for(self, stage: str) -> str:
        """LLM provider for a stage: its own setting, else PAUK_LLM_PROVIDER.

        A bare CLI name gets its model from claude_cli_model or codex_cli_model. Codex has no default: the CLI's
        own changes between versions, so a bare "codex" with no model set stays bare and fails check_providers.
        """
        own = getattr(self, f"{stage}_provider").strip()
        provider = own or self.llm_provider.strip() or "cloudru"
        model = {"claude": self.claude_cli_model, "codex": self.codex_cli_model}.get(provider.strip())
        return f"{provider.strip()}:{model}" if model else provider

    @property
    def cloudru_options(self) -> dict[str, str]:
        """Cloud.ru factory arguments, separate from OpenRouter credentials and model IDs."""
        return {"cloudru_api_key": self.cloudru_api_key, "cloudru_model": self.cloudru_model,
                "cloudru_base_url": self.cloudru_base_url}

    @property
    def static_dir(self) -> Path:
        return self.data_dir / "static"

    @property
    def raw_dir(self) -> Path:
        return self.data_dir / "raw"

    @property
    def prepared_dir(self) -> Path:
        return self.data_dir / "prepared"

    @property
    def cache_dir(self) -> Path:
        return self.data_dir / "cache"

    @property
    def pdf_dir(self) -> Path:
        return self.data_dir / "pdf"

    @property
    def audit_dir(self) -> Path:
        return self.data_dir / "audit"

    @property
    def gui_dir(self) -> Path:
        return self.data_dir / "gui"

    @property
    def search_dir(self) -> Path:
        return self.data_dir / "search"

    @property
    def osa_dir(self) -> Path:
        return self.data_dir / "osa"

settings = Settings()
