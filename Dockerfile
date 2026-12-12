FROM python:3.11-slim

RUN apt-get update \
 && apt-get install -y --no-install-recommends ffmpeg ca-certificates \
 && rm -rf /var/lib/apt/lists/*

# yt-dlp changes fast (TikTok/YouTube break it), so always install the newest at build time
RUN pip install --no-cache-dir -U yt-dlp

WORKDIR /app
COPY bot.py /app/bot.py

ENV PYTHONUNBUFFERED=1
EXPOSE 10000
CMD ["python3", "/app/bot.py"]
