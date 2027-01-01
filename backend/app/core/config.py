from functools import lru_cache
from pathlib import Path
from typing import List
from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

BASE_DIR = Path(__file__).resolve().parent.parent.parent


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=str(BASE_DIR / ".env"),
        env_file_encoding="utf-8",
        case_sensitive=True,
        extra="ignore",
    )

    # Application
    APP_NAME: str = "ASCEN Engine"
    APP_ENV: str = "development"
    DEBUG: bool = False
    LOG_HTTP_REQUESTS: bool = True
    LOG_OUTBOUND_HTTP: bool = True
    API_PREFIX: str = "/api/v1"

    # Security
    JWT_SECRET_KEY: str = "ascen-dev-only-secret-change-in-production-32chars!"
    JWT_ALGORITHM: str = "HS256"
    JWT_ACCESS_TOKEN_EXPIRE_MINUTES: int = 60
    JWT_REFRESH_TOKEN_EXPIRE_DAYS: int = 7

    # Database & Storage
    DATABASE_URL: str = f"sqlite:///{(BASE_DIR / 'data' / 'ascen_engine.db').as_posix()}"
    STORAGE_DIR: str = str(BASE_DIR / "data" / "storage")
    MAX_UPLOAD_SIZE_MB: int = 15

    # CORS
    CORS_ORIGINS: str = "http://localhost:5173,http://127.0.0.1:5173"

    # Rate Limiting
    RATE_LIMIT_REQUESTS_PER_MINUTE: int = 120
    RATE_LIMIT_CHAT_PER_MINUTE: int = 30

    # Routing Policy
    ALLOW_PAID_FALLBACK: bool = False
    PROVIDER_TIMEOUT_SECONDS: float = 45.0
    PROVIDER_MAX_RETRIES: int = 2
    VALIDATE_GEMINI_ON_CREATE: bool = True

    # Agent Token & Turn Budgets
    AGENT_MAX_TASK_TOKENS: int = 240000
    AGENT_MAX_TURNS_PER_TASK: int = 24
    AGENT_MAX_USER_DAILY_TOKENS: int = 50000000
    AGENT_ESTIMATED_CHARS_PER_TOKEN: int = 4
    AGENT_MAX_REPAIR_ATTEMPTS: int = 3
    AGENT_MAX_TOOL_OUTPUT_CHARS: int = 10000
    GEMINI_CODING_MODEL: str = ""

    # Phase 3 Docker Sandbox Defaults
    SANDBOX_DEFAULT_TIMEOUT_SECONDS: int = 90
    SANDBOX_MAX_TIMEOUT_SECONDS: int = 180
    SANDBOX_CPU_LIMIT: str = "1.0"
    SANDBOX_MEMORY_LIMIT: str = "512m"
    SANDBOX_PIDS_LIMIT: int = 64
    SANDBOX_MAX_SERVICES_PER_WORKSPACE: int = 3
    SANDBOX_MAX_SERVICES_PER_USER: int = 6
    SANDBOX_MAX_CONCURRENT_DOCKER_OPS: int = 4
    SANDBOX_MAX_LOG_BYTES: int = 65536
    TERMINAL_PTY_MAX_SESSIONS_PER_WORKSPACE: int = 4
    TERMINAL_PTY_MAX_SESSIONS_PER_USER: int = 8
    TERMINAL_PTY_IDLE_TIMEOUT_SECONDS: int = 1800
    TERMINAL_PTY_OUTPUT_BUFFER_BYTES: int = 65536

    # Phase 5 Video Resource Limits
    MAX_VIDEO_UPLOAD_SIZE_MB: int = 50
    MAX_VIDEO_FRAMES: int = 12
    MAX_VIDEO_DURATION_SECONDS: int = 600

    # External MCP (Model Context Protocol) Integrations
    MCP_ALLOW_STDIO: bool = False
    MCP_ALLOW_LOCALHOST_HTTP: bool = True
    MCP_REQUEST_TIMEOUT_SECONDS: float = 20.0
    MCP_MAX_SERVERS_PER_USER: int = 12
    MCP_MAX_TOOLS_PER_SERVER: int = 40

    # OpenRouter (free-tier open-weight models)
    OPENROUTER_API_KEY: str = ""
    OPENROUTER_BASE_URL: str = "https://openrouter.ai/api/v1"
    OPENROUTER_FREE_CHAT_MODEL: str = "nvidia/nemotron-3-ultra-550b-a55b:free"
    OPENROUTER_FREE_REASONING_MODEL: str = "nvidia/nemotron-3-nano-omni-30b-a3b-reasoning:free"
    OPENROUTER_FREE_CODE_MODEL: str = "nvidia/nemotron-3-ultra-550b-a55b:free"
    OPENROUTER_FREE_VISION_MODEL: str = "nvidia/nemotron-3.5-super-vl:free"
    OPENROUTER_DAILY_FREE_LIMIT: int = 200

    # Google Gemini (free tier)
    GEMINI_API_KEY: str = ""
    GEMINI_BASE_URL: str = "https://generativelanguage.googleapis.com/v1beta"
    GEMINI_FREE_CHAT_MODEL: str = "gemini-3.1-flash-lite"
    GEMINI_FREE_VISION_MODEL: str = "gemini-3.1-flash-lite"
    GEMINI_FREE_EMBEDDING_MODEL: str = "gemini-embedding-001"
    GEMINI_FREE_STT_MODEL: str = "gemini-3.5-transcribe"
    GEMINI_FREE_STT_BACKUP_MODEL: str = "gemini-transcribe-1"
    GEMINI_FREE_TTS_MODEL: str = "gemini-3.8-flash-tts"
    GEMINI_DAILY_FREE_LIMIT: int = 500

    # Pollinations.ai (genuinely free hosted image generation; API key optional)
    POLLINATIONS_ENABLED: bool = True
    POLLINATIONS_API_KEY: str = ""
    POLLINATIONS_BASE_URL: str = "https://image.pollinations.ai"
    POLLINATIONS_IMAGE_MODEL: str = "default"
    POLLINATIONS_DAILY_FREE_LIMIT: int = 100

    # Cloudflare Workers AI (free 10,000 Neurons/day; preferred via Dynamic API Key Vault as ACCOUNT_ID:API_TOKEN)
    CLOUDFLARE_API_KEY: str = ""
    CLOUDFLARE_ACCOUNT_ID: str = ""
    CLOUDFLARE_API_TOKEN: str = ""
    CLOUDFLARE_BASE_URL: str = "https://api.cloudflare.com/client/v4"
    CLOUDFLARE_IMAGE_MODEL: str = "@cf/black-forest-labs/flux-1-schnell"
    CLOUDFLARE_DAILY_FREE_LIMIT: int = 200

    # Hugging Face Inference Providers
    HUGGINGFACE_API_KEY: str = ""
    HUGGINGFACE_BASE_URL: str = "https://router.huggingface.co"
    HUGGINGFACE_CHAT_MODEL: str = "Qwen/Qwen2.5-7B-Instruct"
    HUGGINGFACE_IMAGE_MODEL: str = "black-forest-labs/FLUX.1-schnell"
    HUGGINGFACE_STT_MODEL: str = "openai/whisper-large-v3-turbo"
    HUGGINGFACE_TTS_MODEL: str = ""
    HUGGINGFACE_EMBEDDING_MODEL: str = "sentence-transformers/all-MiniLM-L6-v2"
    HUGGINGFACE_DAILY_FREE_LIMIT: int = 100

    # Cohere (trial/free tier)
    COHERE_API_KEY: str = ""
    COHERE_BASE_URL: str = "https://api.cohere.com/v2"
    COHERE_CHAT_MODEL: str = "command-r-08-2024"
    COHERE_EMBEDDING_MODEL: str = "embed-english-light-v3.0"
    COHERE_RERANK_MODEL: str = "rerank-v3.5"
    COHERE_DAILY_FREE_LIMIT: int = 100

    @field_validator("MAX_UPLOAD_SIZE_MB")
    @classmethod
    def validate_upload_size(cls, v: int) -> int:
        if v < 1 or v > 100:
            raise ValueError("MAX_UPLOAD_SIZE_MB must be between 1 and 100")
        return v

    @field_validator(
        "AGENT_MAX_TASK_TOKENS",
        "AGENT_MAX_TURNS_PER_TASK",
        "AGENT_MAX_USER_DAILY_TOKENS",
        "AGENT_ESTIMATED_CHARS_PER_TOKEN",
    )
    @classmethod
    def validate_positive_budget(cls, v: int) -> int:
        if v < 1:
            raise ValueError("Agent budget limits must be positive integers")
        return v

    @field_validator("AGENT_MAX_REPAIR_ATTEMPTS")
    @classmethod
    def validate_repair_attempts(cls, v: int) -> int:
        if v < 0 or v > 10:
            raise ValueError("AGENT_MAX_REPAIR_ATTEMPTS must be between 0 and 10")
        return v

    @field_validator("AGENT_MAX_TOOL_OUTPUT_CHARS")
    @classmethod
    def validate_tool_output_chars(cls, v: int) -> int:
        if v < 500 or v > 100000:
            raise ValueError("AGENT_MAX_TOOL_OUTPUT_CHARS must be between 500 and 100000")
        return v

    @property
    def cors_origins_list(self) -> List[str]:
        return [o.strip() for o in self.CORS_ORIGINS.split(",") if o.strip()]

    @property
    def max_upload_bytes(self) -> int:
        return self.MAX_UPLOAD_SIZE_MB * 1024 * 1024

    @property
    def max_video_upload_bytes(self) -> int:
        return self.MAX_VIDEO_UPLOAD_SIZE_MB * 1024 * 1024

    @property
    def storage_path(self) -> Path:
        path = Path(self.STORAGE_DIR)
        path.mkdir(parents=True, exist_ok=True)
        return path

    def has_any_chat_provider(self) -> bool:
        return bool(
            self.OPENROUTER_API_KEY
            or self.GEMINI_API_KEY
            or self.HUGGINGFACE_API_KEY
            or self.COHERE_API_KEY
        )

    def configured_secret_values(self) -> List[str]:
        secrets = [
            self.JWT_SECRET_KEY,
            self.OPENROUTER_API_KEY,
            self.GEMINI_API_KEY,
            self.HUGGINGFACE_API_KEY,
            self.COHERE_API_KEY,
            self.POLLINATIONS_API_KEY,
            self.CLOUDFLARE_API_KEY,
            self.CLOUDFLARE_API_TOKEN,
        ]
        return [s for s in secrets if s and len(s) >= 8]


@lru_cache()
def get_settings() -> Settings:
    return Settings()
