FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    TZ=Asia/Shanghai

WORKDIR /app

COPY app.py ./
COPY sgcc ./sgcc
COPY cdgas ./cdgas
COPY static ./static
COPY config.example.json ./config.example.json

EXPOSE 8765

CMD ["python", "app.py"]
