# Starter preset image: Python 3.11 with build-time dependencies from the trusted ref.
# Dependencies are installed during image build into /opt/venv; runtime network stays off.
FROM python:3.11-slim-bookworm@sha256:94a8fee35252d06ab75856f15f12c7bae67b10e8a6da93c7fded82b2610926cd
RUN apt-get update && apt-get install -y --no-install-recommends make git \
    && rm -rf /var/lib/apt/lists/* \
    && useradd --uid 10001 --create-home gate && mkdir /work && chown gate:gate /work \
    && python -m venv /opt/venv
ENV PATH="/opt/venv/bin:${PATH}"
COPY . /opt/deps/
RUN set -e; \
    rm -f /opt/deps/Dockerfile; \
    if [ -f /opt/deps/requirements.txt ]; then \
        pip install --no-cache-dir -r /opt/deps/requirements.txt; \
    elif [ -f /opt/deps/pyproject.toml ]; then \
        python -c 'import subprocess, sys, tomllib; data = tomllib.load(open("/opt/deps/pyproject.toml", "rb")); deps = [d for d in data.get("project", {}).get("dependencies", []) if isinstance(d, str) and d.strip()]; subprocess.check_call([sys.executable, "-m", "pip", "install", "--no-cache-dir", *deps]) if deps else None'; \
    fi; \
    rm -rf /opt/deps
ENV PYTHONSAFEPATH=1 PYTHONDONTWRITEBYTECODE=1 PIP_NO_INDEX=1
USER gate
WORKDIR /work
