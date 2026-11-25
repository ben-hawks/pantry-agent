# Debian base so Playwright's Chromium (needed for costco.com) installs cleanly
# on both aarch64 (HA Yellow) and amd64.
FROM python:3.12-slim-bookworm

ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PLAYWRIGHT_BROWSERS_PATH=/opt/pw-browsers

WORKDIR /app
COPY pyproject.toml ./
COPY src ./src
RUN pip install . \
    && python -m playwright install --with-deps chromium

COPY run.sh /run.sh
RUN chmod +x /run.sh

LABEL io.hass.type="addon" io.hass.version="0.1.0"
CMD ["/run.sh"]
