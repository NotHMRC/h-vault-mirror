# h-vault-mirror: Caddy + one Python program. Built by install.sh (podman) or compose.yml (Docker, for NAS boxes).
# Builds for amd64, arm64, and 32-bit ARM down to the Pi Zero W (ARMv6). Nothing is compiled.
FROM docker.io/library/caddy:2 AS caddy

FROM docker.io/library/python:3.12-slim
ARG TARGETARCH
ARG TARGETVARIANT
COPY --from=caddy /usr/bin/caddy /usr/bin/caddy
COPY tools/get-cloudflared.py /tmp/get-cloudflared.py
# brotli + zstd make the ready-made compressed copies of the pages
RUN apt-get update && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends brotli zstd && rm -rf /var/lib/apt/lists/* \
 && python3 /tmp/get-cloudflared.py "$TARGETARCH" "$TARGETVARIANT" && rm /tmp/get-cloudflared.py \
 && pip install --no-cache-dir 'markdown>=3.6,<4' 'segno>=1.6,<2'
COPY app /app
ENV HVM_DATA=/data PYTHONUNBUFFERED=1
VOLUME /data
# Which host/host.sh this needs (its HELPER number): automatic updates stop and say so on a box with an older one
LABEL hvm.helper=1
# 8450 = this network (setup page + mirror); 80/443 = the public domain, if the owner picks one
EXPOSE 8450 80 443
ENTRYPOINT ["python3", "-I", "/app/hvm.py"]
