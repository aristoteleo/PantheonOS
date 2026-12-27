# Multi-stage Dockerfile for Pantheon ChatRoom
# Optimized version with Python 3.12 for 10-20% performance boost
# Use python:3.12-slim as base for BOTH stages to ensure python binary paths match, preventing broken venv symlinks

# Build the node supervisor from the same revision as Desktop. Downloading a
# fixed Fleet release here left new sandboxes on an older lifecycle protocol.
FROM golang:1.26.4-bookworm AS os-builder
WORKDIR /src
COPY os/go.mod os/go.sum ./os/
COPY apps/go.mod apps/go.sum ./apps/
WORKDIR /src/os
RUN --mount=type=cache,target=/go/pkg/mod go mod download
COPY os/ /src/os/
COPY apps/ /src/apps/
# The node's version, stamped as the Fleet release workflow does
# (fleet-release.yml: -X main.version=${RELEASE_TAG#fleet-v}). The image
# workflow passes the nearest fleet-v* tag; a build without it keeps the
# source's default.
ARG PANTHEON_NODE_VERSION=
RUN --mount=type=cache,target=/go/pkg/mod --mount=type=cache,target=/root/.cache/go-build \
    CGO_ENABLED=0 go build -trimpath \
      -ldflags="-s -w${PANTHEON_NODE_VERSION:+ -X main.version=${PANTHEON_NODE_VERSION}}" \
      -o /out/pantheon ./cmd/pantheon

FROM python:3.12-slim-bookworm AS builder

# ============================================
# Build Arguments (for cache invalidation and path configuration)
# ============================================
# VENV_PATH: Virtual environment location (change this to invalidate venv-related caches)
# CACHE_VERSION: Cache identifier for BuildKit mount cache
#   - Default: "default" (use for normal builds)
#   - Change only when you need to force cache invalidation (e.g., after path changes)
#   - Can be overridden at build time: docker build --build-arg CACHE_VERSION=v2 ...
#   - Note: Dependency changes (pyproject.toml, uv.lock) automatically invalidate cache
#           via COPY layer detection, so you rarely need to change this manually.
ARG VENV_PATH=/venv
ARG CACHE_VERSION=default

# Install system dependencies, uv, and Playwright browser dependencies
RUN apt-get update && apt-get install -y --no-install-recommends \
    git \
    curl \
    build-essential \
    # R environment (needed for compiling rpy2)
    r-base-dev \
    && rm -rf /var/lib/apt/lists/* /tmp/* /var/tmp/* && \
    pip install --no-cache-dir uv

WORKDIR /app

# Install venv outside /app so that "COPY --from=builder /app /app" in the
# production stage copies only source code — no venv files mixed in.
# Using ARG variable to ensure consistency across all RUN commands.
ENV UV_PROJECT_ENVIRONMENT=${VENV_PATH}

# ── Layer 1: dependency files only ──────────────────────────────────────────
# Copy only pyproject.toml + uv.lock so this layer is reused on code-only changes.
# Also copy pantheonos/__init__.py for dynamic version reading (setuptools needs
# it), and give the Agent's package directory (pyproject package-dir) a place.
COPY pyproject.toml uv.lock ./
COPY os/python/pantheonos/__init__.py ./os/python/pantheonos/__init__.py
RUN mkdir -p apps/agent/pantheon

# Install all Python dependencies (no project package itself yet).
# BuildKit cache mount keeps uv's HTTP cache on the host across builds.
# --extra r: install runtime extras only (dev extra excluded to skip pytest tools).
# --no-dev: also excludes [dependency-groups] dev (ipdb, ipython, build tools, etc.).
# Cache ID includes CACHE_VERSION to allow forced cache invalidation when needed.
RUN --mount=type=cache,target=/root/.cache/uv,id=uv-${CACHE_VERSION} \
    echo "Installing base dependencies (cache: ${CACHE_VERSION}, venv: ${VENV_PATH})" && \
    uv sync --no-dev --extra r --no-install-project --python /usr/local/bin/python

# ── Single-cell / paper extras are installed in Layers 2.5–2.7 below — after
# the base uv sync, BEFORE the code COPY — so code-only changes don't re-run
# them and sync's cleanup can't strip them. See the note there.

# Packages removed to reduce image size (install on-demand via system_manager):
# Python packages (~6GB+ saved):
# - squidpy: Advanced spatial transcriptomics (~6GB with spatialdata + dask + datashader dependencies)
#   → scanpy provides basic spatial analysis features (sc.pl.spatial, etc.)
#   → Users needing advanced spatial features: uv pip install squidpy (5-10 min)
# - doubletdetection: Redundant with scrublet (both detect doublets)
# - bbknn: Less common batch correction (scanorama covers main use case)
# - pynndescent: Optional umap-learn accelerator (not essential)
# - spatialdata: Newer spatial package (included as squidpy dependency, ~500MB)
# - decoupler: Specialized functional analysis (lower usage frequency)
# - scikit-image: Large image processing lib (squidpy includes it as dependency)
#
# Packages NOT pre-installed (verified to pull torch/CUDA via uv pip compile):
# - harmonypy: Batch correction (~2MB + torch 873MB + CUDA 3GB)
#   → Use scanorama as alternative (pre-installed above)
# - cell2location: Spatial deconvolution (~20MB + torch + CUDA)
# - scvi-tools: Deep learning framework (~3-4GB with CUDA)
# - scarches: Transfer learning (~3GB with CUDA)
#
# Optimized build metrics:
# - Build time: ~15-18 minutes (vs 50-60 min with R packages, vs 22-25 min with squidpy)
# - Image size: ~2.3-2.5GB (vs 8.5GB with squidpy, vs 3.2GB before optimization)
# - Coverage: 70-80% of workflows without runtime installation (core workflows: 100%)
# - Spatial transcriptomics: Basic features via scanpy (70-80% coverage)
# - Less common features installed on-demand (adds 2-10 minutes per package)

# ── Layers 2.5–2.7: runtime extras, installed BEFORE the application code ────
# These slow installs sit after the base `uv sync` and BEFORE the code COPY
# (Layer 3, below), so a code-only change never re-runs them. There is no
# `uv sync` after them, so sync's cleanup (which drops packages absent from the
# lock file) can't strip them.

# ── Layer 2.5: single-cell analysis extras ──────────────────────────────────
#
# ============================================
# Single Cell Analysis Dependencies (Optimized - 12 packages)
# ============================================
# Based on comprehensive dependency testing with uv pip compile
# ALL packages below are verified CUDA-free (no torch/nvidia dependencies)
# Covers 70-80% of single-cell analysis workflows (core workflows: 100%)
#
# Optimized single-cell stack (~120MB, adds ~3-4 min to build time)
# Focuses on most frequently used packages (>70% usage rate)
#
# IMPORTANT: Uses ${VENV_PATH} variable to ensure consistency with ENV setting.
# Includes verification step to catch installation failures early.
# NOTE: No cache mount used - packages installed directly to venv to avoid hardlink issues
RUN echo "Installing single-cell packages (venv: ${VENV_PATH})" && \
    uv pip install --python ${VENV_PATH}/bin/python --no-cache \
    # Core data structures & framework (~55MB) - 95% usage
    anndata \
    scanpy \
    # Quality control (~5MB) - 85% usage
    scrublet \
    # Clustering & dimensionality reduction (~55MB) - 90% usage
    leidenalg \
    igraph \
    numba \
    umap-learn \
    # Batch correction (~5MB) - 70% usage
    scanorama \
    # Cell type annotation (~18MB) - 75% usage
    celltypist \
    # Functional analysis (~12MB) - 80% usage
    gseapy \
    # Visualization & R interop (~11MB) - 85% usage
    seaborn \
    anndata2ri && \
    echo "Verifying single-cell packages installation..." && \
    ${VENV_PATH}/bin/python -c "import anndata, scanpy, scrublet, leidenalg; print('✓ Single-cell packages verified successfully')"

# ── Layer 3.6: paper writing and figure rendering extras ────────────────────
# Install AFTER uv sync so these lightweight runtime extras are not removed by
# sync cleanup. System-side CLI dependencies live in the production stage.
RUN echo "Installing paper/figure rendering packages (venv: ${VENV_PATH})" && \
    uv pip install --python ${VENV_PATH}/bin/python --no-cache \
    weasyprint \
    svgutils \
    # X11 client: the Browser injects the viewer's keystrokes on the sandbox
    # display with it (apps/desktop/browser.py send_keys), because the xpra
    # shadow's own key injection never reaches Chromium on this image.
    # Installed here rather than in pyproject so `uv sync` cannot prune it.
    python-xlib && \
    echo "Verifying paper/figure rendering packages installation..." && \
    ${VENV_PATH}/bin/python -c "import weasyprint, svgutils, Xlib; print('Paper/figure rendering packages verified successfully')"

# ── Layer 3.7: Install pip in venv ──────────────────────────────────────────
# uv creates venvs without pip by design (recommends using 'uv pip' instead).
# However, for compatibility with shell tools and standard workflows, we install pip.
# This allows 'pip list' and other pip commands to work correctly in the venv.
RUN echo "Installing pip in venv for compatibility..." && \
    uv pip install --python ${VENV_PATH}/bin/python --no-cache pip && \
    ${VENV_PATH}/bin/pip --version && \
    echo "✓ pip installed successfully"

# ── Layer 3: application code ────────────────────────────────────────────────
# Copy source LAST — after every dependency/extra install above — so a
# code-only change invalidates ONLY this COPY and the compile below, never the
# expensive package layers. The project is found at runtime via PYTHONPATH and
# .pth files (/app/os/python, /app/apps/agent), so it is intentionally NOT
# installed into the venv (keeps the venv layer
# content-stable across code commits).
COPY . /app/

# Pre-compile project source files to .pyc bytecode.
# Only compile the source (the platform's pantheonos and the Agent's
# apps/agent/pantheon), NOT the venv, so the venv directory stays
# content-stable across code-only changes (critical for Docker layer caching).
# Note: pandas and numpy are already compiled during pip install, no need to recompile.
RUN ${VENV_PATH}/bin/python -m compileall -q /app/os/python/pantheonos /app/apps/agent/pantheon 2>/dev/null || true

# ============================================
# Production Stage (Optimized)
# ============================================
FROM python:3.12-slim-bookworm

# Install runtime dependencies and Playwright browser dependencies
RUN apt-get update && apt-get install -y --no-install-recommends \
    curl \
    wget \
    git \
    ca-certificates \
    # jemalloc for better memory management (10-20% improvement)
    libjemalloc2 \
    # Playwright browser dependencies (required for webtoolset)
    libnss3 \
    libnspr4 \
    libatk1.0-0 \
    libatk-bridge2.0-0 \
    libcups2 \
    libdrm2 \
    libdbus-1-3 \
    libxkbcommon0 \
    libxcomposite1 \
    libxdamage1 \
    libxfixes3 \
    libxrandr2 \
    libgbm1 \
    libpango-1.0-0 \
    libcairo2 \
    libasound2 \
    libatspi2.0-0 \
    # Additional Chromium dependencies
    libx11-6 \
    libx11-xcb1 \
    libxcb1 \
    libxext6 \
    libxshmfence1 \
    # Fonts for better rendering (removed emoji fonts to save ~20MB).
    # noto-cjk: the desktop Browser app streams real Chromium pages to the
    # user — without CJK coverage every Chinese/Japanese/Korean page is tofu.
    fonts-liberation \
    fonts-noto-cjk \
    # Interactive shell tools. The sandbox now serves a real terminal (the pty
    # toolset), and a terminal without an editor or a pager is not one: `vim`
    # was "command not found", so was `less`, and installing them by hand does
    # not survive — apt writes to /usr, which is the image, while only the
    # Volume persists. Belongs here, where every sandbox gets it. ~35 MB.
    vim \
    less \
    nano \
    tree \
    htop \
    jq \
    unzip \
    zip \
    procps \
    file \
    # Paper writing and scientific figure dependencies
    pandoc \
    # qpdf: linearize (web-optimize) compiled PDFs so the viewer can render
    # the first page before the whole file streams in
    qpdf \
    librsvg2-bin \
    libgdk-pixbuf-2.0-0 \
    shared-mime-info \
    # R environment for single-cell analysis
    r-base \
    r-base-dev \
    && rm -rf /var/lib/apt/lists/* /tmp/* /var/tmp/* /var/cache/apt/archives/* \
    # Install Node.js from NodeSource. Node 24 (LTS): the coding agents users
    # install into the Volume (npm install -g, docs/apps/coding-agents.md)
    # need it — on Node 20 npm picks the newest release whose engines it
    # meets, so Pi (>=22.19) came out at 0.74.2, its legacy-node20 line.
    && curl -fsSL https://deb.nodesource.com/setup_24.x | bash - \
    && apt-get install -y --no-install-recommends nodejs \
    && rm -rf /var/lib/apt/lists/* /tmp/* /var/tmp/* \
    && npm install -g ajv ajv-formats \
    && npm cache clean --force \
    # Install uv
    && curl -LsSf https://astral.sh/uv/install.sh | sh \
    && mv /root/.local/bin/uv /usr/local/bin/uv

WORKDIR /app

# ============================================
# Layer Caching Optimization Strategy
# ============================================
# Layers are ordered by stability (most stable first, most volatile last):
# 1. venv (~1-2GB) - changes only when dependencies change
# 2. ENV variables - rarely changes
# 3. Playwright (~300-400MB) - changes only when Playwright version changes
# 4. MCP caches (~150-300MB) - changes only when MCP servers change
# 5. CLI tools (~50MB) - changes only when tool versions change
# 6. Workspace directory - rarely changes
# 7. Application code (~10MB) - changes on every commit ⬅️ MOVED TO END
# 8. Entrypoint setup - depends on application code
#
# This ordering ensures that code-only changes invalidate only the last 2 layers (~10MB),
# keeping all heavy layers (Playwright, MCP, CLI tools) cached.

# Layer A — venv (~1-2GB, stable): only rebuilt when pyproject.toml / uv.lock changes.
# Kept at /venv (same path as builder) to avoid the Docker overlay2 opaque-whiteout
# problem: if we copied to /app/.venv first and then did "COPY /app /app", the second
# COPY would create an opaque whiteout for /app, silently erasing /app/.venv.
# Keeping the two COPYs at non-overlapping paths (/venv vs /app) eliminates the issue.
# Both stages use python:3.12-slim, so venv symlinks remain valid.
# Using ARG to ensure path consistency between builder and production stages.
ARG VENV_PATH=/venv
COPY --from=builder ${VENV_PATH} ${VENV_PATH}

# The Agent's package is apps/agent/pantheon, beside its App manifest; the
# platform's is os/python/pantheonos, beside the Go core. The project is not
# installed into the venv (see the code COPY in the builder), so .pth files
# put both directories on the runtime's path as an installed package would —
# whatever PYTHONPATH a launcher sets (the Hub sets its own).
RUN SITE="$(${VENV_PATH}/bin/python -c 'import sysconfig; print(sysconfig.get_paths()["purelib"])')" && \
    echo /app/apps/agent > "${SITE}/pantheon-agent.pth" && \
    echo /app/os/python > "${SITE}/pantheonos.pth"

# Layer B — Environment variables (stable): Set before installing heavy components.
# PYTHONPATH is just a declaration - the directories don't need to exist yet.
# All heavy installations below (Playwright, MCP, CLI tools) only depend on /venv,
# not on the application code in /app.
# Using ARG to reference venv path consistently.
ARG VENV_PATH=/venv
ENV PATH="${VENV_PATH}/bin:$PATH" \
    PYTHONPATH="/app:/app/os/python:/app/apps/agent" \
    PYTHONUNBUFFERED=1 \
    # PYTHONOPTIMIZE removed: Some packages (e.g., anndata) rely on docstrings at runtime
    # and break when PYTHONOPTIMIZE=2 removes them. Trade-off: slightly higher memory usage
    # for better compatibility with scientific packages.
    # Use jemalloc for better memory management (10-20% improvement)
    LD_PRELOAD=/usr/lib/x86_64-linux-gnu/libjemalloc.so.2 \
    # PYTHONDONTWRITEBYTECODE removed: .pyc files are pre-compiled in builder stage
    # and must remain readable at runtime to benefit from the compileall optimization.
    # Keep uv's package cache inside the image so 'uv run --with' hits it at runtime
    UV_CACHE_DIR=/app/.uv-cache \
    # Install playwright browsers to an explicit path outside /root/.cache.
    # This prevents accidental deletion and makes the installation location unambiguous.
    PLAYWRIGHT_BROWSERS_PATH=/usr/local/share/ms-playwright

# Layer C — Playwright browsers (~300-400MB, stable): only rebuilt when Playwright version changes.
# Using chromium is sufficient for most web scraping/automation tasks.
RUN ${VENV_PATH}/bin/playwright install chromium --with-deps

# Xvfb: a virtual X display so Chromium can run HEADFUL — headless Chromium
# has no tab-capture stack (getDisplayMedia/tabCapture fail with
# NotReadableError), and headful-under-Xvfb is what unlocks native VP8
# capture for the browser stream AND display streaming for any X11 GUI app
# (QuPath, ImageJ, napari...). x11-utils ships xdpyinfo for liveness checks.
RUN apt-get update && apt-get install -y --no-install-recommends \
    xvfb \
    x11-utils \
    && rm -rf /var/lib/apt/lists/* /tmp/* /var/tmp/*

# xpra v6 (xpra.org repo — Debian's 3.x is 2020-era): shadows the Xvfb
# display for the Browser app's sharp low-latency stream; the html5 client
# rides the sandbox tunnel directly, no WebRTC gateway hop. Split packages
# keep it small — the metapackage would drag in audio/printing/GStreamer
# (~840MB). xpra-client/-client-gtk3 look wrong on a server install but the
# accept path imports xpra.client.gui via net/mmap: missing them fails at
# CONNECT time, not startup. gir1.2-gtk-3.0 is the shadow backend's GTK
# typelib ("shadow backend auto is not available" without it), dbus is
# spawned at startup, x11-xserver-utils ships xrandr for stage/unstage
# framebuffer sizing. The stock CSP says frame-ancestors 'self', which
# blanks the client inside the desktop's iframe — relax just that.
RUN curl -fsSL https://xpra.org/xpra.asc -o /usr/share/keyrings/xpra.asc \
    && echo 'deb [signed-by=/usr/share/keyrings/xpra.asc] https://xpra.org/ bookworm main' > /etc/apt/sources.list.d/xpra.list \
    && apt-get update && apt-get install -y --no-install-recommends \
    xpra-server \
    xpra-x11 \
    xpra-codecs \
    # The split codec package does not pull this in with --no-install-recommends.
    # Without it, x264 fails to load and desktop streams silently lose H.264.
    libx264-164 \
    xpra-html5 \
    xpra-client \
    xpra-client-gtk3 \
    dbus \
    dbus-x11 \
    gir1.2-gtk-3.0 \
    python3-gi \
    x11-xserver-utils \
    && rm -rf /var/lib/apt/lists/* /tmp/* /var/tmp/* \
    && /usr/bin/python3 -c 'from xpra.codecs.x264 import encoder; encoder.selftest(full=False); assert any(s.encoding == "h264" for s in encoder.get_specs()); print("Xpra x264 codec ready")' \
    && printf "Content-Security-Policy: script-src 'self' 'unsafe-inline' ; font-src 'self' ; object-src 'none' ; child-src 'self' ; worker-src 'self' ; frame-ancestors * ; form-action 'self'\n" \
       > /etc/xpra/http-headers/10_content_security_policy.txt

# ============================================
# Layer D — MCP Server Caches (~150-300MB, stable)
# ============================================
# Pre-download and cache MCP servers to avoid first-run installation delays
# This significantly reduces pod startup time when agents first use these tools
#
# Servers:
# - context7 (npx @upstash/context7-mcp): ~100-200MB cache from npm
# - biomcp (uv run --with biomcp-python==0.7.3): Python environment cache
RUN echo "Pre-warming context7 MCP server cache (downloading npm packages)..." && \
    npm install -g @upstash/context7-mcp && \
    npm cache clean --force && \
    echo "context7 cache pre-warmed"

# Pre-warm the 'uv run --with biomcp-python==0.7.3' cache by running the exact same
# command that MCP will use at runtime. Because UV_CACHE_DIR=/app/.uv-cache is
# baked into the image, the downloaded wheels are available to every container
# without hitting the network again.
# Note: This creates /app/.uv-cache directory, but doesn't require application code.
# Pinned, here and in factory/templates/mcp.json: 0.7.3 is the last release of
# the Python library (1.0.0, 2026-12-21, is a compatibility package whose
# `import biomcp` raises), and an unpinned run fetches whatever is newest.
RUN echo "Pre-warming biomcp uv run cache into /app/.uv-cache..." \
    && mkdir -p /app/.uv-cache \
    && cd /tmp && uv run --with biomcp-python==0.7.3 python -c "import biomcp; print('biomcp ready')" \
    && echo "biomcp uv cache pre-warmed"

# ============================================
# R Packages for Single Cell Analysis (Moved to Runtime)
# ============================================
# R packages removed from Docker image to reduce size (~600-800MB saved)
# These are installed on-demand by system_manager when needed:
# - SoupX: Ambient RNA removal (~300-400MB with dependencies including Seurat)
# - celda: Cell type deconvolution (~300-400MB with Bioconductor dependencies)
#
# Total R dependencies: 200+ packages including Seurat, SingleCellExperiment,
# scater, scran, ComplexHeatmap, ggplot2, etc.
#
# Usage frequency: ~10-20% of single-cell workflows
# Installation time: 5-10 minutes on first use
# Trade-off: Faster builds, smaller images, minimal user impact
#
# Note: r-base and r-base-dev system packages are still installed above (~50MB)
# for rpy2 support and to enable on-demand R package installation

# ============================================
# Layer E — CLI Tools for Report Generation (~50MB, stable)
# ============================================
# Install monolith (HTML bundler), tectonic (LaTeX compiler), and pandoc-crossref
# These are optional tools - if download fails, the build continues
# They can be installed at runtime if needed
RUN (curl -L --retry 3 --retry-delay 5 --max-time 60 \
    https://github.com/Y2Z/monolith/releases/download/v2.7.0/monolith-x86_64-unknown-linux-gnu \
    -o /usr/local/bin/monolith && chmod +x /usr/local/bin/monolith) || \
    echo "Warning: monolith download failed, skipping (can be installed at runtime)" && \
    (curl -L --retry 3 --retry-delay 5 --max-time 60 \
    https://github.com/tectonic-typesetting/tectonic/releases/download/tectonic@0.15.0/tectonic-0.15.0-x86_64-unknown-linux-gnu.tar.gz \
    -o /tmp/tectonic.tar.gz && \
    tar -xzf /tmp/tectonic.tar.gz -C /usr/local/bin && \
    rm -f /tmp/tectonic.tar.gz) || \
    echo "Warning: tectonic download failed, skipping (can be installed at runtime)" && \
    (curl -L --retry 3 --retry-delay 5 --max-time 60 \
    https://github.com/lierdakil/pandoc-crossref/releases/download/v0.3.18.0/pandoc-crossref-Linux.tar.xz \
    -o /tmp/pandoc-crossref.tar.xz && \
    tar -xJf /tmp/pandoc-crossref.tar.xz -C /usr/local/bin && \
    chmod +x /usr/local/bin/pandoc-crossref && \
    rm -f /tmp/pandoc-crossref.tar.xz) || \
    echo "Warning: pandoc-crossref download failed, skipping (can be installed at runtime)"

# PantheonOS node — when a sandbox is wired to a fleet (FLEET_CONTROLLER_URL
# set), the entrypoint runs `pantheon node up` so the sandbox joins the user's fleet as a Node.
# The agent can then transfer files to/from it over the data plane via a single
# transfer() interface (no size branching, no control-plane fallback).
# One binary, two names: `pantheon`, the PantheonOS command, and `fleet`, its
# earlier name (`fleet X` is `pantheon node X`; docs/os/pantheon-cli.md).
COPY --from=os-builder /out/pantheon /usr/local/bin/pantheon
RUN ln -s pantheon /usr/local/bin/fleet

# Layer F — Workspace directory (stable)
RUN mkdir -p /workspace

# ============================================
# Layer G — Application Code (~10MB, changes every commit)
# ============================================
# MOVED TO END: This is the most frequently changing layer.
# By placing it after all heavy layers (Playwright, MCP, CLI tools),
# code-only changes only invalidate this layer and the entrypoint layer below.
# Result: Code changes rebuild only ~10MB instead of ~500-750MB.
# micromamba — one static binary, ~5MB, no Python of its own. It is here for
# the case the four package managers above genuinely cannot serve: R and
# Bioconductor packages that Debian would have to compile from source, and
# bioconda's command-line tools. Envs land on the Volume (MAMBA_ROOT_PREFIX in
# pantheon-userspace.sh) so they persist like everything else.
#
# The analysis baselines below require this binary. Use an immutable upstream
# release and verify it before installation; an HTTP error or broken download
# must fail this layer, never cache a successful layer without micromamba.
RUN curl --fail --location --show-error --silent --retry 3 --retry-all-errors \
      --retry-delay 5 --connect-timeout 15 --max-time 120 \
      https://github.com/mamba-org/micromamba-releases/releases/download/2.9.0-0/micromamba-linux-64 \
      --output /tmp/pantheon-micromamba \
    && echo '366cd9cd8be14df1ab8ed50352a82111082a36686b2d389fdb79a92c3fafb3e3  /tmp/pantheon-micromamba' | sha256sum --check --strict \
    && install -m 0755 /tmp/pantheon-micromamba /usr/local/bin/micromamba \
    && test "$(micromamba --version)" = '2.9.0' \
    && rm /tmp/pantheon-micromamba

# Layer G2 — the analysis baselines (~several GB, change rarely)
#
# The stack the built-in skills actually import, installed once here instead of
# per workspace at runtime. A user's own environment lives on the Volume and
# inherits from these, so what they install persists while these do not have to
# be downloaded again for every sandbox.
#
# SEVERAL environments, not one, because some packages cannot share: pySCENIC
# requires numpy==1.23.5, and in one environment that pin wins the solve and
# drags scanpy and scvi-tools back with it. Each file here is internally
# consistent and reachable by kernelspec name, which is how the notebook
# toolset selects an interpreter anyway.
#
# Only the yml files are copied, and BEFORE /app, so editing agent code does
# not rebuild several gigabytes — only editing a package list does.
COPY docker/analysis-envs /opt/pantheon/analysis-envs
# Each file names the modules that must import, on a `# verify:` line, and the
# build fails if one does not. The solver proving a set of packages CAN be
# installed together is not the same as them working together: squidpy and
# decoupler both solved cleanly into the main environment and then failed on
# import — one on a private anndata name that no longer exists, one inside
# numba. Both shipped, and were only found by running the image. This turns
# that into a build failure.
RUN for f in /opt/pantheon/analysis-envs/*.yml; do \
        python -c "import sys,yaml; yaml.safe_load(open(sys.argv[1]))" "$f" \
            || { echo "FAIL: $f is not valid YAML"; exit 1; }; \
        name="$(basename "$f" .yml)"; \
        echo "building baseline env: $name"; \
        MAMBA_ROOT_PREFIX=/opt/pantheon/mamba \
        micromamba create -y -p "/opt/pantheon/envs/$name" -f "$f" || exit 1; \
        mods="$(sed -n 's/^# verify: *//p' "$f")"; \
        for m in $mods; do \
            "/opt/pantheon/envs/$name/bin/python" -c "import $m" \
                || { echo "FAIL: $name cannot import $m"; exit 1; }; \
        done; \
        echo "  verified: $mods"; \
    done \
    && MAMBA_ROOT_PREFIX=/opt/pantheon/mamba micromamba clean -a -y -q \
    && find /opt/pantheon/envs -name '*.pyc' -delete \
    && rm -rf /opt/pantheon/envs/*/share/doc /opt/pantheon/envs/*/share/man

# Native QuPath + bundled JVM. Keep the distribution separate from source
# layers: opening the app must never download/install software at runtime.
COPY docker/install-qupath.sh /opt/pantheon/install-qupath.sh
RUN sh /opt/pantheon/install-qupath.sh

# The Workspace Apps' Python environments, ready-made. A brand-new Workspace
# installed its Apps one at a time and built each environment with pip (the Web
# App alone, with its browser, took about 100 s). The node passes
# PANTHEON_PYTHON_ENV_SEEDS to the install hooks, and install.py binds an App
# whose environment key matches (App id, exact requirements text, this
# image's pantheon-base interpreter) to the environment here instead of
# building one. Any other key, such as a release that changed an App's
# requirements, builds as before. The App packages come from the Agent App
# release set the hub deploys; only install.py and that pinned download feed
# this layer, so code changes do not rebuild it.
ARG WORKSPACE_APP_RELEASE_URL=https://github.com/aristoteleo/PantheonOS/releases/download/agent-app-v0.9.107/agent-release-set-linux-amd64.tar.gz
ARG WORKSPACE_APP_RELEASE_SHA256=43a395cc787d5824938e0b362740dfae93e5f4dd06e26bb6a1ba796554fcce7d
# The Agent is among them: when the Workspace's machine joins before the
# account's Agent pod, the Agent is placed on the Workspace, and its pip build
# (about 25 s) held every App installed after it.
ARG WORKSPACE_SEEDED_APPS="web desktop evolution notebook files agent"
COPY os/python/pantheonos/appkit/portable_runtime/install.py /tmp/seed-install.py
RUN set -e; work="$(mktemp -d)"; \
    curl --fail --location --show-error --silent --retry 3 --retry-all-errors \
      --connect-timeout 15 --max-time 600 "${WORKSPACE_APP_RELEASE_URL}" --output "$work/release.tar.gz"; \
    echo "${WORKSPACE_APP_RELEASE_SHA256}  $work/release.tar.gz" | sha256sum --check --strict; \
    mkdir "$work/release"; tar -xzf "$work/release.tar.gz" -C "$work/release"; \
    for app in ${WORKSPACE_SEEDED_APPS}; do \
        /opt/pantheon/envs/pantheon-base/bin/python3 -I /tmp/seed-install.py \
            --seed /opt/pantheon/app-envs --package "$work/release/$app"; \
    done; \
    rm -rf "$work" /tmp/seed-install.py /opt/pantheon/app-envs/.downloads
ENV PANTHEON_PYTHON_ENV_SEEDS=/opt/pantheon/app-envs

COPY --from=builder /app /app

# One 32-byte fingerprint of the packaged factory templates, computed at build
# time. template_manager compares it against the copy stored on the user's
# volume and skips the whole per-file smart-overwrite sweep when the image's
# factory content is unchanged — that sweep reads all ~180 packaged files to
# hash them, which on a cold-layer Modal worker measured 8.9 s of lazy pulls.
# templates_legacy (what a legacy chatroom syncs in place of some of them) is
# part of it: a change there must reach the volumes too.
RUN find /app/apps/agent/pantheon/factory/templates /app/apps/agent/pantheon/factory/templates_legacy \
        -type f -not -path '*/__pycache__/*' -print0 \
    | sort -z | xargs -0 md5sum | md5sum | cut -d' ' -f1 \
    > /etc/pantheon-factory-fingerprint

# Layer H — Entrypoint setup (depends on /app)
# This must come after COPY /app because it needs the entrypoint script.
RUN chmod +x /app/docker/docker-entrypoint-dual-mode.sh && \
    cp /app/docker/docker-entrypoint-dual-mode.sh /usr/local/bin/docker-entrypoint.sh

# Root the package managers in the Volume, so what a user installs outlives the
# container — see docker/pantheon-userspace.sh for what and why.
#
# The apt shim goes in /usr/local/bin, which every default PATH searches before
# /usr/bin, and is installed HERE rather than earlier on purpose: every
# apt-get above is a build step that must reach the real apt, and this layer is
# after all of them.
# The `pantheon` command itself, which the image never had.
#
# pyproject declares `pantheon = "pantheon.__main__:main"`, but the build runs
# `uv sync --no-install-project` — deliberately, so that changing agent code
# does not reinstall every dependency — and a console script is only written
# when the project is installed. So /venv/bin/pantheon did not exist, and a
# user opening a terminal in their own workspace could not run the CLI at all.
#
# A wrapper rather than installing the project, which would give up the layer
# caching the flag exists to protect. Both packages are already on PYTHONPATH,
# so the module is importable exactly as the console script would have made it.
#
# Installed as `pantheon-agent`: `pantheon` is the PantheonOS command (the Go
# binary below, docs/os/pantheon-cli.md), which hands the agent's own commands
# (cli, ui, setup, store, ...) to this one.
RUN printf '#!/bin/sh\nexec "${PANTHEON_RUNTIME_PYTHON:-/venv/bin/python}" -m pantheon "$@"\n' \
        > /usr/local/bin/pantheon-agent && \
    chmod +x /usr/local/bin/pantheon-agent

RUN cp /app/docker/pantheon-userspace.sh /usr/local/bin/pantheon-userspace.sh && \
    chmod +x /usr/local/bin/pantheon-userspace.sh && \
    cp /app/docker/pantheon-apt /usr/local/bin/apt && \
    ln -sf /usr/local/bin/apt /usr/local/bin/apt-get && \
    chmod +x /usr/local/bin/apt && \
    printf '. /usr/local/bin/pantheon-userspace.sh\n' > /etc/profile.d/99-pantheon-userspace.sh && \
    printf '\n# Pantheon: root the package managers in the Volume (see the script).\n[ -f /usr/local/bin/pantheon-userspace.sh ] && . /usr/local/bin/pantheon-userspace.sh\n' \
        >> /etc/bash.bashrc


# `conda` and `mamba` name the same thing here — the names everyone already
# types, and there is no second implementation to confuse them with. These are
# for non-interactive callers (scripts, the agent's shell tool); interactive
# shells additionally get functions from pantheon-userspace.sh, because
# `activate` has to run in the caller's shell and a subprocess cannot do it.
RUN printf '#!/bin/sh\nexec micromamba "$@"\n' > /usr/local/bin/conda && \
    printf '#!/bin/sh\nexec micromamba "$@"\n' > /usr/local/bin/mamba && \
    chmod +x /usr/local/bin/conda /usr/local/bin/mamba && \
    cp /app/docker/pantheon-analysis-env /usr/local/bin/pantheon-analysis-env && \
    chmod +x /usr/local/bin/pantheon-analysis-env

# Set default working directory
WORKDIR /workspace

# Health check
HEALTHCHECK --interval=30s --timeout=10s --start-period=40s --retries=3 \
    CMD python -c "import sys; sys.exit(0)"

# Entrypoint
ENTRYPOINT ["/usr/local/bin/docker-entrypoint.sh"]

# No CMD - let entrypoint.sh handle the default command with --id_hash
