"""Конфигурация агента: провайдер LLM, модели по этапам, ключи (из .env или окружения)."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv

PROVIDERS = ("anthropic", "google", "openai", "ollama")

DEFAULTS = {
    # provider: (модель анализа, модель нарезки, параллелизм)
    "anthropic": ("claude-opus-5-5", "claude-sonnet-5-5", 6),
    "google": ("gemini-flash-latest", "gemini-flash-latest", 1),
    "openai": ("gpt-4o-mini", "gpt-4o-mini", 4),
    "ollama": ("qwen2.5:14b", "qwen2.5:14b", 1),
}


class ConfigError(RuntimeError):
    pass


@dataclass
class Settings:
    provider: str
    deep_model: str  # анализ: проверка требований, набора, верификация, итог
    fast_model: str  # нарезка требований
    api_key: str | None
    base_url: str | None = None
    concurrency: int = 2
    max_tokens: int = 16000
    temperature: float | None = None
    cache_dir: Path | None = field(default_factory=lambda: Path(".specula_cache"))
    batch_size: int = 6

    @property
    def deep_id(self) -> str:
        return f"{self.provider}:{self.deep_model}"

    @property
    def fast_id(self) -> str:
        return f"{self.provider}:{self.fast_model}"


def _env(*names: str) -> str | None:
    for n in names:
        v = os.getenv(n)
        if v and v.strip() and not v.strip().startswith("your_"):
            return v.strip()
    return None


def load_settings(
    provider: str | None = None,
    model: str | None = None,
    fast_model: str | None = None,
    use_cache: bool = True,
    env_file: str | Path | None = None,
) -> Settings:
    load_dotenv(env_file or Path.cwd() / ".env", override=False)

    provider = (provider or _env("SPECULA_PROVIDER") or "auto").lower()
    if provider in ("gemini", "google-gla"):
        provider = "google"
    if provider in ("claude",):
        provider = "anthropic"

    keys = {
        "anthropic": _env("ANTHROPIC_API_KEY"),
        "google": _env("GEMINI_API_KEY", "GOOGLE_API_KEY"),
        "openai": _env("OPENAI_API_KEY"),
        "ollama": _env("OLLAMA_BASE_URL"),
    }
    if provider == "auto":
        provider = next((p for p in PROVIDERS if keys[p]), "")
        if not provider:
            raise ConfigError(
                "Не найден ключ LLM. Скопируйте .env.example в .env и укажите ANTHROPIC_API_KEY "
                "или бесплатный GEMINI_API_KEY (https://aistudio.google.com/apikey). "
                "Для прогона без LLM используйте флаг --offline."
            )
    if provider not in PROVIDERS:
        raise ConfigError(f"Неизвестный провайдер «{provider}». Допустимо: {', '.join(PROVIDERS)}.")
    if provider != "ollama" and not keys[provider]:
        env_name = {"anthropic": "ANTHROPIC_API_KEY", "google": "GEMINI_API_KEY", "openai": "OPENAI_API_KEY"}[provider]
        raise ConfigError(f"Для провайдера {provider} нужен ключ {env_name} в .env или окружении.")

    d_deep, d_fast, d_conc = DEFAULTS[provider]
    prefix = {"anthropic": "ANTHROPIC", "google": "GEMINI", "openai": "OPENAI", "ollama": "OLLAMA"}[provider]
    deep = model or _env(f"{prefix}_MODEL") or d_deep
    fast = fast_model or _env(f"{prefix}_MODEL_FAST") or (model or _env(f"{prefix}_MODEL") if provider != "anthropic" else None) or d_fast

    temp_raw = _env("SPECULA_TEMPERATURE")
    temperature = float(temp_raw) if temp_raw else (None if provider == "anthropic" else 0.0)

    return Settings(
        provider=provider,
        deep_model=deep,
        fast_model=fast,
        api_key=keys[provider] if provider != "ollama" else None,
        base_url=(keys["ollama"] or "http://localhost:11434") if provider == "ollama" else None,
        concurrency=int(_env("SPECULA_CONCURRENCY") or d_conc),
        max_tokens=int(_env("SPECULA_MAX_TOKENS") or 16000),
        temperature=temperature,
        cache_dir=Path(_env("SPECULA_CACHE_DIR") or ".specula_cache") if use_cache else None,
        batch_size=int(_env("SPECULA_BATCH_SIZE") or 6),
    )
