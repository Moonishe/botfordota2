from pathlib import Path
from typing import Literal

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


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

    # LLM
    llm_provider: Literal["openai", "anthropic"] = Field(default="openai")
    openai_api_key: str = Field(default="")
    openai_base_url: str = Field(default="https://api.openai.com/v1")
    openai_model: str = Field(default="gpt-4o-mini")

    anthropic_api_key: str = Field(default="")
    anthropic_base_url: str = Field(default="https://api.anthropic.com")
    anthropic_model: str = Field(default="claude-sonnet-4-20250514")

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
