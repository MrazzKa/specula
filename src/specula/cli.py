"""Командная строка Specula.

    specula <вход> <отчёт>                 # прогон: путь к документу и путь к отчёту
    specula run <вход> <отчёт> [опции]
    specula serve                          # веб-интерфейс
    specula eval <отчёт.json>              # самопроверка на эталоне
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import typer
from rich.console import Console
from rich.table import Table

from .config import ConfigError, load_settings
from .document import DocumentError
from .llm import LLMError

app = typer.Typer(add_completion=False, help="Specula — ИИ-агент проверки требований (ISO 29148, IEEE 830).")
console = Console()
SUBCOMMANDS = {"run", "serve", "eval", "--help", "-h", "--version"}


@app.command()
def run(
    input: Path = typer.Argument(..., help="Документ требований: PDF, DOCX, MD, TXT, HTML."),
    output: Path = typer.Argument(Path("reports/report.md"), help="Файл отчёта (.md, .html, .pdf или .json)."),
    formats: str = typer.Option("md,html,pdf,json", "--formats", "-f", help="Какие форматы записать рядом."),
    provider: str = typer.Option(None, "--provider", "-p", help="anthropic | google | openai | ollama (по умолчанию из .env)."),
    model: str = typer.Option(None, "--model", "-m", help="Модель анализа (переопределяет .env)."),
    fast_model: str = typer.Option(None, "--fast-model", help="Модель нарезки требований."),
    offline: bool = typer.Option(False, "--offline", help="Без LLM: только детерминированные правила."),
    no_cache: bool = typer.Option(False, "--no-cache", help="Не использовать кэш ответов модели."),
    golden: Path = typer.Option(None, "--golden", help="После прогона сверить отчёт с эталоном (YAML)."),
) -> None:
    """Проверить документ требований и записать отчёт."""
    from .pipeline import Pipeline
    from .render import write_all

    settings = None
    if not offline:
        try:
            settings = load_settings(provider=provider, model=model, fast_model=fast_model, use_cache=not no_cache)
        except ConfigError as e:
            console.print(f"[red]Ошибка конфигурации:[/] {e}")
            raise typer.Exit(2)

    mode = "офлайн (правила)" if offline else f"{settings.provider}: {settings.deep_model} / {settings.fast_model}"  # type: ignore[union-attr]
    console.print(f"[bold]Specula[/] · документ [cyan]{input}[/] · {mode}")

    def on_event(ev: dict) -> None:
        st = ev["status"]
        if st == "start":
            console.print(f"  [blue]▶[/] {ev['title']}…")
        elif st == "done":
            console.print(f"  [green]✓[/] {ev['title']}: {ev['message']}")
        elif st == "progress":
            console.print(f"    [dim]{ev['message']}[/]")

    try:
        report = asyncio.run(Pipeline(settings, offline=offline, on_event=on_event).run(input))
    except (DocumentError, LLMError) as e:
        console.print(f"[red]Ошибка:[/] {e}")
        raise typer.Exit(1)

    wanted = {f.strip().lower() for f in formats.split(",") if f.strip()}
    written = write_all(report, output, wanted)
    if "pdf" in wanted and "pdf" not in written:
        console.print("[yellow]PDF не создан: нет WeasyPrint или системных библиотек pango (см. README). Остальные форматы записаны.[/]")

    t = Table(title="Итог прогона", show_header=False)
    v = report.verdict
    ready = {"no": "[red]нет[/]", "conditional": "[yellow]с оговорками[/]", "yes": "[green]да[/]"}
    t.add_row("Требований", str(len(report.requirements)))
    t.add_row("Нарушений", f"{len(report.findings)} (критичных {report.count('critical')}, существенных {report.count('major')}, незначительных {report.count('minor')})")
    t.add_row("Разработку начинать", ready[v.dev_ready])
    t.add_row("Тестирование начинать", ready[v.test_ready])
    p = report.passport
    t.add_row("LLM-вызовов / стоимость", f"{p.total_calls} / " + ("н/д" if p.total_cost is None else f"${p.total_cost:.2f}"))
    for k, path in written.items():
        t.add_row(f"Файл ({k})", str(path))
    console.print(t)
    for w in report.warnings:
        console.print(f"[yellow]⚠ {w}[/]")

    if golden:
        from .evaluate import evaluate, print_eval

        print_eval(evaluate(report, golden), console)


@app.command()
def serve(
    host: str = typer.Option("127.0.0.1", help="Адрес."),
    port: int = typer.Option(8000, help="Порт."),
) -> None:
    """Веб-интерфейс: загрузка документа, живой прогресс, отчёт в браузере."""
    import uvicorn

    console.print(f"[bold]Specula[/] веб-интерфейс: http://{host}:{port}")
    uvicorn.run("specula.web.app:app", host=host, port=port, log_level="warning")


@app.command("eval")
def eval_cmd(
    report_json: Path = typer.Argument(..., help="JSON-отчёт прогона (report.json)."),
    golden: Path = typer.Option(Path("golden/requirements.golden.yaml"), "--golden", "-g", help="Эталон дефектов."),
) -> None:
    """Сверить отчёт с эталоном: какую долю заранее известных дефектов нашёл агент (recall)."""
    from .evaluate import evaluate, print_eval
    from .schemas import Report

    report = Report.model_validate_json(report_json.read_text(encoding="utf-8"))
    print_eval(evaluate(report, golden), console)


def main() -> None:
    # «specula вход.md отчёт.md» — без подкоманды запускаем прогон
    if len(sys.argv) > 1 and sys.argv[1] not in SUBCOMMANDS and not sys.argv[1].startswith("-"):
        sys.argv.insert(1, "run")
    if len(sys.argv) > 1 and sys.argv[1] == "--version":
        from .version import agent_commit, agent_version

        print(f"specula {agent_version()} ({agent_commit()})")
        return
    app()


if __name__ == "__main__":
    main()
