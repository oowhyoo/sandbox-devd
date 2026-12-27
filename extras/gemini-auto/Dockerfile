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
    libegl-mesa0 \
    libegl1 \
    libgl1 \
    libgles2 \
    libglx-mesa0 \
    novnc \
    openbox \
    procps \
    python3 \
    tzdata \
    websockify \
    x11vnc \
    xvfb \
    && rm -rf /var/lib/apt/lists/*

RUN mkdir -p /etc/chromium/policies/managed \
    && python3 -c 'import json,secrets; t=secrets.token_hex(24); p={"BrowserSignin":0,"3rdparty":{"extensions":{"epafeeafgjmplilgakdbjbgiihcanbnd":{"role":"server","bridgeUrl":f"ws://127.0.0.1:9223/ws?token={t}","wsToken":t}}}}; open("/etc/chromium/policies/managed/gauto.json","w").write(json.dumps(p)+"\n")' \
    && chmod 0644 /etc/chromium/policies/managed/gauto.json
LABEL gauto.browser_signin="0"

RUN groupadd -g 1000 gauto 2>/dev/null || true \
    && useradd -m -u 1000 -g 1000 -s /bin/bash gauto 2>/dev/null || true

WORKDIR /opt/gauto
COPY app/ /opt/gauto/
COPY extension/ /opt/gauto-ext/
RUN chmod +x /opt/gauto/entrypoint.sh /opt/gauto/vnc-ctl.sh

USER 1000:1000
ENTRYPOINT ["/opt/gauto/entrypoint.sh"]
