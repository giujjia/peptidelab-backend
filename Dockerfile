FROM python:3.10-slim

WORKDIR /app

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    TORCH_HOME=/app/.cache/torch

# Todas as dependencias tem wheel para esta imagem; sem compilador na imagem final
COPY requirements.txt requirements.lock ./
RUN pip install --no-cache-dir -r requirements.lock

# Processo sem root; storage e cache do modelo pertencem ao usuario da aplicacao
RUN useradd --create-home --uid 1000 app \
    && mkdir -p /app/storage /app/.cache/torch \
    && chown -R app:app /app

COPY --chown=app:app . .

USER app
