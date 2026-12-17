FROM debian:trixie-slim AS image-tools
RUN apt-get update && apt-get install -y --no-install-recommends erofs-utils ca-certificates && rm -rf /var/lib/apt/lists/*
COPY --from=distro /debian.erofs /tmp/debian.erofs
RUN fsck.erofs --extract=/rootfs /tmp/debian.erofs

FROM node:26-bookworm-slim AS node
FROM ghcr.io/astral-sh/uv:0.13.5 AS uv
FROM scratch AS guest
COPY --from=image-tools /rootfs/ /
COPY --from=uv /uv /usr/local/bin/uv
COPY --from=node /usr/local/bin/node /usr/local/bin/node
COPY --from=node /usr/local/lib/node_modules/npm /usr/local/lib/node_modules/npm
COPY docs/vm/archivebox-proxy-ca.crt /usr/local/share/ca-certificates/archivebox-proxy.crt
RUN update-ca-certificates
RUN ln -s ../lib/node_modules/npm/bin/npm-cli.js /usr/local/bin/npm \
    && ln -s ../lib/node_modules/npm/bin/npx-cli.js /usr/local/bin/npx
# Build on native arm64 once. Visitors read the compressed filesystem lazily;
# installing toolchains during page load would make the homepage unusably slow.
ENV DEBIAN_FRONTEND=noninteractive UV_PYTHON_DOWNLOADS=never
RUN apt-get update && apt-get install -y --no-install-recommends \
    python3 python3-venv python3-dev cargo rustc golang-go ruby-full nix-bin \
    git curl wget unzip xz-utils build-essential pkg-config docker.io docker-cli crun \
    && apt-get clean && rm -rf /var/lib/apt/lists/*
ENV PATH=/opt/venv/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin
ENV COREPACK_HOME=/usr/local/share/corepack
RUN export NODE_EXTRA_CA_CERTS=/etc/ssl/certs/ca-certificates.crt NODE_USE_ENV_PROXY=1 \
    && npm install -g pnpm corepack bun deno @puppeteer/browsers playwright \
    && corepack enable yarn && corepack prepare yarn@stable --activate \
    && corepack prepare pnpm@latest --activate \
    && chown -R user:user /usr/local/share/corepack \
    && npm cache clean --force
RUN git clone --depth=1 https://github.com/Homebrew/brew /home/linuxbrew/.linuxbrew/Homebrew \
    && mkdir -p /home/linuxbrew/.linuxbrew/bin \
    && ln -s ../Homebrew/bin/brew /home/linuxbrew/.linuxbrew/bin/brew \
    && chown -R user:user /home/linuxbrew
ENV HOMEBREW_NO_AUTO_UPDATE=1 HOMEBREW_NO_ANALYTICS=1
RUN sudo -u user env HOMEBREW_NO_AUTO_UPDATE=1 HOMEBREW_NO_ANALYTICS=1 /home/linuxbrew/.linuxbrew/bin/brew config

# Package-manager layers do not depend on abxpkg source. Keep them ahead of
# COPY so ordinary code changes do not reinstall npm tools or clone Homebrew.
COPY pyproject.toml hatch_build.py README.md LICENSE /opt/abxpkg/
COPY abxpkg /opt/abxpkg/abxpkg
RUN uv venv /opt/venv && uv pip install --system-certs --python /opt/venv/bin/python '/opt/abxpkg[all]' pip \
    && rm -rf /root/.cache /opt/abxpkg
# Login shells need the same tools as the build shell. Nix's single-user store
# avoids depending on a host service manager inside the browser guest.
RUN printf '%s\n' 'export PATH="/opt/venv/bin:/home/linuxbrew/.linuxbrew/bin:/usr/local/bin:$PATH"' \
    'export COREPACK_HOME=/usr/local/share/corepack' \
    'export SSL_CERT_FILE=/etc/ssl/certs/ca-certificates.crt REQUESTS_CA_BUNDLE=/etc/ssl/certs/ca-certificates.crt NODE_EXTRA_CA_CERTS=/etc/ssl/certs/ca-certificates.crt UV_SYSTEM_CERTS=true' \
    'export HOMEBREW_NO_AUTO_UPDATE=1 HOMEBREW_NO_ANALYTICS=1' > /etc/profile.d/abxpkg.sh \
    && mkdir -p /nix/store /nix/var/nix /etc/nix \
    && chown -R user:user /nix \
    && printf '%s\n' 'sandbox = false' 'experimental-features = nix-command flakes' > /etc/nix/nix.conf \
    && update-rc.d docker disable \
    && abxpkg --help \
    && uv cache clean

# The guest user cannot write bytecode into root-owned site-packages. Import
# abxpkg's providers at build time so each fresh CLI process can read their
# bytecode instead of recompiling source under emulation. Limit this to actual
# imports: compiling every installed package adds substantial image/build cost.
RUN /opt/venv/bin/python -c 'import abxpkg; assert len(abxpkg.ALL_PROVIDERS) > 0'

# pnpm's launcher fetches its native executable on first use. Do that as the
# guest user while the image is built, so the browser receives the full tool.
RUN sudo -u user env COREPACK_HOME=/usr/local/share/corepack pnpm --version \
    && sudo -u user env COREPACK_HOME=/usr/local/share/corepack yarn --version

FROM image-tools AS image
RUN rm -rf /rootfs
COPY --from=guest / /rootfs/
# Unkernel's flat vmalloc cannot decompress LZ4 EROFS pages. Its distro builder
# uses Zstandard with 128 KiB clusters and fragments for the same reason.
RUN mkdir -p /output && mkfs.erofs --quiet -zzstd,6 -C131072 -Efragments -L kwroot /output/abxpkg.erofs /rootfs
FROM scratch AS export
COPY --from=image /output/ /
