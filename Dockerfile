FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    ROON_DISPLAY_STATE_FILE=/config/roon_state.json \
    ROON_DISPLAY_SETTINGS_FILE=/config/settings.json

RUN apt-get update \
    && apt-get install -y --no-install-recommends fonts-dejavu-core \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY pyproject.toml README.md LICENSE ./
COPY src ./src

RUN pip install --no-cache-dir . \
    && useradd --create-home --shell /usr/sbin/nologin appuser \
    && mkdir -p /config \
    && chown -R appuser:appuser /config /app

USER appuser
VOLUME ["/config"]
EXPOSE 8765

ENTRYPOINT ["roon-cover-display"]
CMD ["run"]
