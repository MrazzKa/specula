# CLAUDE.md — Specula

Specula — ИИ-агент статической проверки требований для хакатона BCC-HUB x MNU Agent Challenge 2026
(кейс «AI Requirements Validator», ТЗ: https://github.com/BCC-HUB/ai-requirements-validator-task).
Дедлайн сдачи: **27 ноября 2026, 23:59 по Астане (UTC+5)**. Ответы в Google-форме можно менять до дедлайна.

## Команды

```bash
uv sync                                                    # зависимости
uv run pytest -q                                           # тесты (без сети, мок-LLM)
uv run specula examples/requirements.md reports/report.md  # прогон (ключ в .env)
uv run specula examples/requirements.md /tmp/o.md --offline  # без LLM
uv run specula eval reports/report.json                    # recall по эталону
uv run specula serve                                       # веб-интерфейс :8000
```

## Архитектура (src/specula)

- `pipeline.py` — этапы: load → lint → extract → assess → set (3 прохода) → verify → synth.
- `prompts.py` — все промпты; общая часть (`BASE`: роль, критерии, документ с номерами строк) одинакова
  для всех этапов ради кэширования у Anthropic.
- `schemas.py` — Pydantic-схемы структурированного вывода (`LLM*`) и модели отчёта.
- `grounding.py` — поиск цитат в тексте; находки без найденных цитат в отчёт не попадают.
- `lint.py` — детерминированные правила; `criteria.py` — каталог критериев 29148/830.
- `render.py` + `templates/` — MD/HTML/PDF/JSON. `evaluate.py` — сверка с `golden/*.yaml`.
- `llm.py` — PydanticAI v2: провайдеры anthropic/google/openai/ollama, ретраи, кэш `.specula_cache`, цены.

## Жёсткие правила

1. **Секреты не коммитить.** `.env` в .gitignore. Перед каждым коммитом: `git diff --cached | grep -iE "sk-ant|AIza|api_key\s*=\s*\S{12}"` — должно быть пусто.
2. **Отчёт в `reports/` правится только прогоном агента.** Никаких ручных правок report.* — это условие ТЗ.
3. **Эталон (`golden/`) не попадает в промпты** и не используется в коде пайплайна. Улучшения промптов —
   только общие (классы дефектов, методика), без упоминания конкретных строк и формулировок документа кейса:
   жюри может проверить агента на другом документе.
4. Отчёт и все тексты для пользователя — на русском.
5. После изменений в коде: `uv run pytest -q` должен проходить.

## Финальный прогон для сдачи

1. Код закоммичен, тесты зелёные, `git status` чистый.
2. `git tag -a v1.0.0 -m "Specula v1.0.0" && git push --follow-tags` — в паспорте отчёта будет версия `v1.0.0`.
3. `uv run specula examples/requirements.md reports/report.md --no-cache --golden golden/requirements.golden.yaml`
4. `uv run specula eval reports/report.json > reports/eval.txt`
5. Проверить отчёт глазами (разделы 1–6, вердикт, нет пустых мест), затем
   `git add reports && git commit -m "Отчёт Specula по документу кейса" && git push`.
6. Если после тега менялся код — новый тег (v1.0.1) и повторить с шага 3.

## Если recall по эталону низкий

Запусти `uv run specula eval reports/report.json`, посмотри пропущенные G-xx. Для каждого пропуска реши, какой
**общий** класс дефекта агент не умеет искать, и усили соответствующий промпт (`ASSESS`, `SET_FOCUS`) или
правило линтера. Прогоняй с кэшем (дёшево), финальный прогон — с `--no-cache`. Сравнивай находки «вне эталона»:
если они полезны — это плюс, если мусор — ужесточай `VERIFY`.
