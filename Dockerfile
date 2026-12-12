FROM python:3.11-slim

RUN apt-get update \
 && apt-get install -y --no-install-recommends \
      ffmpeg ca-certificates \
      tesseract-ocr tesseract-ocr-ara tesseract-ocr-eng \
      poppler-utils fonts-dejavu-core \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -U -r /app/requirements.txt

COPY bot.py tools_impl.py /app/

ENV PYTHONUNBUFFERED=1
EXPOSE 10000
CMD ["python3", "/app/bot.py"]
