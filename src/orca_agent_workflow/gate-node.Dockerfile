# Starter preset image: Node 22 (Debian Bookworm slim) with build-time dependencies from the trusted ref.
# Dependencies are installed during image build into /opt/deps/node_modules; runtime network stays off.
FROM node:22-bookworm-slim
RUN apt-get update && apt-get install -y --no-install-recommends make git \
    && rm -rf /var/lib/apt/lists/* \
    && (getent group 10001 >/dev/null || groupadd --gid 10001 gate) \
    && (id -u 10001 >/dev/null 2>&1 || useradd --uid 10001 --gid 10001 --create-home gate) \
    && mkdir -p /work /opt/deps && chown 10001:10001 /work
COPY . /opt/deps/
RUN set -e; \
    rm -f /opt/deps/Dockerfile; \
    if [ -f /opt/deps/package-lock.json ] && [ -f /opt/deps/package.json ]; then \
        cd /opt/deps && npm ci --ignore-scripts --no-audit --no-fund; \
    elif [ -f /opt/deps/package.json ]; then \
        cd /opt/deps && npm install --ignore-scripts --no-audit --no-fund; \
    fi; \
    npm cache clean --force
ENV NODE_PATH=/opt/deps/node_modules \
    PATH="/opt/deps/node_modules/.bin:${PATH}" \
    NPM_CONFIG_OFFLINE=true \
    NPM_CONFIG_UPDATE_NOTIFIER=false \
    NPM_CONFIG_AUDIT=false \
    NPM_CONFIG_FUND=false
USER gate
WORKDIR /work
