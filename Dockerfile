FROM python:3.12-slim

# Sem .pyc, logs sem buffer e pip sem cache (imagem menor).
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app

COPY requirements.txt .
RUN pip install -r requirements.txt

COPY voyager/ ./voyager/

# Usuário sem privilégios; /app/data recebe o volume do SQLite.
RUN useradd --system --uid 1000 voyager \
    && mkdir -p /app/data \
    && chown voyager:voyager /app/data
USER voyager

CMD ["python", "-m", "voyager.main"]
