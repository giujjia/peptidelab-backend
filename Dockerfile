FROM python:3.10-slim

WORKDIR /app

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    TORCH_HOME=/app/.cache/torch

# Todas as dependencias tem wheel para esta imagem; sem compilador na imagem final
COPY requirements.txt requirements.lock requirements-esm.lock ./
RUN pip install --no-cache-dir -r requirements.lock

# ESM-1v fica fora por padrao: o torch e o modelo pedem mais de 10 GB de memoria no worker
ARG WITH_ESM=false
RUN if [ "$WITH_ESM" = "true" ]; then pip install --no-cache-dir -r requirements-esm.lock; fi

# Processo sem root; storage e cache do modelo pertencem ao usuario da aplicacao
RUN useradd --create-home --uid 1000 app \
    && mkdir -p /app/storage /app/.cache/torch \
    && chown -R app:app /app

COPY --chown=app:app . .

USER app
