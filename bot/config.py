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
    admin_user_ids: str = Field(default="", description="Comma-separated Telegram user IDs allowed to run commands without cooldown")
    command_cooldown_seconds: int = Field(default=120, ge=0, description="Cooldown for /patch and /news for non-admin users")
    auto_pin_enabled: bool = Field(default=True, description="Auto-pin patches and major updates")

    # Polling & GitHub
    poll_interval_seconds: int = Field(default=60, ge=15)
    # Minor events are quietly collected and flushed as ONE calm digest at most every 2 hours
    minor_digest_interval_seconds: int = Field(default=7200, ge=30)
    minor_digest_max_commits: int = Field(default=20, ge=1)
    # Major updates arriving within this window live-edit the same post instead of spamming new ones
    major_merge_window_seconds: int = Field(default=1800, ge=60)
    # Quiet-window coalescer: wait for N seconds of silence after the last incoming event
    # (GitHub + DataVPK + DataVPKchanges) before asking the LLM Editorial Brain, capped by max wait
    event_coalesce_quiet_seconds: int = Field(default=180, ge=30)
    event_coalesce_max_wait_seconds: int = Field(default=600, ge=60)
    # Public Telegram datamine channels scraped via https://t.me/s/<channel>
    telegram_channels: str = Field(default="DataVPK,DataVPKchanges")
    github_token: str = Field(default="")
    github_repos: str = Field(default="muk-as/DOTA2_CLIENT,muk-as/DOTA2_WEB")
    major_change_files_threshold: int = Field(default=50, ge=1)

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

    # NiceAI (OpenAI-compatible) — placed right after gemini-4-hydrogen
    niceai_api_key: str = Field(default="")
    niceai_base_url: str = Field(default="https://api.niceai.rest/v1")
    niceai_models: str = Field(default="glm-5-3-flash")
    niceai_enabled: bool = Field(default=True)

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
    def channel_list(self) -> list[str]:
        result: list[str] = []
        seen_lower: set[str] = set()
        for raw in self.telegram_channels.split(","):
            name = raw.strip().lstrip("@")
            for prefix in ("https://t.me/s/", "https://t.me/", "t.me/s/", "t.me/"):
                if name.lower().startswith(prefix):
                    name = name[len(prefix):]
                    break
            name = name.strip("/")
            key = name.lower()
            if name and key not in seen_lower:
                seen_lower.add(key)
                result.append(name)
        return result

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
        """Build ordered list of LLM routes (gemini-4-hydrogen -> niceai/glm-5-3-flash -> remaining Gemini -> OpenAI -> Anthropic)."""
        routes: list[LLMRoute] = []
        order = [p.strip().lower() for p in self.llm_provider_order.split(",") if p.strip()]

        gemini_models = [m.strip() for m in self.gemini_models.split(",") if m.strip()]
        niceai_models = [m.strip() for m in self.niceai_models.split(",") if m.strip()]

        def add_gemini(models: list[str]) -> None:
            for m in models:
                routes.append(
                    LLMRoute(
                        provider="gemini",
                        base_url=self.gemini_base_url,
                        api_key=self.gemini_api_key,
                        model=m,
                        kind="openai",
                    )
                )

        def add_niceai() -> None:
            if not self.niceai_enabled or not self.niceai_api_key:
                return
            for m in niceai_models:
                routes.append(
                    LLMRoute(
                        provider="niceai",
                        base_url=self.niceai_base_url,
                        api_key=self.niceai_api_key,
                        model=m,
                        kind="openai",
                    )
                )

        niceai_added = False
        for provider in order:
            if provider == "gemini" and self.gemini_api_key:
                if gemini_models:
                    # Put primary Gemini model first, then NiceAI right after gemini-4-hydrogen, then fallback Gemini models
                    add_gemini(gemini_models[:1])
                    if "niceai" not in order:
                        add_niceai()
                        niceai_added = True
                    add_gemini(gemini_models[1:])
            elif provider == "niceai" and not niceai_added:
                add_niceai()
                niceai_added = True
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
        if not niceai_added and "niceai" not in order:
            add_niceai()
        return routes
