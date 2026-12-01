FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app

RUN apt-get update && apt-get install -y --no-install-recommends \
    gcc \
    libpq-dev \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install --upgrade pip && pip install -r requirements.txt

COPY . .

# Marks the image as a release build: apps/licensing/keys.py then ignores
# JACKIL_LICENSE_PUBLIC_KEY and trusts only the production key.
RUN touch /app/RELEASE_BUILD

RUN chmod +x /app/entrypoint.sh

EXPOSE 8000

# entrypoint runs migrate + collectstatic, then hands off to the CMD
ENTRYPOINT ["/app/entrypoint.sh"]
CMD ["gunicorn", "config.wsgi:application", "--bind", "0.0.0.0:8000", "--workers", "3"]