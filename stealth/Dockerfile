# Stealth browser service: Camoufox (anti-detect Firefox) running headful on a virtual display (Xvfb),
# exposing Firecrawl's playwright-service API (POST /scrape, GET /health) plus /render (screenshots/actions).
ARG PY_IMAGE=python:3.12-slim-bookworm
FROM ${PY_IMAGE}
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 DEBIAN_FRONTEND=noninteractive
RUN apt-get update && apt-get install -y --no-install-recommends \
      xvfb xauth tini ca-certificates fonts-liberation fonts-dejavu-core fonts-noto-core fonts-noto-color-emoji \
      libgtk-3-0 libdbus-glib-1-2 libxt6 libx11-xcb1 libasound2 libpci3 libegl1 libgl1 libxtst6 libnss3 libxss1 \
    && rm -rf /var/lib/apt/lists/*
RUN useradd -m -u 10001 browser && mkdir -p /data/profiles /app && chown -R browser /data /app
COPY requirements.txt /app/requirements.txt
RUN pip install -r /app/requirements.txt \
    && chown -R browser "$(python -c 'import fpgen,os;print(os.path.dirname(fpgen.__file__))' | tail -n1)"
USER browser
# Download the Camoufox browser build for this camoufox package version into the browser user's cache.
RUN python -m camoufox fetch && (python -m camoufox version > /app/camoufox-version.txt 2>&1 || true)
COPY --chown=browser service.py /app/service.py
WORKDIR /app
EXPOSE 3000
ENTRYPOINT ["/usr/bin/tini", "--"]
CMD ["python", "/app/service.py"]
