FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app.py .
ENV PYTHONUNBUFFERED=1
CMD ["sh", "-c", "exec gunicorn --workers 1 --threads 4 --timeout 90 --bind 0.0.0.0:${PORT:-8080} app:app"]
