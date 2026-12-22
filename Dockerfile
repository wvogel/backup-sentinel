# --- Restore helper CT template (direction A): Alpine + python3 + dnsmasq + the
#     probe/DHCP agent, baked in and started on boot. Built here so the app can
#     upload it to PVE via the API — nothing for the operator to prepare.
FROM alpine:3.25@sha256:69447917796609cfd4bc55d0e4989e311549510ca3c5ee4eb768e25dce5f78bc AS helper
RUN apk add --no-cache python3 dnsmasq iproute2 iputils openrc
COPY app/services/restore_helper_agent.py /opt/restore-helper-agent.py
RUN printf '#!/sbin/openrc-run\ncommand="/usr/bin/python3"\ncommand_args="/opt/restore-helper-agent.py"\ncommand_background=true\npidfile="/run/restore-helper.pid"\n' \
      > /etc/init.d/restore-helper \
 && chmod +x /etc/init.d/restore-helper \
 && rc-update add restore-helper default \
 # dnsmasq is NOT auto-started: the agent runs it itself with the per-run config
 # (a boot-time instance with the default config would bind the interface first).
 && rc-update add networking boot \
 # Pack the whole (configured) rootfs as the CT template; drop virtual/volatile dirs.
 && tar --exclude=./restore-helper.tar.gz --exclude=./proc --exclude=./sys --exclude=./dev \
        -C / -czf /restore-helper.tar.gz .

# Pinned by digest: the image built is the image reviewed. Dependabot raises it.
FROM python:3.15-slim@sha256:08a4c22c92b79ec821a7ad49768480039ee5b7accac3955228e75366e30abc8e

WORKDIR /app

# Create non-root user
RUN groupadd --system --gid 1000 app \
    && useradd --system --uid 1000 --gid app --no-create-home app

# WeasyPrint (NIS2 PDF report) renders with Pango/HarfBuzz; Inter is the
# report font when no brand font (BSENTINEL_BRAND_FONT_URL) is configured.
# `upgrade`: the base image is pinned by digest and is not rebuilt for every Debian security update (seen
# 2026-12-07: OpenSSL 3.5.9 in the base, 3.5.10 in stable-security). The layer runs again whenever the digest
# above changes (Dependabot, weekly) or this line does.
RUN apt-get update \
    && apt-get upgrade -y \
    && apt-get install -y --no-install-recommends libpango-1.0-0 libpangoft2-1.0-0 libharfbuzz-subset0 fonts-inter fonts-dejavu-core \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt ./
# pip itself at a fixed, current version: the base image ships the one of its build day.
RUN pip install --no-cache-dir pip==26.3.1 \
    && pip install --no-cache-dir -r requirements.txt

COPY app ./app
COPY templates ./templates
COPY static ./static
COPY scripts ./scripts
# The restore helper template, built above; the app uploads it to PVE on demand.
COPY --from=helper /restore-helper.tar.gz /app/assets/restore-helper.tar.gz

# Data and report directories owned by non-root user
RUN mkdir -p /data /reports && chown -R app:app /data /reports /app

ENV BSENTINEL_DATA_DIR=/data \
    XDG_CACHE_HOME=/tmp/cache \
    BSENTINEL_REPORT_DIR=/reports \
    PYTHONUNBUFFERED=1

USER app

EXPOSE 80

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "80"]
