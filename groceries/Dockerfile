FROM python:3.13-slim
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
WORKDIR /app
COPY config.yaml server.py prices.py /app/
COPY web /app/web
CMD ["python3", "/app/server.py"]
