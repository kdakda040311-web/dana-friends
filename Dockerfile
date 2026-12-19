FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    TZ=Asia/Seoul \
    HOST=0.0.0.0 \
    PORT=8080 \
    DATA_DIR=/tmp/dana-friends-data

WORKDIR /app
COPY . /app

EXPOSE 8080

CMD ["python3", "server.py"]
