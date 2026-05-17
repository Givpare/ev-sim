# Single image for both virtual_charger and virtual_car.
# Pick which one to run by overriding CMD in docker-compose.

FROM python:3.12-slim AS base

# System hygiene
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

# Create non-root user.
RUN useradd --create-home --shell /bin/bash --uid 10001 evsim

WORKDIR /app

# Install deps first so the image layer is cached when source changes.
COPY requirements.txt /app/requirements.txt
RUN pip install -r /app/requirements.txt

# Copy source. .dockerignore should exclude tests/__pycache__/logs/etc.
COPY virtual_charger /app/virtual_charger
COPY virtual_car /app/virtual_car

# Persist daily log archives.
RUN mkdir -p /app/logs /app/data && chown -R evsim:evsim /app
USER evsim

# Sensible defaults; docker-compose overrides these.
ENV LOG_DIR=/app/logs \
    DATA_DIR=/app/data

# Charger ports: 9000 (cable API + dashboard).
# Car port: 9100 (dashboard).
EXPOSE 9000 9100

# Default to charger; override via `command:` in docker-compose for car.
CMD ["python", "-m", "virtual_charger"]
