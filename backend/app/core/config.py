import os
from pathlib import Path

from pydantic import SecretStr, model_validator
from pydantic_settings import (
    BaseSettings,
    PydanticBaseSettingsSource,
    SettingsConfigDict,
)

_BACKEND_ROOT = Path(__file__).resolve().parents[2]

# How long rate-limit hits are kept; core/mongo.py builds the TTL index from the same number.
RATE_LIMIT_RETENTION_SECONDS = 24 * 60 * 60


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        # e2e points this at e2e/backend.env so tests never touch the dev database.
        env_file=os.environ.get("BACKEND_ENV_FILE", _BACKEND_ROOT / ".env"),
        env_file_encoding="utf-8",
        # A validation error would otherwise echo the whole raw settings dict — including the
        # leading characters of API keys — into the traceback and on into Cloud Logging.
        hide_input_in_errors=True,
    )

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        # pydantic-settings defaults to env vars over .env, so an unrelated global export (e.g.
        # GEMINI_API_KEY set for another CLI tool in ~/.profile) silently shadows this project's
        # backend/.env with no error. Production sets no .env file, so this only ever changes
        # local dev, where the project's own .env is meant to be authoritative.
        return init_settings, dotenv_settings, env_settings, file_secret_settings

    app_name: str = "Piotr Konkol - Praca inżynierska - Podsumowania z użyciem LLM"
    git_sha: str = ""
    gemini_api_key: SecretStr | None = None
    openrouter_api_key: SecretStr | None = None
    exa_api_key: SecretStr | None = None
    openalex_api_key: SecretStr | None = None
    factcheck_api_key: SecretStr | None = None
    ollama_url: str = ""
    # Ollama models allowed to think; every other Ollama model runs with reasoning off, since small Qwens loop when thinking.
    ollama_thinking_models: list[str] = []
    # OpenRouter models sent with reasoning off: the public page waits on them, and thinking took most of a ~14 s summary.
    openrouter_non_reasoning_models: list[str] = ["deepseek/deepseek-v4.1-flash-1017:nitro"]
    debug: bool = False
    # "pretty" — colored human-readable output for local dev.
    # "json" — one JSON object per line with a `severity` field, parsed by GCP Cloud Logging.
    log_format: str = "pretty"
    # If set, logs are additionally written here (plain text, no ANSI colors) alongside stdout.
    log_file: str = ""
    # Browser origins allowed to call this API. Defaults to the Vite dev server; production
    # origins (Firebase Hosting) are injected as JSON via the CORS_ALLOWED_ORIGINS env var.
    cors_allowed_origins: list[str] = ["http://localhost:5173", "http://127.0.0.1:5173"]
    mongodb_uri: str = "mongodb://localhost:27017"
    mongodb_db_name: str = "web_summarization"
    mongodb_jobs_collection: str = "jobs"
    # "auto" asks the model to match the source content's own language instead of naming one.
    supported_summary_languages: list[str] = ["auto", "en", "pl"]
    supported_models: dict[str, list[str]] = {
        "gemini": [
            "gemini-3.8-flash",
            "gemini-4-hydrogen",
            "gemma-4-31b-it",
        ],
        "openrouter": [
            "deepseek/deepseek-v4.1-flash-1017",
            "deepseek/deepseek-v4.1-flash-1017:nitro",
            "deepseek/deepseek-v4-pro-0813",
            "qwen/qwen3.8-flash",
            "qwen/qwen3.8-27b",
            "qwen/qwen3.5-9b",
            "google/gemma-4-26b-a4b-it",
            "ibm-granite/granite-4.2-8b",
            "google/gemma-3-4b-it",
            "mistralai/ministral-3b-2512",
            "liquid/lfm-3-1.7b",
            "openai/gpt-oss-120b",
            "openai/gpt-6-luna",
            "openai/gpt-6.1-terra",
            "qwen/qwen3.8-max-0902",
            "z-ai/glm-5.3",
            "z-ai/glm-5.3-flash",
            "anthropic/claude-haiku-5.5",
            "anthropic/claude-sonnet-5.5",
            "openai/gpt-5.4-nano",
            "xiaomi/mimo-v2.6-flash",
            "tencent/hy4-flash",
            "upstage/solar-pro4",
            "google/gemini-4-hydrogen",
            "meta/muse-ember",
            "liquid/lfm-2.5-24b-a2b",
            "upstage/solar-mini4",
            "nvidia/nemotron-3.5-lightning",
            "meta-llama/llama-3.1-8b-instruct",
            "mistralai/ministral-8b-2512",
            "mistralai/ministral-14b-2512",
            "prism-ml/ternary-bonsai-2-9b",
        ],
        "ollama": [  # "<tag>-thinking" is a local `ollama cp` alias of "<tag>" (it cannot be pulled); list it in OLLAMA_THINKING_MODELS, or it runs without reasoning like "<tag>"
            "qwen3.8:27b",
            "qwen3.8:27b-thinking",
            "qwen4:35b-a3b-q4_K_M",
            "qwen3.5:0.8b",
            "qwen3.5:2b",
            "qwen3.5:4b",
            "qwen3.5:9b",
            "qwen3.5:27b",
            "gemma4:e2b",
            "gemma4:e4b",
            "gemma4:12b",
            "gemma4:26b",
            "gemma4:26b-thinking",
            "gemma4:31b",
            "gpt-oss:20b",
            "muse-glimmer:30b",
            "mimo-v2.6:9b",
        ],
    }
    # strategy -> human-readable label
    supported_processing_strategies: dict[str, str] = {
        "direct": "Bezpośredni — jeden prompt (ekstraktor + abstraktor)",
        "extract_then_synthesize": "Ekstrakcja i synteza — najpierw punkty, wynik wyprowadzony z punktów",
    }
    auth_enabled: bool = False
    auth_secret: SecretStr = SecretStr("")  # the admin password
    # Name -> password of everyone who may read the console and create summaries but change nothing else.
    reviewer_secrets: dict[str, SecretStr] = {}
    jwt_secret: SecretStr = SecretStr("")
    jwt_expire_hours: int = 168
    public_summary_model: dict[str, str] = {
        "model_provider": "openrouter",
        "model_name": "deepseek/deepseek-v4.1-flash-1017:nitro",
    }
    # Characters of source text a public job may carry, whether pasted or scraped from a URL.
    public_max_input_chars: int = 120_000
    public_rate_limit_requests: int = 30
    public_rate_limit_window_minutes: int = 60
    # Each staged expansion costs a paid Exa search and ~8k tokens, so the public page gets a fixed daily budget.
    public_context_expansion_daily_limit: int = 50
    context_queries_per_channel: int = 2
    context_results_per_query: int = 5
    context_selected_sources: int = 4
    context_excerpt_chars: int = 3000
    fact_check_claim_count: int = 5
    title_model: dict[str, str] = {
        "model_provider": "openrouter",
        "model_name": "deepseek/deepseek-v4.1-flash-1017:nitro",
    }
    # Sent explicitly to every model, judge included, and stored on each run and judge pass.
    llm_temperature: float = 1.0
    deepeval_timeout_seconds: int | None = None
    eval_max_concurrent_geval: int = 3
    blocking_work_max_threads: int = 5
    stale_work_timeout_minutes: int = 15
    max_resume_attempts: int = 3
    # Local judge-calibration data (sample, negatives, predictions); unset in production, which turns the calibration API off.
    calibration_data_dir: Path | None = None

    @model_validator(mode="after")
    def _require_secrets_when_auth_enabled(self) -> Settings:
        if self.auth_enabled and not (self.auth_secret and self.jwt_secret):
            raise ValueError("AUTH_ENABLED=true requires both AUTH_SECRET and JWT_SECRET")
        return self

    @model_validator(mode="after")
    def _require_distinct_passwords(self) -> Settings:
        reviewer_passwords = [
            secret.get_secret_value() for secret in self.reviewer_secrets.values()
        ]
        if "" in reviewer_passwords:
            raise ValueError("REVIEWER_SECRETS must not contain an empty password")
        passwords = [self.auth_secret.get_secret_value(), *reviewer_passwords]
        if len(set(passwords)) != len(passwords):
            raise ValueError("AUTH_SECRET and every password in REVIEWER_SECRETS must differ")
        return self

    @model_validator(mode="after")
    def _require_supported_public_model(self) -> Settings:
        provider = self.public_summary_model["model_provider"]
        name = self.public_summary_model["model_name"]
        if name not in self.supported_models.get(provider, []):
            raise ValueError(f"PUBLIC_SUMMARY_MODEL {provider}:{name} is not in supported_models")
        return self

    @model_validator(mode="after")
    def _require_supported_thinking_models(self) -> Settings:
        unknown = set(self.ollama_thinking_models) - set(self.supported_models.get("ollama", []))
        if unknown:
            raise ValueError(
                f"OLLAMA_THINKING_MODELS {sorted(unknown)} are not in supported_models"
            )
        return self

    @model_validator(mode="after")
    def _require_supported_non_reasoning_models(self) -> Settings:
        unknown = set(self.openrouter_non_reasoning_models) - set(
            self.supported_models.get("openrouter", [])
        )
        if unknown:
            raise ValueError(
                f"openrouter_non_reasoning_models {sorted(unknown)} are not in supported_models['openrouter']"
            )
        return self

    @model_validator(mode="after")
    def _require_rate_limit_window_within_retention(self) -> Settings:
        if self.public_rate_limit_window_minutes * 60 > RATE_LIMIT_RETENTION_SECONDS:
            raise ValueError("PUBLIC_RATE_LIMIT_WINDOW_MINUTES must not exceed 24 hours")
        return self


settings = Settings()
