# Shared Python base image for both the host runtime and sandbox rootfs so
# host-verified precompiled bytecode (minimal_runner.pyc) stays ABI-aligned.
ARG PYTHON_IMAGE=python:3.12-slim-bookworm

# ====================
# Stage 1: Build nsjail from source
# ====================
FROM debian:bookworm-slim AS nsjail-builder

ENV DEBIAN_FRONTEND=noninteractive
# Pin NsJail 4.0 source with the in-process NSTUN policy backend.
ENV NSJAIL_COMMIT=388b9655a696e88df3185d09e36c0378a8532904

RUN apt-get update && apt-get install -y --no-install-recommends \
    git gcc g++ make pkg-config bison flex \
    libprotobuf-dev protobuf-compiler libnl-route-3-dev ca-certificates \
    && rm -rf /var/lib/apt/lists/*

COPY docker/nsjail/nstun-bounded-memory.patch /tmp/nstun-bounded-memory.patch
# Applies on top of nstun-bounded-memory.patch: flush the rest of a partial
# host write via EPOLLOUT instead of waiting for more guest data.
COPY docker/nsjail/nstun-partial-write-flush.patch /tmp/nstun-partial-write-flush.patch

RUN git clone https://github.com/google/nsjail.git /tmp/nsjail && \
    cd /tmp/nsjail && git checkout "${NSJAIL_COMMIT}" && \
    git apply --check /tmp/nstun-bounded-memory.patch && \
    git apply /tmp/nstun-bounded-memory.patch && \
    git apply --check /tmp/nstun-partial-write-flush.patch && \
    git apply /tmp/nstun-partial-write-flush.patch && \
    git submodule update --init --recursive && \
    make -j"$(nproc)" && \
    install -m 0755 nsjail /usr/local/bin/nsjail && \
    rm -rf /tmp/nsjail

COPY docker/loop-device-sync.cc /tmp/loop-device-sync.cc
COPY docker/workload-launcher.cc /tmp/workload-launcher.cc

RUN g++ -std=c++20 -O2 -Wall -Wextra -Werror -Wformat=2 \
        -D_FORTIFY_SOURCE=2 -fstack-protector-strong -fPIE -pie \
        -Wl,-z,relro,-z,now \
        /tmp/loop-device-sync.cc -o /usr/local/bin/tracecat-loop-device-sync && \
    strip /usr/local/bin/tracecat-loop-device-sync && \
    g++ -std=c++20 -O2 -Wall -Wextra -Werror -Wformat=2 \
        -D_FORTIFY_SOURCE=2 -fstack-protector-strong -fPIE -pie \
        -Wl,-z,relro,-z,now \
        /tmp/workload-launcher.cc -o /usr/local/bin/tracecat-workload-launcher && \
    strip /usr/local/bin/tracecat-workload-launcher && \
    rm /tmp/loop-device-sync.cc /tmp/workload-launcher.cc

# ====================
# Stage 2: Create minimal sandbox rootfs
# ====================
FROM node:22.23.4-slim AS node-bin
FROM ${PYTHON_IMAGE} AS sandbox-rootfs

ARG TARGETARCH
ARG DUCKDB_VERSION=2.0.0
# Workflows published before the DuckDB 2.0 bump keep locking a registry
# artifact that bundles this DuckDB version, which loads extensions from
# v<version>/ under the same directory. Drop it once no supported registry
# version bundles it.
ARG DUCKDB_LEGACY_VERSION=1.4.3

RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates curl wget jq iputils-ping git openssh-client squashfs-tools \
    && rm -rf /var/lib/apt/lists/*

# The slim base ships the stdlib without bytecode, and sandboxes mount this
# rootfs read-only, so every sandboxed Python process would recompile the
# stdlib from source. Checked hash-based .pyc files stay valid whatever mtimes
# the later COPY steps leave on the sources. Python still hashes each source
# on import, so an image built on this one that patches a stdlib module never
# runs stale bytecode.
RUN python -m compileall -q -j0 --invalidation-mode checked-hash \
    "$(python -c 'import sysconfig; print(sysconfig.get_path("stdlib"))')"

# This rootfs is shared by run_python and agent sandboxes; CLI additions here
# are intentionally available to both. DuckDB is not available from Bookworm
# apt, so install the official release binary, verify it, preinstall extensions
# (json is built in since 2.0), and wrap the CLI to load those extensions on
# each invocation.
#
# Both the CLI binary and every extension are pinned by sha256: extensions are
# downloaded from the version-pinned repository, verified, and installed from
# local files (DuckDB still validates the signed extensions on load) instead of
# resolving "latest for this version" via a bare INSTALL.
#
# The legacy DuckDB CLI only installs its version's extensions and is then
# removed; the CLI wrapper and init script stay on DUCKDB_VERSION. Its json
# extension is skipped because the legacy Python package links json statically.
#
# The init script caps async_threads before loading httpfs. DuckDB 2.0 defaults
# to 32 async I/O threads and httpfs starts them on load; with the worker pool
# that overruns the run_python sandbox's 64-task RLIMIT_NPROC on hosts with 8
# or more cores, and the CLI aborts. 4 matches what core.duckdb derives for a
# 64-task cap; a script that needs more can SET async_threads itself.
RUN set -eu; \
    arch="${TARGETARCH:-$(dpkg --print-architecture)}"; \
    case "${arch}" in \
        amd64) \
            platform="linux_amd64"; \
            duckdb_sha256="c6507206baf7793c6013dbd82368469a45f20dc0e17a6f92f204602f652ed2bc"; \
            ext_shas="httpfs:ee6c7d7e60a5da1b6f6bf6156b4298b55ddce0496a5bfe628bd6ab6d47eb8e3e inet:afc4efe65dfb5106b18e3ab75753f680bd6eecc5d17ec347a325b3bf0e55cfdd fts:9172520652ce609d163cf30645f382b197f2c7294448a816c77d62b0f029d96e"; \
            legacy_duckdb_sha256="c479794045d094058d3092e404e696508d6310b5d234a8c1945b745678f09d8d"; \
            legacy_ext_shas="httpfs:786b8e1aea9b49bb3072dba9f553d84c1a9aa042e9351124bb3ec2753b221227 inet:07430f6c1ad5a03e6fcbf153c2690765bfd445c9cab40927011105b75bef4a31 fts:ed5e639aee5070dee0b58f60322393c1861c5c82d57164192065ef758f1371b5"; \
            ;; \
        arm64) \
            platform="linux_arm64"; \
            duckdb_sha256="859e1875d2a9515fbb4bf8871061437a14af82320da68c753f094c4b776348fe"; \
            ext_shas="httpfs:f524888fc7d74cc0c6c4a8f7ed5beedac5b12e71cb426503f882c72ce6afbd43 inet:fa189a8adaa657299d05b8f99a181b10223f5063c396514dea06f8219ff646ab fts:d233d2311825da4d9b6efb45edd52b126b18134c7d7083b1e58f6d450ebdabee"; \
            legacy_duckdb_sha256="c709eb3efc74a609af4b92bc885c509a1bd21ddfa71ea1e717420d4dd9fc121b"; \
            legacy_ext_shas="httpfs:662e96fe6c39724be7977649314b92eadf3a9a0c6127c3a3e96611480d6ad04b inet:c48932d9060053e570c76a99169709ad4e52f1ba5cb1a1468e8b1eb00899361a fts:0966c1c9cfb798845b53117ea7f3fd7210fb545d63b1273963075a4b56311a5a"; \
            ;; \
        *) echo "Unsupported DuckDB CLI architecture: ${arch}" >&2; exit 1 ;; \
    esac; \
    curl -fsSL "https://github.com/duckdb/duckdb/releases/download/v${DUCKDB_VERSION}/duckdb-cli-linux-${arch}.tar.gz" -o /tmp/duckdb.tar.gz; \
    echo "${duckdb_sha256}  /tmp/duckdb.tar.gz" | sha256sum -c -; \
    tar -xzf /tmp/duckdb.tar.gz -C /tmp duckdb; \
    rm -f /tmp/duckdb.tar.gz; \
    install -m 0755 /tmp/duckdb /usr/local/bin/duckdb.real; \
    rm -f /tmp/duckdb; \
    mkdir -p /usr/local/lib/duckdb/extensions /usr/local/share/duckdb /tmp/ddbext; \
    install_args=""; \
    for spec in ${ext_shas}; do \
        name="${spec%%:*}"; sha="${spec##*:}"; \
        curl -fsSL "https://extensions.duckdb.org/v${DUCKDB_VERSION}/${platform}/${name}.duckdb_extension.gz" -o "/tmp/ddbext/${name}.duckdb_extension.gz"; \
        echo "${sha}  /tmp/ddbext/${name}.duckdb_extension.gz" | sha256sum -c -; \
        gunzip "/tmp/ddbext/${name}.duckdb_extension.gz"; \
        install_args="${install_args} INSTALL '/tmp/ddbext/${name}.duckdb_extension';"; \
    done; \
    /usr/local/bin/duckdb.real -c "SET extension_directories = ['/usr/local/lib/duckdb/extensions'];${install_args}"; \
    rm -rf /tmp/ddbext; \
    curl -fsSL "https://github.com/duckdb/duckdb/releases/download/v${DUCKDB_LEGACY_VERSION}/duckdb_cli-linux-${arch}.gz" -o /tmp/duckdb-legacy.gz; \
    echo "${legacy_duckdb_sha256}  /tmp/duckdb-legacy.gz" | sha256sum -c -; \
    gunzip /tmp/duckdb-legacy.gz; \
    chmod 0755 /tmp/duckdb-legacy; \
    mkdir -p /tmp/ddbext; \
    install_args=""; \
    for spec in ${legacy_ext_shas}; do \
        name="${spec%%:*}"; sha="${spec##*:}"; \
        curl -fsSL "https://extensions.duckdb.org/v${DUCKDB_LEGACY_VERSION}/${platform}/${name}.duckdb_extension.gz" -o "/tmp/ddbext/${name}.duckdb_extension.gz"; \
        echo "${sha}  /tmp/ddbext/${name}.duckdb_extension.gz" | sha256sum -c -; \
        gunzip "/tmp/ddbext/${name}.duckdb_extension.gz"; \
        install_args="${install_args} INSTALL '/tmp/ddbext/${name}.duckdb_extension'; LOAD ${name};"; \
    done; \
    /tmp/duckdb-legacy -c "SET extension_directory = '/usr/local/lib/duckdb/extensions';${install_args}"; \
    rm -rf /tmp/ddbext /tmp/duckdb-legacy; \
    printf '%s\n' \
        "SET extension_directories = ['/usr/local/lib/duckdb/extensions'];" \
        "SET async_threads = 4;" \
        "LOAD httpfs;" \
        "LOAD inet;" \
        "LOAD fts;" \
        > /usr/local/share/duckdb/tracecat-init.sql; \
    printf '%s\n' \
        '#!/bin/sh' \
        'exec /usr/local/bin/duckdb.real -init /usr/local/share/duckdb/tracecat-init.sql "$@"' \
        > /usr/local/bin/duckdb; \
    chmod 0755 /usr/local/bin/duckdb; \
    jq --version; \
    duckdb --version; \
    test "$(duckdb -csv -noheader -c "SELECT count(*) FROM duckdb_extensions() WHERE extension_name IN ('json', 'httpfs', 'inet', 'fts') AND installed AND loaded;")" = "4"; \
    test "$(duckdb -csv -noheader -c "SELECT current_setting('async_threads');")" = "4"

# Offline static-analysis tools, also shared by run_python and agent sandboxes.
# The Debian packages are pinned to exact versions, so a Bookworm point release
# that replaces one fails the build instead of changing the sandbox silently.
# 7zip ships only 7zz on Bookworm; the 7z link matches the Trixie command name.
RUN apt-get update && apt-get install -y --no-install-recommends \
    file=1:5.44-3 \
    7zip=22.01+really26.02+dfsg-0+deb12u1 \
    xxd=2:9.0.1378-2+deb12u2 \
    ssdeep=2.14.1+git20180629.57fcfff-3 \
    && ln -s /usr/bin/7zz /usr/local/bin/7z \
    && rm -rf /var/lib/apt/lists/*

# Release binaries and the YARA Forge core ruleset, each pinned by sha256.
# betterleaks and yq publish Sigstore-signed checksums; ripgrep, yara-x and
# YARA Forge do not, so theirs are the digests of the reviewed release assets.
# Releases cleared a one-week cooldown when pinned (betterleaks 2.0.3 pinned
# explicitly). The ruleset is precompiled with the pinned yr, which fails the
# build on a rule error.
ARG RIPGREP_VERSION=16.0.0
ARG YARA_X_VERSION=1.25.0
ARG BETTERLEAKS_VERSION=2.0.3
ARG YQ_VERSION=4.54.3
ARG YARA_FORGE_VERSION=20261129
RUN set -eu; \
    arch="${TARGETARCH:-$(dpkg --print-architecture)}"; \
    case "${arch}" in \
        amd64) \
            rg_target="x86_64-unknown-linux-musl"; rg_sha256="54268ab4643c00a290a29b0086066d64b3f56236dd805ec64629a86f9bd29fd0"; \
            yr_target="x86_64-unknown-linux-gnu"; yr_sha256="d41f47bf8f22fd68c70ca4d72c1d26276a81b247b23afb48acc19944ac2a3cd8"; \
            betterleaks_arch="x64"; betterleaks_sha256="08300905d9c526a19712779ba05084a734ed9fdcc633da72a8ec4a708a6ba2ac"; \
            yq_sha256="129534601871538efe0ba4c5e62a34fb1d5f469bcb975c4fddeb467d82974973"; \
            ;; \
        arm64) \
            rg_target="aarch64-unknown-linux-musl"; rg_sha256="374f1886be881e8e8683d7107278f7af1b6017fda75eb97de71f5783f42b0110"; \
            yr_target="aarch64-unknown-linux-gnu"; yr_sha256="06d73202cfccaa842c883083988812fe1e484241f563f41a2c0bfcd2d33a51c4"; \
            betterleaks_arch="arm64"; betterleaks_sha256="8790663ed57553f56aa8b750773c745fc900a5bf88055a224317fea37f096927"; \
            yq_sha256="89f69310b61b68d1245065a1241d1fc843f7a36cd6103ffd77ad987613bd1b67"; \
            ;; \
        *) echo "Unsupported static-analysis tool architecture: ${arch}" >&2; exit 1 ;; \
    esac; \
    yara_forge_sha256="071822064d3c157dc8519e33b83e799a8911a25cc7dee92748a894e8eeae9d7a"; \
    rg="ripgrep-${RIPGREP_VERSION}-${rg_target}"; \
    mkdir /tmp/tools; \
    cd /tmp/tools; \
    curl -fsSL "https://github.com/BurntSushi/ripgrep/releases/download/${RIPGREP_VERSION}/${rg}.tar.gz" -o rg.tar.gz; \
    curl -fsSL "https://github.com/VirusTotal/yara-x/releases/download/v${YARA_X_VERSION}/yara-x-v${YARA_X_VERSION}-${yr_target}.tar.gz" -o yr.tar.gz; \
    curl -fsSL "https://github.com/betterleaks/betterleaks/releases/download/v${BETTERLEAKS_VERSION}/betterleaks_${BETTERLEAKS_VERSION}_linux_${betterleaks_arch}.tar.gz" -o betterleaks.tar.gz; \
    curl -fsSL "https://github.com/mikefarah/yq/releases/download/v${YQ_VERSION}/yq_linux_${arch}" -o yq; \
    curl -fsSL "https://github.com/YARAHQ/yara-forge/releases/download/${YARA_FORGE_VERSION}/yara-forge-rules-core.zip" -o yara-forge.zip; \
    printf '%s  %s\n' \
        "${rg_sha256}" rg.tar.gz \
        "${yr_sha256}" yr.tar.gz \
        "${betterleaks_sha256}" betterleaks.tar.gz \
        "${yq_sha256}" yq \
        "${yara_forge_sha256}" yara-forge.zip \
        | sha256sum -c -; \
    tar -xzf rg.tar.gz --no-same-owner "${rg}/rg"; \
    tar -xzf yr.tar.gz --no-same-owner yr; \
    tar -xzf betterleaks.tar.gz --no-same-owner betterleaks; \
    install -m 0755 "${rg}/rg" betterleaks yq /usr/local/bin/; \
    install -D -m 0755 yr /usr/local/libexec/yara-x/yr; \
    7zz e -y -bd -o/usr/local/share/yara-forge yara-forge.zip packages/core/yara-rules-core.yar > /dev/null; \
    chmod 0644 /usr/local/share/yara-forge/yara-rules-core.yar; \
    /usr/local/libexec/yara-x/yr compile --disable-warnings \
        -o /usr/local/share/yara-forge/yara-rules-core.yarc \
        /usr/local/share/yara-forge/yara-rules-core.yar; \
    cd /; \
    rm -rf /tmp/tools; \
    rg --version; betterleaks version; yq --version

COPY --chmod=755 docker/sandbox/yr /usr/local/bin/yr

# With no network, exercise each tool so a broken install fails the build.
RUN --network=none set -eu; \
    dir="$(mktemp -d)"; \
    cd "${dir}"; \
    # A synthetic Slack token, split so the Dockerfile itself holds no token literal.
    printf 'slack_token = xox%s-%s-%s-%s\n' b 2846571928 3947561029384 aB3dE5gH7jK9mN1pQ3sT5vX7 > leak.ini; \
    printf 'tracecat sandbox static analysis\n' > sample.txt; \
    test "$(rg -c sandbox sample.txt)" = "1"; \
    test "$(printf 'a: {b: 42}\n' | yq '.a.b')" = "42"; \
    test "$(file -b --mime-type sample.txt)" = "text/plain"; \
    test "$(xxd -p sample.txt | xxd -r -p)" = "tracecat sandbox static analysis"; \
    ssdeep -s sample.txt | grep -q sample.txt; \
    7z a -bd -pinfected sample.7z sample.txt > /dev/null; \
    7z t -bd -pinfected sample.7z > /dev/null; \
    betterleaks fs --no-banner --log-level error --redact sample.txt > /dev/null; \
    rc=0; betterleaks fs --no-banner --log-level error --redact --exit-code 42 leak.ini > /dev/null || rc=$?; \
    test "${rc}" = "42"; \
    yr --version; \
    yr scan -C /usr/local/share/yara-forge/yara-rules-core.yarc sample.txt > /dev/null; \
    # The wrapper keeps a scan within a small per-user thread cap on any host.
    chmod 0755 "${dir}"; \
    setpriv --reuid=65534 --regid=65534 --clear-groups bash -c \
        'ulimit -u 16 && yr scan -C /usr/local/share/yara-forge/yara-rules-core.yarc sample.txt' > /dev/null; \
    cd /; \
    rm -rf "${dir}"

COPY --from=ghcr.io/astral-sh/uv:0.13.4 /uv /usr/local/bin/uv
COPY --from=ghcr.io/astral-sh/uv:0.13.4 /uvx /usr/local/bin/uvx

# Install meteorjson and its orjson import shim into the sandbox rootfs so
# jailed workloads (including pre-upgrade pinned registry artifacts that still
# bundle upstream orjson) resolve `import orjson` to meteorjson 3.13.0 via
# site.py's .pth startup hook. The workload launcher and agent shim start with
# -I -S, so no .pth code runs before RLIMIT_NPROC is applied or inside the
# stdlib-only agent shim; the exec'd workload inherits RLIMIT_NPROC and runs
# site.py normally. Keep these pins in sync with pyproject.toml / uv.lock (if
# reverting to upstream orjson, remove this block together with pyproject.toml's
# exclude-dependencies and [orjson] extra).
RUN set -eu; \
    req="$(mktemp)"; \
    printf '%s\n' \
        'meteorjson==3.13.0 \' \
        '    --hash=sha256:2cebda4463266ab9fa4cb7d6131412c4d3f3e99575a324b26e14648a8c7f196d \' \
        '    --hash=sha256:5cb4b32a622e6f07a97792dfc81bc7cc8a1cbb2dfb71da63d9ddf396ea81e16c' \
        'meteorjson-orjson==0.1.0 \' \
        '    --hash=sha256:a6fb3a285d6a8388b5aaf9de3ff721acedcb3b195a98c9767f4ede9998e6db40' \
        > "${req}"; \
    uv pip install --system --no-cache --no-deps --only-binary :all: --require-hashes -r "${req}"; \
    rm -f "${req}"; \
    python -m compileall -q -j0 --invalidation-mode checked-hash \
        "$(python -c 'import sysconfig; print(sysconfig.get_path("purelib"))')"; \
    python -c 'import meteorjson, orjson; assert orjson is meteorjson and orjson.__version__ == "3.13.0"'
COPY --from=nsjail-builder /usr/local/bin/tracecat-workload-launcher /usr/local/bin/tracecat-workload-launcher
COPY --from=node-bin /usr/local/bin/node /usr/local/bin/node
COPY --from=node-bin /usr/local/lib/node_modules /usr/local/lib/node_modules
RUN ln -s ../lib/node_modules/npm/bin/npm-cli.js /usr/local/bin/npm && \
    ln -s ../lib/node_modules/npm/bin/npx-cli.js /usr/local/bin/npx

RUN useradd -m -u 1000 sandbox && \
    mkdir -p /workspace /work /cache /packages /home/sandbox && \
    chown sandbox:sandbox /workspace /work /cache /packages /home/sandbox

ENV HOME=/tmp PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1

# ====================
# Stage 3: Shared base with runtime dependencies
# ====================
FROM ${PYTHON_IMAGE} AS base
COPY --from=ghcr.io/astral-sh/uv:0.13.4 /uv /uvx /usr/local/bin/

ENV HOST=0.0.0.0 PORT=8000

# Copy nsjail binary
COPY --from=nsjail-builder /usr/local/bin/nsjail /usr/local/bin/nsjail

# Copy Node.js + npx for in-process MCP command servers (stdio)
COPY --from=node-bin /usr/local/bin/node /usr/local/bin/node
COPY --from=node-bin /usr/local/lib/node_modules /usr/local/lib/node_modules
RUN ln -s ../lib/node_modules/npm/bin/npm-cli.js /usr/local/bin/npm && \
    ln -s ../lib/node_modules/npm/bin/npx-cli.js /usr/local/bin/npx

# Install runtime packages
RUN apt-get update && apt-get install -y --no-install-recommends \
    acl git openssh-client xmlsec1 libmagic1 curl ca-certificates jq \
    libnl-route-3-200 libprotobuf32 libcap2-bin util-linux \
    squashfs-tools \
    && apt-get -y upgrade \
    && apt-get clean && rm -rf /var/lib/apt/lists/*

# DuckDB (CLI binary + extensions) is stored as a single physical copy inside
# the sandbox rootfs (copied in below). The executor host — including the
# in-process DuckDB Python package used by core.duckdb.execute_sql — reaches it
# through symlinks created right after that copy, so the large extension
# binaries are not stored twice in the image. The Python package loads
# extensions from this directory instead of autoinstalling over the network.
ENV TRACECAT__DUCKDB_EXTENSION_DIRECTORY=/usr/local/lib/duckdb/extensions

# Copy sandbox rootfs. --chmod=755 normalizes every copied path and drops
# setuid/setgid bits at copy time; a recursive chmod after the copy would store
# a second full copy of the rootfs in its own layer.
COPY --from=sandbox-rootfs --chmod=755 /usr /var/lib/tracecat/sandbox-rootfs/usr

# Expose the single rootfs DuckDB copy to the executor host via symlinks, so the
# host CLI and the in-process DuckDB Python package work without a second copy
# of the extension binaries. The nsjail sandbox uses its own (physical) rootfs
# copy and is unaffected by these host-side links.
RUN ln -s /var/lib/tracecat/sandbox-rootfs/usr/local/lib/duckdb /usr/local/lib/duckdb && \
    ln -s /var/lib/tracecat/sandbox-rootfs/usr/local/share/duckdb /usr/local/share/duckdb && \
    ln -s /var/lib/tracecat/sandbox-rootfs/usr/local/bin/duckdb.real /usr/local/bin/duckdb.real && \
    ln -s /var/lib/tracecat/sandbox-rootfs/usr/local/bin/duckdb /usr/local/bin/duckdb && \
    jq --version && duckdb --version

COPY --from=sandbox-rootfs --chmod=755 /lib /var/lib/tracecat/sandbox-rootfs/lib
COPY --from=sandbox-rootfs --chmod=755 /bin /var/lib/tracecat/sandbox-rootfs/bin
COPY --from=sandbox-rootfs --chmod=755 /sbin /var/lib/tracecat/sandbox-rootfs/sbin
COPY --from=sandbox-rootfs --chmod=755 /etc/passwd /var/lib/tracecat/sandbox-rootfs/etc/passwd
COPY --from=sandbox-rootfs --chmod=755 /etc/group /var/lib/tracecat/sandbox-rootfs/etc/group
COPY --from=sandbox-rootfs --chmod=755 /etc/ssl /var/lib/tracecat/sandbox-rootfs/etc/ssl
COPY --from=sandbox-rootfs --chmod=755 /etc/ca-certificates /var/lib/tracecat/sandbox-rootfs/etc/ca-certificates
RUN install -m 0644 /dev/null /var/lib/tracecat/sandbox-rootfs/etc/resolv.conf && \
    install -m 0644 /dev/null /var/lib/tracecat/sandbox-rootfs/etc/hosts && \
    install -m 0644 /dev/null /var/lib/tracecat/sandbox-rootfs/etc/nsswitch.conf

# Handle lib64 for amd64
RUN if [ -d /var/lib/tracecat/sandbox-rootfs/lib64 ] || [ "$(uname -m)" = "x86_64" ]; then \
        mkdir -p /var/lib/tracecat/sandbox-rootfs/lib64 && \
        cp -a /lib64/. /var/lib/tracecat/sandbox-rootfs/lib64/ 2>/dev/null || true; \
    fi

# Verify native workload launcher is present and host/rootfs Python versions
# and bytecode magic numbers match before downstream stages rely on them.
RUN set -eu; \
    test -x /var/lib/tracecat/sandbox-rootfs/usr/local/bin/tracecat-workload-launcher; \
    host_py="$(/usr/local/bin/python3 -I -c 'import importlib.util, sys; print(sys.version_info[:2], importlib.util.MAGIC_NUMBER.hex())')"; \
    rootfs_py="$(PYTHONHOME=/var/lib/tracecat/sandbox-rootfs/usr/local LD_LIBRARY_PATH=/var/lib/tracecat/sandbox-rootfs/usr/local/lib /var/lib/tracecat/sandbox-rootfs/usr/local/bin/python3 -I -c 'import importlib.util, sys; print(sys.version_info[:2], importlib.util.MAGIC_NUMBER.hex())')"; \
    test "${host_py}" = "${rootfs_py}"

# Create sandbox directories
RUN mkdir -p /var/lib/tracecat/sandbox-rootfs/tmp \
    /var/lib/tracecat/sandbox-rootfs/proc \
    /var/lib/tracecat/sandbox-rootfs/dev \
    /var/lib/tracecat/sandbox-rootfs/work \
    /var/lib/tracecat/sandbox-rootfs/cache \
    /var/lib/tracecat/sandbox-rootfs/packages \
    /var/lib/tracecat/sandbox-rootfs/home/sandbox \
    /var/lib/tracecat/sandbox-rootfs/usr/local/lib/tracecat \
    /var/lib/tracecat/sandbox-cache/packages \
    /var/lib/tracecat/sandbox-cache/uv-cache && \
    chown -R 1000:1000 /var/lib/tracecat/sandbox-rootfs/work \
        /var/lib/tracecat/sandbox-rootfs/cache \
        /var/lib/tracecat/sandbox-rootfs/packages \
        /var/lib/tracecat/sandbox-rootfs/home/sandbox && \
    chmod 1777 /var/lib/tracecat/sandbox-rootfs/tmp

# Create apiuser for the non-root runtime.
RUN groupadd -g 1001 apiuser && useradd -m -u 1001 -g apiuser apiuser && \
    mkdir -p /home/apiuser/.cache/uv /home/apiuser/.cache/s3 /home/apiuser/.cache/tmp /home/apiuser/.local/bin && \
    chown -R apiuser:apiuser /home/apiuser

# Create MCP socket directory for apiuser
RUN mkdir -p /var/run/tracecat && chown 1001:1001 /var/run/tracecat

# Allow the non-root executor process to invoke mount/umount and synchronize
# kernel-confirmed loop nodes when the runtime grants the needed bounding
# capabilities. The fixed-purpose sync helper cannot create arbitrary devices.
COPY --from=nsjail-builder /usr/local/bin/tracecat-loop-device-sync /usr/local/bin/tracecat-loop-device-sync

RUN chmod u-s /usr/bin/mount /usr/bin/umount && \
    setcap cap_sys_admin,cap_dac_override+ep /usr/bin/mount && \
    setcap cap_sys_admin,cap_dac_override+ep /usr/bin/umount && \
    setcap cap_mknod,cap_dac_override,cap_setuid+ep /usr/local/bin/tracecat-loop-device-sync

WORKDIR /app

# ====================
# Stage 4: Fetch workspace-chat copilot skills
# ====================
FROM base AS plugin-skills

ARG TRACECAT_PLUGINS_REF=50bf0ea635f8f8c1b557d8624b5e78bd38d4ae39
ARG TRACECAT_PLUGINS_ARCHIVE_SHA256=cda06c9bb6622d2ecb5a1855d5c3470924dbbf2a5f97326c3790cca8ce54959b

# Pinned to a tracecat-plugins commit on main. Bump both values when the
# vendored skills change so the trusted payload is verified before extraction.
RUN set -eux; \
    mkdir -p /skills /tmp/tracecat-plugins; \
    curl -fsSL \
        "https://github.com/TracecatHQ/tracecat-plugins/archive/${TRACECAT_PLUGINS_REF}.tar.gz" \
        -o /tmp/tracecat-plugins.tar.gz; \
    echo "${TRACECAT_PLUGINS_ARCHIVE_SHA256}  /tmp/tracecat-plugins.tar.gz" \
        | sha256sum -c -; \
    tar -xzf /tmp/tracecat-plugins.tar.gz \
        -C /tmp/tracecat-plugins \
        --strip-components=1; \
    for skill in \
        tracecat-workspace-chat \
        tracecat-automation-best-practices \
        tracecat-slackbot-best-practices; do \
        source="/tmp/tracecat-plugins/plugins/tracecat/skills/${skill}"; \
        test -d "${source}"; \
        test -f "${source}/SKILL.md"; \
        cp -a "${source}" /skills/; \
    done; \
    test "$(find /skills -mindepth 1 -maxdepth 1 -type d | wc -l)" -eq 3; \
    rm -rf /tmp/tracecat-plugins /tmp/tracecat-plugins.tar.gz

# Workspace Chat reads platform guidance from docs built from this same commit.
# Keep source structure so docs.json and MDX imports remain useful navigation.
COPY ./docs /tmp/tracecat-docs

RUN set -eux; \
    docs_source=/tmp/tracecat-docs; \
    docs_target=/skills/tracecat-workspace-chat/references/docs; \
    mkdir -p "${docs_target}"; \
    cd "${docs_source}"; \
    find . -type f \( \
        -name '*.mdx' -o \
        -name 'docs.json' -o \
        -path './automations/core-actions/_examples.yaml' -o \
        -path './automations/core-actions/_manifest.yaml' \
    \) -exec cp --parents '{}' "${docs_target}" \;; \
    source_count="$(find "${docs_source}" -type f \( \
        -name '*.mdx' -o \
        -name 'docs.json' -o \
        -path '*/automations/core-actions/_examples.yaml' -o \
        -path '*/automations/core-actions/_manifest.yaml' \
    \) | wc -l)"; \
    target_count="$(find "${docs_target}" -type f | wc -l)"; \
    test "${source_count}" -gt 0; \
    test "${source_count}" -eq "${target_count}"; \
    test -f "${docs_target}/docs.json"; \
    test -f "${docs_target}/agents/workspace-chat.mdx"; \
    test -f "${docs_target}/automations/workflows.mdx"; \
    test -f "${docs_target}/automations/core-actions/_examples.yaml"; \
    test -f "${docs_target}/automations/core-actions/_manifest.yaml"; \
    test -z "$(find "${docs_target}" -type f \( \
        -iname '*.gif' -o -iname '*.jpeg' -o -iname '*.jpg' -o \
        -iname '*.png' -o -iname '*.svg' -o -iname '*.webp' \
    \) -print -quit)"; \
    rm -rf "${docs_source}"

# ====================
# Stage 5: Prepare development source without bundled docs
# ====================
FROM base AS development-source

COPY . /source/
RUN rm -rf /source/docs

# ====================
# Stage 6: Development app
# ====================
FROM base AS development-app

ENV TMPDIR="/home/apiuser/.cache/tmp" TEMP="/home/apiuser/.cache/tmp" TMP="/home/apiuser/.cache/tmp"

# Set sandbox cache permissions for apiuser
RUN chown -R 1001:1001 /var/lib/tracecat/sandbox-cache && \
    chmod -R 755 /var/lib/tracecat/sandbox-cache

RUN chown apiuser:apiuser /app

# Switch to the non-root user used in production before installing, so /app
# never needs a recursive chown (which would store a second copy of the venv).
USER apiuser

# Install third-party dependencies only, so this layer is reused until uv.lock or
# pyproject.toml change. --frozen because uv cannot validate the lockfile
# without workspace member sources; the sync below runs with --locked.
RUN --mount=type=cache,target=/home/apiuser/.cache/uv,uid=1001,gid=1001 \
    --mount=type=bind,source=uv.lock,target=uv.lock \
    --mount=type=bind,source=pyproject.toml,target=pyproject.toml \
    uv sync --frozen --no-install-workspace --no-dev --group admin --no-editable

COPY --from=development-source --chown=apiuser:apiuser /source/ /app/
COPY --from=plugin-skills --chown=apiuser:apiuser /skills/ /var/lib/tracecat/copilot-skills/
COPY --chown=apiuser:apiuser ./content/builtin /var/lib/tracecat/content-pack
ENV TRACECAT__CONTENT_PACK_DIR=/var/lib/tracecat/content-pack

RUN --mount=type=cache,target=/home/apiuser/.cache/uv,uid=1001,gid=1001 uv sync --locked --no-dev --group admin

ENV PATH="/app/.venv/bin:$PATH"
ENV PYTHONPATH="/home/apiuser/.local"

RUN mkdir -p /home/apiuser/.local/bin && ln -s $(which uv) /home/apiuser/.local/bin/uv

EXPOSE $PORT
# exec makes uvicorn PID 1 so it receives SIGTERM; sh would swallow it.
CMD ["sh", "-c", "exec python3 -m uvicorn tracecat.api.app:app --host $HOST --port $PORT --reload --timeout-graceful-shutdown \"${TRACECAT__API_HTTP_DRAIN_TIMEOUT:-20}\""]

# ====================
# Stage 7: Development registry manifest
# ====================
FROM development-app AS development-registry-manifest

RUN /app/.venv/bin/python -m tracecat.registry.sync.prebuild

# ====================
# Precompile minimal_runner.py with the sandbox rootfs Python
# ====================
# Kept in a separate stage branching off sandbox-rootfs (not inside
# sandbox-rootfs itself) so edits to minimal_runner.py never invalidate base
# or uv sync layers, while compiling with the exact sandbox Python interpreter
# and PEP 552 checked-hash invalidation.
FROM sandbox-rootfs AS minimal-runner-pyc

COPY tracecat/executor/minimal_runner.py /tmp/minimal_runner.py
RUN python3 -c 'import py_compile; py_compile.compile("/tmp/minimal_runner.py", cfile="/tmp/minimal_runner.pyc", dfile="/usr/local/lib/tracecat/minimal_runner.py", doraise=True, invalidation_mode=py_compile.PycInvalidationMode.CHECKED_HASH)' && \
    rm /tmp/minimal_runner.py

# ====================
# Stage 8: Development target
# ====================
FROM development-app AS development

# Carry only the generated builtin registry metadata in dev images too, so local
# cluster startup can update the DB without rediscovering actions on the hot path.
COPY --from=development-registry-manifest --chown=apiuser:apiuser /app/.registry-artifacts /app/.registry-artifacts
COPY --from=minimal-runner-pyc --chmod=644 /tmp/minimal_runner.pyc /var/lib/tracecat/sandbox-rootfs/usr/local/lib/tracecat/minimal_runner.pyc

# ====================
# Stage 9: Test target (development + pytest)
# ====================
FROM development AS test

# Install test dependencies
RUN --mount=type=cache,target=/home/apiuser/.cache/uv,uid=1001,gid=1001 uv sync --frozen --group dev --group admin

CMD ["python", "-m", "pytest"]

# ====================
# Stage 10: Production app
# ====================
FROM base AS production-app

ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy

# Set sandbox cache permissions for apiuser
RUN chown -R 1001:1001 /var/lib/tracecat/sandbox-cache && \
    chmod -R 755 /var/lib/tracecat/sandbox-cache

ENV PYTHONUSERBASE="/home/apiuser/.local"
ENV UV_CACHE_DIR="/home/apiuser/.cache/uv"
ENV PYTHONPATH="/home/apiuser/.local"
ENV PATH="/home/apiuser/.local/bin:/usr/local/bin:/usr/bin:/bin"
ENV TMPDIR="/home/apiuser/.cache/tmp" TEMP="/home/apiuser/.cache/tmp" TMP="/home/apiuser/.cache/tmp"

RUN mkdir -p /app/.scripts && chown -R apiuser:apiuser /app

# Switch to non-root user
USER apiuser

# Install third-party dependencies only, so this layer is reused until uv.lock or
# pyproject.toml change. --frozen because uv cannot validate the lockfile
# without workspace member sources; the final sync below runs with --locked.
RUN --mount=type=cache,target=/home/apiuser/.cache/uv,uid=1001,gid=1001 \
    --mount=type=bind,source=uv.lock,target=uv.lock \
    --mount=type=bind,source=pyproject.toml,target=pyproject.toml \
    uv sync --frozen --no-install-workspace --no-dev --group admin --no-editable

COPY --chown=apiuser:apiuser ./tracecat /app/tracecat
COPY --chown=apiuser:apiuser ./packages /app/packages
COPY --from=plugin-skills --chown=apiuser:apiuser /skills/ /var/lib/tracecat/copilot-skills/
COPY --chown=apiuser:apiuser ./content/builtin /var/lib/tracecat/content-pack
ENV TRACECAT__CONTENT_PACK_DIR=/var/lib/tracecat/content-pack
COPY --chown=apiuser:apiuser ./pyproject.toml ./uv.lock ./.python-version ./README.md ./LICENSE ./alembic.ini /app/
COPY --chown=apiuser:apiuser ./alembic /app/alembic

RUN --mount=type=cache,target=/home/apiuser/.cache/uv,uid=1001,gid=1001 \
    uv sync --locked --no-dev --group admin --no-editable

ENV PATH="/app/.venv/bin:/home/apiuser/.local/bin:/usr/local/bin:/usr/bin:/bin"

RUN ln -sf $(which uv) /home/apiuser/.local/bin/uv

# ====================
# Stage 11: Production registry manifest
# ====================
FROM production-app AS registry-manifest

RUN /app/.venv/bin/python -m tracecat.registry.sync.prebuild

# ====================
# Stage 12: Production target
# ====================
FROM production-app AS production

# Carry only the generated builtin registry metadata in the image so platform
# registry startup can update the DB without rediscovering actions on the hot path.
COPY --from=registry-manifest --chown=apiuser:apiuser /app/.registry-artifacts /app/.registry-artifacts
COPY --from=minimal-runner-pyc --chmod=644 /tmp/minimal_runner.pyc /var/lib/tracecat/sandbox-rootfs/usr/local/lib/tracecat/minimal_runner.pyc

# Prebuild the OpenAPI schema so production API pods serve /openapi.json from disk
# without running FastAPI's in-process schema builder (eliminating permanent RSS
# growth and event-loop stalls on the first hit).
# IMPORTANT: This RUN must stay after the last COPY of application code (and before
# build-metadata ARGs) so /app/openapi.json always matches the code baked into the
# image and only rebuilds when application code changes. Dummy auth env stays inline
# so no placeholder secrets enter the runtime image environment.
RUN --network=none \
    TRACECAT__APP_ENV=production \
    TRACECAT__AUTH_TYPES=basic,oidc \
    OIDC_ISSUER=https://issuer.example.com \
    OIDC_CLIENT_ID=openapi-client \
    OIDC_CLIENT_SECRET=openapi-client-secret \
    USER_AUTH_SECRET=openapi-stub-secret \
    /app/.venv/bin/python -m tracecat.api.openapi_spec /app/openapi.json

# Verification
RUN nsjail --help > /dev/null 2>&1 && echo "nsjail available" && \
    test -x /var/lib/tracecat/sandbox-rootfs/usr/local/bin/tracecat-workload-launcher && \
    /app/.venv/bin/python -c 'import importlib.util, marshal, pathlib, struct; pyc = pathlib.Path("/var/lib/tracecat/sandbox-rootfs/usr/local/lib/tracecat/minimal_runner.pyc").read_bytes(); src = pathlib.Path("/app/tracecat/executor/minimal_runner.py").read_bytes(); assert pyc[:4] == importlib.util.MAGIC_NUMBER; assert struct.unpack("<I", pyc[4:8])[0] & 0b01; assert pyc[8:16] == importlib.util.source_hash(src); marshal.loads(pyc[16:])'

# Build metadata exposed to authenticated callers and platform admins. Declared
# last so a new commit only rebuilds this metadata layer.
ARG TRACECAT__BUILD_VERSION
ARG TRACECAT__BUILD_COMMIT
ARG TRACECAT__BUILD_TIME
ENV TRACECAT__BUILD_VERSION=${TRACECAT__BUILD_VERSION} \
    TRACECAT__BUILD_COMMIT=${TRACECAT__BUILD_COMMIT} \
    TRACECAT__BUILD_TIME=${TRACECAT__BUILD_TIME}

EXPOSE $PORT
# exec makes uvicorn PID 1 so SIGTERM reaches it; sh would swallow it and the
# container would be SIGKILLed without draining. TRACECAT__API_HTTP_DRAIN_TIMEOUT
# bounds the wait for open requests (SSE streams never finish on their own) so
# the lifespan task drain still runs inside the termination grace period. It
# must be a whole number of seconds; uvicorn rejects anything else at startup.
CMD ["sh", "-c", "exec python3 -m uvicorn tracecat.api.app:app --host $HOST --port $PORT --timeout-graceful-shutdown \"${TRACECAT__API_HTTP_DRAIN_TIMEOUT:-20}\""]
