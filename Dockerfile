FROM denoland/deno:bin AS deno
FROM python:3.11-slim
COPY --from=deno /deno /usr/local/bin/deno
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg libopus0 ca-certificates tini && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
RUN useradd --create-home bot
RUN mkdir -p /app/data && chown bot:bot /app/data
ENV CHANNEL_CONFIG_PATH=/app/data/channels.json
COPY bot.py extractor.py ./
USER bot
ENTRYPOINT ["/usr/bin/tini", "--"]
CMD ["python", "-u", "bot.py"]
