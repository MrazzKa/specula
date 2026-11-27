"""Веб-интерфейс Specula: загрузка документа, прогресс прогона в реальном времени (SSE), отчёт в браузере.

Ключ LLM остаётся на сервере (.env) и в браузер не передаётся.
"""

from __future__ import annotations

import asyncio
import json
import re
import uuid
from dataclasses import dataclass, field
from pathlib import Path

from fastapi import FastAPI, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse, HTMLResponse
from sse_starlette.sse import EventSourceResponse

from ..config import ConfigError, load_settings
from ..document import SUPPORTED
from ..pipeline import STAGES, Pipeline
from ..render import write_all

STATIC = Path(__file__).parent / "static"
RUNS = Path(".specula_runs")
SAMPLE = Path(__file__).resolve().parents[3] / "examples" / "requirements.md"
MAX_BYTES = 20 * 1024 * 1024

app = FastAPI(title="Specula", docs_url=None, redoc_url=None)


@dataclass
class Run:
    id: str
    dir: Path
    events: list[dict] = field(default_factory=list)
    done: bool = False
    files: dict[str, Path] = field(default_factory=dict)
    waiters: list[asyncio.Event] = field(default_factory=list)

    def push(self, ev: dict) -> None:
        self.events.append(ev)
        for w in self.waiters:
            w.set()


RUNS_BY_ID: dict[str, Run] = {}


@app.get("/", response_class=HTMLResponse)
async def index() -> HTMLResponse:
    return HTMLResponse((STATIC / "index.html").read_text(encoding="utf-8"))


@app.get("/api/config")
async def config() -> dict:
    try:
        s = load_settings()
        return {"llm": True, "provider": s.provider, "deep": s.deep_model, "fast": s.fast_model,
                "sample": SAMPLE.exists(), "formats": list(SUPPORTED)}
    except ConfigError as e:
        return {"llm": False, "error": str(e), "sample": SAMPLE.exists(), "formats": list(SUPPORTED)}


@app.post("/api/runs")
async def start_run(
    file: UploadFile | None = File(None),
    sample: bool = Form(False),
    offline: bool = Form(False),
) -> dict:
    run_id = uuid.uuid4().hex[:12]
    run_dir = RUNS / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    if sample:
        if not SAMPLE.exists():
            raise HTTPException(404, "Пример не найден")
        src = run_dir / SAMPLE.name
        src.write_bytes(SAMPLE.read_bytes())
    else:
        if file is None or not file.filename:
            raise HTTPException(400, "Загрузите файл требований")
        name = re.sub(r"[^\w.\-]+", "_", Path(file.filename).name)[:120] or "document"
        if Path(name).suffix.lower() not in SUPPORTED:
            raise HTTPException(400, f"Формат не поддерживается. Допустимо: {', '.join(SUPPORTED)}")
        data = await file.read()
        if len(data) > MAX_BYTES:
            raise HTTPException(413, "Файл больше 20 МБ")
        src = run_dir / name
        src.write_bytes(data)

    settings = None
    if not offline:
        try:
            settings = load_settings()
        except ConfigError as e:
            raise HTTPException(400, str(e)) from e

    run = Run(id=run_id, dir=run_dir)
    RUNS_BY_ID[run_id] = run
    asyncio.create_task(_execute(run, src, settings, offline))
    return {"id": run_id, "stages": STAGES}


async def _execute(run: Run, src: Path, settings, offline: bool) -> None:
    try:
        report = await Pipeline(settings, offline=offline, on_event=run.push).run(src)
        run.files = await asyncio.to_thread(write_all, report, run.dir / "report.md", {"md", "html", "pdf", "json"})
        run.push(
            {
                "stage": "result",
                "status": "done",
                "files": sorted(k for k in run.files if k != "source"),
                "summary": {
                    "requirements": len(report.requirements),
                    "findings": len(report.findings),
                    "critical": report.count("critical"),
                    "major": report.count("major"),
                    "minor": report.count("minor"),
                    "dev_ready": report.verdict.dev_ready,
                    "test_ready": report.verdict.test_ready,
                    "cost": report.passport.total_cost,
                    "calls": report.passport.total_calls,
                },
            }
        )
    except Exception as e:  # показываем ошибку в интерфейсе
        run.push({"stage": "result", "status": "error", "message": f"{type(e).__name__}: {e}"})
    finally:
        run.done = True
        for w in run.waiters:
            w.set()


@app.get("/api/runs/{run_id}/events")
async def events(run_id: str):
    run = RUNS_BY_ID.get(run_id)
    if not run:
        raise HTTPException(404, "Прогон не найден")

    async def stream():
        sent = 0
        waiter = asyncio.Event()
        run.waiters.append(waiter)
        try:
            while True:
                while sent < len(run.events):
                    yield {"data": json.dumps(run.events[sent], ensure_ascii=False)}
                    sent += 1
                if run.done and sent >= len(run.events):
                    break
                waiter.clear()
                try:
                    await asyncio.wait_for(waiter.wait(), timeout=15)
                except asyncio.TimeoutError:
                    yield {"comment": "ping"}
        finally:
            run.waiters.remove(waiter)

    return EventSourceResponse(stream())


@app.get("/api/runs/{run_id}/report.{fmt}")
async def report_file(run_id: str, fmt: str):
    run = RUNS_BY_ID.get(run_id)
    if not run or fmt not in run.files:
        raise HTTPException(404, "Файл не найден")
    media = {"md": "text/markdown; charset=utf-8", "html": "text/html; charset=utf-8",
             "pdf": "application/pdf", "json": "application/json"}[fmt]
    return FileResponse(run.files[fmt], media_type=media,
                        filename=None if fmt == "html" else f"specula-report.{fmt}")
