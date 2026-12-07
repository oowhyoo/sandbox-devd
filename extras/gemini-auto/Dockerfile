FROM debian:trixie-slim

ENV DEBIAN_FRONTEND=noninteractive \
    DISPLAY=:99 \
    LANG=C.UTF-8 \
    TZ=Asia/Shanghai

RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates \
    chromium \
    fonts-liberation \
    fonts-noto-cjk \
    novnc \
    openbox \
    procps \
    python3 \
    tzdata \
    websockify \
    x11vnc \
    xvfb \
    && rm -rf /var/lib/apt/lists/*

RUN groupadd -g 1000 gauto 2>/dev/null || true \
    && useradd -m -u 1000 -g 1000 -s /bin/bash gauto 2>/dev/null || true

WORKDIR /opt/gauto
COPY app/ /opt/gauto/
RUN chmod +x /opt/gauto/entrypoint.sh /opt/gauto/vnc-ctl.sh

USER 1000:1000
ENTRYPOINT ["/opt/gauto/entrypoint.sh"]
