"""Обёртка над PydanticAI: модели по провайдерам, структурированный вывод, кэш, ретраи, учёт токенов и стоимости."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import random
import time
from pathlib import Path
from typing import Any, TypeVar

os.environ.setdefault("PYDANTIC_AI_NO_BANNER", "1")

from pydantic import BaseModel  # noqa: E402
from pydantic_ai import Agent  # noqa: E402
from pydantic_ai import exceptions as pe  # noqa: E402
from pydantic_ai.models import Model  # noqa: E402

from .config import Settings  # noqa: E402
from .schemas import StageStat  # noqa: E402

T = TypeVar("T", bound=BaseModel)

TRANSIENT = tuple(
    getattr(pe, n)
    for n in (
        "ModelRateLimitError",
        "ModelOverloadedError",
        "ModelServerError",
        "ModelConnectionError",
        "ModelTimeoutError",
        "ModelRequestTimeout",
        "ModelUnavailableError",
        "ModelEmptyResponseError",
    )
    if hasattr(pe, n)
)
FATAL = tuple(
    getattr(pe, n)
    for n in ("ModelAuthenticationError", "ModelNotFoundError", "ModelQuotaExceededError", "ContentFilterError")
    if hasattr(pe, n)
)


class LLMError(RuntimeError):
    pass


def build_model(settings: Settings, name: str) -> Model:
    p = settings.provider
    if p == "anthropic":
        from pydantic_ai.models.anthropic import AnthropicModel
        from pydantic_ai.providers.anthropic import AnthropicProvider

        return AnthropicModel(name, provider=AnthropicProvider(api_key=settings.api_key))
    if p == "google":
        from pydantic_ai.models.google import GoogleModel
        from pydantic_ai.providers.google import GoogleProvider

        return GoogleModel(name, provider=GoogleProvider(api_key=settings.api_key))
    if p == "openai":
        from pydantic_ai.models.openai import OpenAIChatModel
        from pydantic_ai.providers.openai import OpenAIProvider

        return OpenAIChatModel(name, provider=OpenAIProvider(api_key=settings.api_key))
    if p == "ollama":
        from pydantic_ai.models.ollama import OllamaModel
        from pydantic_ai.providers.ollama import OllamaProvider

        base = settings.base_url.rstrip("/")
        if not base.endswith("/v1"):
            base += "/v1"
        return OllamaModel(name, provider=OllamaProvider(base_url=base))
    raise LLMError(f"Неизвестный провайдер {p}")


def _price(provider: str, model: str, usage: Any) -> float | None:
    if provider == "ollama":
        return 0.0
    try:
        from genai_prices import Usage, calc_price

        u = Usage(
            input_tokens=getattr(usage, "input_tokens", 0) or 0,
            output_tokens=getattr(usage, "output_tokens", 0) or 0,
            cache_read_tokens=getattr(usage, "cache_read_tokens", 0) or 0,
            cache_write_tokens=getattr(usage, "cache_write_tokens", 0) or 0,
        )
        return float(calc_price(u, model_ref=model, provider_id=provider).total_price)
    except Exception:
        return None


class LLM:
    """Единая точка обращения к модели для всех этапов пайплайна."""

    def __init__(self, settings: Settings, models: dict[str, Model] | None = None):
        self.settings = settings
        self.models = models or {
            "deep": build_model(settings, settings.deep_model),
            "fast": build_model(settings, settings.fast_model),
        }
        self.model_names = {"deep": settings.deep_model, "fast": settings.fast_model}
        self.sem = asyncio.Semaphore(max(1, settings.concurrency))
        self.stats: dict[str, StageStat] = {}

    def stat(self, stage: str, tier: str) -> StageStat:
        if stage not in self.stats:
            self.stats[stage] = StageStat(name=stage, model=self.model_names[tier], cost_usd=0.0)
        return self.stats[stage]

    def _model_settings(self) -> dict:
        s: dict[str, Any] = {"max_tokens": self.settings.max_tokens}
        if self.settings.temperature is not None:
            s["temperature"] = self.settings.temperature
        if self.settings.provider == "anthropic":
            # документ и каталог критериев лежат в instructions — кэшируем их между вызовами
            s["anthropic_cache_instructions"] = True
        return s

    def _cache_path(self, tier: str, instructions: str, prompt: str, output_type: type[BaseModel]) -> Path | None:
        if not self.settings.cache_dir:
            return None
        key = hashlib.sha256(
            json.dumps(
                [
                    self.settings.provider,
                    self.model_names[tier],
                    instructions,
                    prompt,
                    output_type.model_json_schema(),
                ],
                ensure_ascii=False,
                sort_keys=True,
            ).encode()
        ).hexdigest()
        return self.settings.cache_dir / f"{key}.json"

    async def run(
        self,
        stage: str,
        tier: str,
        instructions: str,
        prompt: str,
        output_type: type[T],
    ) -> T:
        stat = self.stat(stage, tier)
        cache = self._cache_path(tier, instructions, prompt, output_type)
        if cache and cache.exists():
            stat.calls += 1
            stat.cached_calls += 1
            return output_type.model_validate_json(cache.read_text(encoding="utf-8"))

        agent = Agent(
            self.models[tier],
            output_type=output_type,
            instructions=instructions,
            retries=3,
            model_settings=self._model_settings(),
        )
        attempts = 6
        async with self.sem:
            t0 = time.perf_counter()
            for attempt in range(1, attempts + 1):
                try:
                    result = await agent.run(prompt)
                    break
                except FATAL as e:  # ключ, модель, квота — повторять бессмысленно
                    raise LLMError(f"{type(e).__name__}: {e}") from e
                except (TRANSIENT + (pe.ModelHTTPError, pe.UnexpectedModelBehavior)) as e:
                    status = getattr(e, "status_code", None)
                    if isinstance(e, pe.ModelHTTPError) and status and status < 500 and status not in (408, 409, 429):
                        raise LLMError(f"HTTP {status}: {e}") from e
                    if attempt == attempts:
                        raise LLMError(f"{stage}: модель не ответила после {attempts} попыток: {e}") from e
                    wait = getattr(e, "retry_after", None) or min(60.0, 4.0 * 2 ** (attempt - 1))
                    await asyncio.sleep(wait + random.uniform(0, 1.5))
            stat.seconds += time.perf_counter() - t0

        usage = result.usage
        stat.calls += 1
        stat.input_tokens += (usage.input_tokens or 0)
        stat.output_tokens += (usage.output_tokens or 0)
        price = _price(self.settings.provider, self.model_names[tier], usage)
        stat.cost_usd = None if (price is None or stat.cost_usd is None) else round(stat.cost_usd + price, 5)

        output: T = result.output
        if cache:
            cache.parent.mkdir(parents=True, exist_ok=True)
            cache.write_text(output.model_dump_json(), encoding="utf-8")
        return output
