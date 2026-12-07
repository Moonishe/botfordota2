from dataclasses import dataclass
from pathlib import Path

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


@dataclass(frozen=True)
class LLMRoute:
    provider: str
    base_url: str
    api_key: str
    model: str
    kind: str  # "openai" | "anthropic"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # Telegram
    telegram_bot_token: str = Field(..., description="Telegram Bot API token")
    telegram_chat_id: str = Field(..., description="Target Telegram group/channel ID")
    admin_user_ids: str = Field(default="", description="Comma-separated Telegram user IDs allowed to run commands")
    auto_pin_enabled: bool = Field(default=True, description="Auto-pin patches and major updates")

    # Polling & GitHub
    poll_interval_seconds: int = Field(default=60, ge=15)
    github_token: str = Field(default="")
    github_repos: str = Field(default="muk-as/DOTA2_CLIENT,muk-as/DOTA2_WEB")
    major_change_files_threshold: int = Field(default=20, ge=1)

    # LLM Multi-Provider & Descending Rerouting
    llm_provider_order: str = Field(default="gemini,openai,anthropic")
    llm_proxy_url: str = Field(default="", description="Optional HTTP/HTTPS proxy URL for LLM requests")

    # Gemini (OpenAI-compatible endpoint)
    gemini_api_key: str = Field(default="")
    gemini_base_url: str = Field(default="https://generativelanguage.googleapis.com/v1beta/openai")
    gemini_models: str = Field(
        default=(
            "gemini-4-hydrogen,"
            "gemini-3.8-flash,"
            "gemini-3.6-flash,"
            "gemini-3-flash,"
            "gemini-3.5-flash-lite,"
            "gemini-3.1-flash-lite,"
            "gemini-2.5-flash-lite,"
            "gemma-4-31b-it,"
            "gemma-4-26b-it"
        )
    )

    # OpenAI-compatible (OpenAI, OpenRouter, Groq, DeepSeek, local Ollama/LM Studio)
    openai_api_key: str = Field(default="")
    openai_base_url: str = Field(default="https://api.openai.com/v1")
    openai_models: str = Field(default="gpt-4o-mini")

    # Anthropic Claude
    anthropic_api_key: str = Field(default="")
    anthropic_base_url: str = Field(default="https://api.anthropic.com")
    anthropic_models: str = Field(default="claude-sonnet-4-20250514")

    # Storage
    output_dir: Path = Field(default=Path("output"))
    state_file: Path = Field(default=Path("state.json"))

    @property
    def repo_list(self) -> list[str]:
        return [r.strip() for r in self.github_repos.split(",") if r.strip()]

    @property
    def admin_ids(self) -> set[int]:
        ids: set[int] = set()
        for part in self.admin_user_ids.split(","):
            part = part.strip()
            if part.lstrip("-").isdigit():
                ids.add(int(part))
        return ids

    @property
    def llm_routes(self) -> list[LLMRoute]:
        """Build ordered list of LLM routes across configured providers (strongest -> fallback)."""
        routes: list[LLMRoute] = []
        order = [p.strip().lower() for p in self.llm_provider_order.split(",") if p.strip()]
        for provider in order:
            if provider == "gemini" and self.gemini_api_key:
                for m in self.gemini_models.split(","):
                    m = m.strip()
                    if m:
                        routes.append(
                            LLMRoute(
                                provider="gemini",
                                base_url=self.gemini_base_url,
                                api_key=self.gemini_api_key,
                                model=m,
                                kind="openai",
                            )
                        )
            elif provider == "openai" and self.openai_api_key:
                for m in self.openai_models.split(","):
                    m = m.strip()
                    if m:
                        routes.append(
                            LLMRoute(
                                provider="openai",
                                base_url=self.openai_base_url,
                                api_key=self.openai_api_key,
                                model=m,
                                kind="openai",
                            )
                        )
            elif provider == "anthropic" and self.anthropic_api_key:
                for m in self.anthropic_models.split(","):
                    m = m.strip()
                    if m:
                        routes.append(
                            LLMRoute(
                                provider="anthropic",
                                base_url=self.anthropic_base_url,
                                api_key=self.anthropic_api_key,
                                model=m,
                                kind="anthropic",
                            )
                        )
        return routes
