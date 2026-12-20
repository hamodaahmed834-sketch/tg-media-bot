FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    TG_DATA_DIR=/tmp/botdata

RUN apt-get update \
 && apt-get install -y --no-install-recommends ffmpeg ca-certificates \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /app

RUN pip install --no-cache-dir \
    "pyrogram==2.0.106" \
    "TgCrypto==1.2.5" \
    "requests==2.32.3" \
    "imageio-ffmpeg"

COPY bot.py /app/bot.py

EXPOSE 7860

CMD ["python", "-u", "bot.py"]
