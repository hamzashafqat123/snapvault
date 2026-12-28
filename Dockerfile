FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app
COPY pyproject.toml README.md LICENSE ./
COPY snapvault ./snapvault
RUN pip install ".[demo]" \
    && useradd --create-home --uid 10001 vault \
    && install --directory --owner vault /data

USER vault
VOLUME /data
ENV SNAPVAULT_DEMO_DIR=/data/demo
EXPOSE 8110

CMD ["snapvault", "demo", "--host", "0.0.0.0"]
