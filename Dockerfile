# modelhub-archiver image.
# Python 3.11 runs the service; modelhub-cli runs as a subprocess and its bridge needs Node 20+.
ARG NODE_IMAGE=node:20-bookworm-slim
ARG PYTHON_IMAGE=python:3.11-slim-bookworm
# modelhub-cli at the commit the goal pins.
ARG MODELHUB_CLI_REF=52fa7147737b82518e279953b16fff5dee46dcd4

FROM ${NODE_IMAGE} AS node

FROM ${PYTHON_IMAGE}
ARG MODELHUB_CLI_REF

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

# Node for the CLI bridge. The binary is self-contained apart from the C runtime libraries.
COPY --from=node /usr/local/bin/node /usr/local/bin/node

# Install modelhub-cli at the pinned commit, then drop git again.
RUN apt-get update \
 && apt-get install -y --no-install-recommends git ca-certificates \
 && pip install "git+https://github.com/khaed1/claude@${MODELHUB_CLI_REF}#subdirectory=modelhub-cli" \
 && apt-get purge -y --auto-remove git \
 && rm -rf /var/lib/apt/lists/* \
 && node --version

WORKDIR /opt/modelhub-archiver
COPY pyproject.toml ./
COPY src ./src
RUN pip install .

# Unprivileged runtime user. State lives under /var/lib/modelhub-archiver; config is mounted at /etc.
RUN groupadd --system --gid 10001 archiver \
 && useradd --system --uid 10001 --gid archiver --no-create-home --shell /usr/sbin/nologin archiver \
 && mkdir -p /var/lib/modelhub-archiver /etc/modelhub-archiver \
 && chown -R archiver:archiver /var/lib/modelhub-archiver

USER archiver
WORKDIR /var/lib/modelhub-archiver

ENTRYPOINT ["modelhub-archiver"]
CMD ["--config", "/etc/modelhub-archiver/archiver.toml", "run"]
