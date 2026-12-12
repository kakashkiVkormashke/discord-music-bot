FROM denoland/deno:bin AS deno
FROM python:3.11-slim
COPY --from=deno /deno /usr/local/bin/deno
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg libopus0 libgomp1 libstdc++6 ca-certificates && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt && pip check
COPY tools/install_dj.py /tmp/install_dj.py
RUN python /tmp/install_dj.py
RUN useradd --create-home bot
RUN mkdir -p /app/data && chown bot:bot /app/data
COPY bot.py dj.py dj_store.py stations.py radio_audio.py local_chat.py speak.py entrypoint.py ./
COPY tools/smoke_chat.py ./tools/
CMD ["python", "-u", "entrypoint.py"]
