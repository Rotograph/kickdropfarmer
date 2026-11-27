# Ported from rangermix/TwitchDropsMiner (MIT), Dockerfile at c04eabc.
FROM alpine:3 AS novnc-assets
RUN apk add --no-cache novnc

FROM ghcr.io/astral-sh/uv:0.13.8 AS uv

FROM python:3.13-alpine
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 PORT=8080 \
    KDM_DATA_DIR=/app/data KDM_BROWSER_DIR=/app/browser KDM_LOG_DIR=/app/logs
WORKDIR /app
RUN apk upgrade --no-cache \
    && apk add --no-cache chromium xvfb openbox x11vnc xdotool tzdata tini
# Only what core/rfb.js imports: the dashboard never serves noVNC's own app pages.
COPY --from=novnc-assets /usr/share/novnc/core/ /usr/share/novnc/core/
COPY --from=novnc-assets /usr/share/novnc/vendor/ /usr/share/novnc/vendor/
RUN addgroup -g 10001 -S kdm-browser \
    && adduser -u 10001 -S -D -H -h /nonexistent -s /sbin/nologin -G kdm-browser kdm-browser
# The browser profile outlives the sign-in, so Chromium must not offer to store a password, card or address in it.
RUN mkdir -p /etc/chromium/policies/managed \
    && printf '%s\n' '{"PasswordManagerEnabled": false, "AutofillCreditCardEnabled": false, "AutofillAddressEnabled": false, "MetricsReportingEnabled": false}' \
        > /etc/chromium/policies/managed/kdm.json \
    && chmod 0644 /etc/chromium/policies/managed/kdm.json
COPY pyproject.toml uv.lock ./
# The tested versions from uv.lock, hash-checked. The project itself is not installed: it runs from /app, and
# src/web/auth.py reads its version from pyproject.toml.
RUN --mount=from=uv,source=/uv,target=/bin/uv \
    uv export --frozen --no-dev --no-emit-project -o /tmp/requirements.txt \
    && uv pip install --system --no-cache --compile-bytecode --require-hashes -r /tmp/requirements.txt \
    && rm /tmp/requirements.txt && pip uninstall --yes pip
COPY src/ ./src/
COPY main.py LICENSE THIRD_PARTY_NOTICES.md ./
COPY web/ ./web/
RUN mkdir -p /app/data /app/logs /app/browser && chmod 700 /app/data /app/logs /app/browser \
    && chown 10001:10001 /app/browser
EXPOSE 8080
# BusyBox wget: the check runs every 30 s, and a Python start costs far more CPU than this request.
HEALTHCHECK --interval=30s --timeout=3s --start-period=15s --retries=3 \
    CMD ["wget", "-q", "-O", "/dev/null", "-T", "2", "http://127.0.0.1:8080/healthz"]
# Reaps orphaned browser helpers without Compose's `init: true` too; with it, -s stops tini's warning that it is not PID 1.
ENTRYPOINT ["/sbin/tini", "-s", "--"]
CMD ["python", "main.py"]
