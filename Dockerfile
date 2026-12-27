FROM python:3.12-slim

WORKDIR /app

# Set environment variables for Python
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    HOME=/app

# Tell HuggingFace where to cache models inside the image
ENV TRANSFORMERS_CACHE=/app/.cache/huggingface \
    HF_HOME=/app/.cache/huggingface \
    TIKTOKEN_CACHE_DIR=/app/.cache/tiktoken

# Install system dependencies (single RUN layer to keep image smaller)
RUN apt-get update && apt-get install -y \
    gcc \
    g++ \
    net-tools \
    curl \
    tree \
    && rm -rf /var/lib/apt/lists/*

# Create directories for logs and workspaces
RUN mkdir -p /app/logs

# ── PyTorch (CPU-only) ────────────────────────────────────────────────────────
# Install CPU-only PyTorch so the much larger CUDA build (~1.7 GB) is never
# pulled.  torch is not declared in pyproject.toml (the Transformers backend
# imports it lazily); it is pinned and installed here instead.  Because the
# CPU wheel is already present, the later `pip install .` will see
# torch>=2.15 as satisfied and skip re-resolving it.
RUN pip install --no-cache-dir \
    torch>=2.15.0 \
    --index-url https://download.pytorch.org/whl/cpu

# ── Transformers and accelerate ───────────────────────────────────────────────
RUN pip install --no-cache-dir transformers>=5.17 accelerate>=1.15

# ── Install the package ───────────────────────────────────────────────────────
# pyproject.toml is the single source of truth for all remaining dependencies.
# Installing from source (rather than editable) bakes a real wheel into the
# image and makes the `oli` / `oli-server` console scripts available on PATH.
COPY . .
RUN pip install --no-cache-dir .

# Pre-cache tiktoken BPE files so token counting works without runtime network.
RUN python -c "import tiktoken; [tiktoken.get_encoding(n) for n in ('cl100k_base', 'o200k_base')]"

EXPOSE 9734

# Launch API Server.
#
# The bind address is passed as a flag, not an env var: settings.json (persisted
# on the oli-configs volume) takes precedence over OLI_* env vars, so a saved
# "host" value would silently override any environment setting. A flag wins over
# both, so the container always listens on 0.0.0.0 for the published port while
# the host side is limited to 127.0.0.1 in docker-compose.yml.
ENTRYPOINT ["oli-server", "--host", "0.0.0.0"]
