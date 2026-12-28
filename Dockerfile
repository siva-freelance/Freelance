# syntax=docker/dockerfile:1

FROM node:22-slim AS frontend-builder
WORKDIR /frontend
COPY frontend/package.json frontend/package-lock.json ./
RUN npm ci
COPY frontend/ ./
RUN npm run build

FROM python:3.12-slim AS runtime
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    APP_ENV=production \
    PYTHONPATH=/app
WORKDIR /app

COPY pyproject.toml ./
COPY docs/ARCHITECTURE.md ./docs/ARCHITECTURE.md
COPY app/ ./app/
RUN pip install --no-cache-dir -e .

COPY --from=frontend-builder /frontend/dist/freelance-ui/browser ./frontend/dist/freelance-ui/browser

RUN useradd --create-home --shell /bin/bash appuser && chmod -R a+rX /app

EXPOSE 8000
CMD ["python", "-m", "app.render_entry"]
