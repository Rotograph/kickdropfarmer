# Ported from rangermix/TwitchDropsMiner (MIT), Dockerfile at c04eabc.
FROM alpine:3 AS novnc-assets
RUN apk add --no-cache novnc

FROM python:3.13-alpine
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 PORT=8080 \
    KDM_DATA_DIR=/app/data KDM_BROWSER_DIR=/app/browser KDM_LOG_DIR=/app/logs
WORKDIR /app
RUN apk upgrade --no-cache \
    && apk add --no-cache chromium xvfb openbox x11vnc xdotool tzdata
COPY --from=novnc-assets /usr/share/novnc/ /usr/share/novnc/
RUN addgroup -g 10001 -S kdm-browser \
    && adduser -u 10001 -S -D -H -h /nonexistent -s /sbin/nologin -G kdm-browser kdm-browser
COPY pyproject.toml ./
COPY src/ ./src/
RUN pip install --no-cache-dir . && pip uninstall --yes pip
COPY main.py LICENSE THIRD_PARTY_NOTICES.md ./
COPY web/ ./web/
RUN mkdir -p /app/data /app/logs /app/browser && chmod 700 /app/data /app/logs /app/browser \
    && chown 10001:10001 /app/browser
EXPOSE 8080
HEALTHCHECK --interval=30s --timeout=3s --start-period=15s --retries=3 \
    CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://localhost:8080/healthz', timeout=2)"]
CMD ["python", "main.py"]
