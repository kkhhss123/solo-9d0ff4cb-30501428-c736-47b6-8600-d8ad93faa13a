FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    DRILL_DB=/data/drill.db

WORKDIR /srv

# 仅依赖 Flask（requirements 锁版本，便于复现）
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app ./app

RUN mkdir -p /data /data/badge-images
VOLUME ["/data"]

# MODE 由 docker-compose 指定：web(8000) 或 gateway(8001)
EXPOSE 8000 8001
CMD ["python", "-m", "app.main"]
