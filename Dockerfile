FROM python:3.12-slim
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
WORKDIR /app
COPY backend/requirements.txt backend/requirements.txt
RUN pip install --no-cache-dir -r backend/requirements.txt
COPY backend backend
COPY frontend frontend
COPY scripts scripts
RUN useradd --system --no-create-home cafe
USER cafe
WORKDIR /app/backend
EXPOSE 5000
# /api/health answers 503 while the database is unreachable, so "unhealthy" means "can't serve orders"
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:5000/api/health', timeout=4)"
CMD ["python", "serve.py"]
