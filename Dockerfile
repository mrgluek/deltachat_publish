# Base image pinned by digest (python:3.11-slim, checked 2026-12-01); update it on purpose.
FROM python:3.11-slim@sha256:7032841967d07aa3353905945dc186901c89b6b319c61425f4439f677a4a8a34

WORKDIR /app

RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates \
    && rm -rf /var/lib/apt/lists/*

# Unprivileged user. Its numeric id is also in docker-compose.yml and update.sh (one-time chown).
RUN useradd --uid 10001 --user-group --create-home --home-dir /home/bot --shell /usr/sbin/nologin bot \
    && mkdir -p /app/data /home/bot/.config/publishbot \
    && chown -R bot:bot /app/data /home/bot

COPY requirements.txt .
RUN pip install --no-cache-dir --require-hashes -r requirements.txt

# Code stays owned by root: the bot cannot change it. .env and data/ are not copied (.dockerignore).
COPY . .

VOLUME /app/data
ENV DB_PATH=/app/data/publish.db
ENV HOME=/home/bot
ENV PYTHONUNBUFFERED=1
ENV PYTHONDONTWRITEBYTECODE=1

USER bot

CMD ["python", "-u", "bot.py", "serve"]
