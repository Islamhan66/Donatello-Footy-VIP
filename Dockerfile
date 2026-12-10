FROM python:3.12-slim
WORKDIR /app
RUN apt-get update && apt-get install -y --no-install-recommends fonts-dejavu-core ffmpeg && rm -rf /var/lib/apt/lists/*
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY *.py .
ENV PYTHONUNBUFFERED=1
CMD ["sh", "-c", "exec gunicorn --workers 1 --threads 4 --timeout 90 --bind 0.0.0.0:${PORT:-8080} app:app"]
