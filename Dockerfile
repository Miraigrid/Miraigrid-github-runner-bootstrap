# Build once, then pull the versioned result onto runner hosts.
ARG NODE_IMAGE=node:20.19.5-bookworm-slim
ARG GO_IMAGE=golang:1.23.12-bookworm
ARG COMPOSER_IMAGE=composer:2.8.12
ARG DOCKER_CLI_IMAGE=docker:28.4.0-cli
FROM ${NODE_IMAGE} AS node
FROM ${GO_IMAGE} AS go
FROM ${COMPOSER_IMAGE} AS composer
FROM ${DOCKER_CLI_IMAGE} AS docker-cli
FROM ghcr.io/actions/actions-runner:2.338.2

USER root
ARG NODE_VERSION=20.19.5
ARG GO_VERSION=1.23.12
ARG PNPM_VERSION=10.15.1
ARG PLAYWRIGHT_VERSION=1.55.0
ARG TARGETARCH
ENV DEBIAN_FRONTEND=noninteractive \
    COREPACK_HOME=/opt/miraigrid/corepack \
    PLAYWRIGHT_SKIP_BROWSER_GC=1
COPY --from=node /usr/local/ /usr/local/
COPY --from=go /usr/local/go/ /usr/local/go/
COPY --from=composer /usr/bin/composer /usr/local/bin/composer
COPY --from=docker-cli /usr/local/libexec/docker/cli-plugins/docker-compose /usr/local/lib/docker/cli-plugins/docker-compose
RUN apt-get update && apt-get install -y --no-install-recommends \
      python3 rsync procps util-linux ca-certificates git curl jq unzip zip \
      php8.3-cli php8.3-bcmath php8.3-curl php8.3-gd php8.3-mbstring \
      php8.3-mysql php8.3-sqlite3 php8.3-xml php8.3-zip php8.3-intl libsodium23 \
    && ln -s /usr/local/go/bin/go /usr/local/bin/go \
    && ln -s /usr/local/go/bin/gofmt /usr/local/bin/gofmt \
    && rm -f /usr/local/bin/yarn /usr/local/bin/yarnpkg \
    && corepack enable && corepack prepare pnpm@${PNPM_VERSION} --activate \
    && mkdir -p /opt/miraigrid/playwright-package /opt/miraigrid/browser-seed /opt/hostedtoolcache \
    && npm install --prefix /opt/miraigrid/playwright-package --no-audit --no-fund playwright@${PLAYWRIGHT_VERSION} \
    && PLAYWRIGHT_BROWSERS_PATH=/opt/miraigrid/browser-seed \
       /opt/miraigrid/playwright-package/node_modules/.bin/playwright install --with-deps chromium \
    && php -r 'foreach (["intl", "pdo_mysql", "pdo_sqlite", "sqlite3"] as $extension) { if (!extension_loaded($extension)) exit(1); } $db = new PDO("sqlite::memory:"); if ($db->query("SELECT 1")->fetchColumn() != 1) exit(1);' \
    && test "$(node -v)" = "v${NODE_VERSION}" && go version | grep -F "go${GO_VERSION} " \
    && toolarch="${TARGETARCH}" && if [ "$toolarch" = amd64 ]; then toolarch=x64; fi \
    && mkdir -p /opt/hostedtoolcache/node/${NODE_VERSION}/${toolarch} /opt/hostedtoolcache/go/${GO_VERSION}/${toolarch} \
    && ln -s /usr/local/bin /opt/hostedtoolcache/node/${NODE_VERSION}/${toolarch}/bin \
    && ln -s /usr/local/lib /opt/hostedtoolcache/node/${NODE_VERSION}/${toolarch}/lib \
    && cp -as /usr/local/go/. /opt/hostedtoolcache/go/${GO_VERSION}/${toolarch}/ \
    && touch /opt/hostedtoolcache/node/${NODE_VERSION}/${toolarch}.complete /opt/hostedtoolcache/go/${GO_VERSION}/${toolarch}.complete \
    && printf '{"node":"%s","go":"%s","pnpm":"%s","playwright":"%s"}\n' \
       "${NODE_VERSION}" "${GO_VERSION}" "${PNPM_VERSION}" "${PLAYWRIGHT_VERSION}" > /opt/miraigrid/runtime.json \
    && chown -R runner:docker /opt/hostedtoolcache /opt/miraigrid/corepack \
    && apt-get clean && rm -rf /var/lib/apt/lists/* /root/.npm /tmp/*
COPY runtime/ /opt/miraigrid/runtime/
RUN chmod 0755 /opt/miraigrid/runtime/*.sh /opt/miraigrid/runtime/*.py \
    && mkdir -p /cache && chown runner:docker /cache
ENV RUNNER_TOOL_CACHE=/cache/tools \
    AGENT_TOOLSDIRECTORY=/cache/tools \
    npm_config_cache=/cache/npm \
    npm_config_store_dir=/cache/pnpm-store \
    COMPOSER_CACHE_DIR=/cache/composer \
    GOCACHE=/cache/go-build \
    GOMODCACHE=/cache/go-mod \
    XDG_CACHE_HOME=/cache/xdg \
    PLAYWRIGHT_BROWSERS_PATH=/cache/playwright
ENV TMPDIR=/cache/tmp
USER runner
ENTRYPOINT ["/opt/miraigrid/runtime/entrypoint.sh"]
