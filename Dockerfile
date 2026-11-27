FROM python:3.12-slim

# pango/harfbuzz — для PDF-отчёта (WeasyPrint), DejaVu — кириллица в PDF
RUN apt-get update \
 && apt-get install -y --no-install-recommends libpango-1.0-0 libpangoft2-1.0-0 libharfbuzz0b fonts-dejavu-core git \
 && rm -rf /var/lib/apt/lists/*

COPY --from=ghcr.io/astral-sh/uv:latest /uv /usr/local/bin/uv

WORKDIR /app
COPY pyproject.toml uv.lock README.md ./
COPY src ./src
RUN uv sync --frozen --no-dev
COPY examples ./examples
COPY golden ./golden

ARG SPECULA_COMMIT=unknown
ENV SPECULA_COMMIT=${SPECULA_COMMIT} \
    PATH="/app/.venv/bin:${PATH}" \
    PYTHONUNBUFFERED=1 \
    PYDANTIC_AI_NO_BANNER=1

ENTRYPOINT ["specula"]
CMD ["--help"]
