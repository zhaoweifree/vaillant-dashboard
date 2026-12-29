FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    TZ=Asia/Shanghai

RUN apt-get update && apt-get install -y --no-install-recommends curl \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY app.py ./
COPY sgcc ./sgcc
COPY cdgas ./cdgas
COPY static ./static
COPY config.example.json ./config.example.json

EXPOSE 8765

CMD ["python", "app.py"]
