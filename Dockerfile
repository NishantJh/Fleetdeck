# wireproxy: a userspace WireGuard client, for tunnels to machines the dashboard can't reach
# directly (fleetdeck/tunnels.py). Built from source at a pinned commit; the Go module proxy and
# checksum database verify what is fetched. golang.org/x/net is raised to a patched version because
# wireproxy v1.1.3's go.mod still selects one with known High vulnerabilities.
# Base images come from a Docker Hub mirror (Docker Hub rate-limits CI pulls with 429). Override with
# --build-arg BASE_REGISTRY=docker.io/library to pull from Docker Hub directly.
ARG BASE_REGISTRY=mirror.gcr.io/library

FROM --platform=$BUILDPLATFORM ${BASE_REGISTRY}/golang:1.27.5-alpine AS wireproxy
ARG TARGETOS
ARG TARGETARCH
# One layer, cleaned up after the build: source, module and Go caches are not kept in the exported
# build cache, which otherwise uploads gigabytes on every cache miss.
RUN apk add --no-cache git \
 && git init /src \
 && git -C /src remote add origin https://github.com/windtf/wireproxy \
 && git -C /src fetch --depth 1 origin 31a9a34498267d7fb8aeff05aba79d929b15eb39 \
 && git -C /src checkout --detach FETCH_HEAD \
 && cd /src \
 && go get golang.org/x/net@v0.64.0 \
 && go mod tidy \
 && CGO_ENABLED=0 GOOS=$TARGETOS GOARCH=$TARGETARCH go build -trimpath -ldflags="-s -w" -o /out/wireproxy ./cmd/wireproxy \
 && rm -rf /src /go/pkg/mod /root/.cache/go-build

# Trivy: scans Docker images for vulnerabilities when security.scan_images is on (fleetdeck/vulnscan.py). It runs
# here in the dashboard's container, never on a machine. Built from source at the v0.77.0 commit with a patched
# Go toolchain and golang.org/x/net: the published 0.77.0 binary is built with Go 1.27.4 and x/net 0.62.0, which
# have High vulnerabilities. 0.77.0 is not one of the versions hit by the March 2026 supply-chain compromise
# (GHSA-69fq-xp46-6x23: 0.69.4 to 0.69.6). Drop this build stage once a newer release ships the fixes.
FROM --platform=$BUILDPLATFORM ${BASE_REGISTRY}/golang:1.27.5-alpine AS trivy
ARG TARGETOS
ARG TARGETARCH
# One layer, cleaned up after the build: source, module and Go caches are not kept in the exported
# build cache, which otherwise uploads gigabytes on every cache miss.
RUN apk add --no-cache git \
 && git init /src \
 && git -C /src remote add origin https://github.com/aquasecurity/trivy \
 && git -C /src fetch --depth 1 origin 4443afacf0ed5869ea54462418ba06d9aaecdc0d \
 && git -C /src checkout --detach FETCH_HEAD \
 && cd /src \
 && go get golang.org/x/net@v0.64.0 \
 && go mod tidy \
 && CGO_ENABLED=0 GOOS=$TARGETOS GOARCH=$TARGETARCH go build -trimpath -ldflags="-s -w" -o /out/trivy ./cmd/trivy \
 && rm -rf /src /go/pkg/mod /root/.cache/go-build

FROM ${BASE_REGISTRY}/python:3.12-slim
# Release version shown in the dashboard and recorded by self-update. The Image workflow passes the tag
# (e.g. 2.7.2) or a dev version for main builds; a local build falls back to the package metadata.
ARG FLEETDECK_VERSION=dev
ENV FLEETDECK_VERSION=${FLEETDECK_VERSION}
COPY --from=wireproxy /out/wireproxy /usr/local/bin/wireproxy
COPY --from=trivy /out/trivy /usr/local/bin/trivy
# age: encrypts host config backups saved on the dashboard (backup_age_recipient).
RUN apt-get update && apt-get install -y --no-install-recommends age \
 && rm -rf /var/lib/apt/lists/*
WORKDIR /app
# Exact, hash-checked dependencies (regenerate with the command at the top of requirements.txt).
COPY requirements.txt ./
RUN pip install --no-cache-dir --require-hashes -r requirements.txt
COPY pyproject.toml ./
COPY fleetdeck ./fleetdeck
RUN pip install --no-cache-dir --no-deps . \
 && groupadd --system --gid 10001 homelab \
 && useradd --system --uid 10001 --gid 10001 --no-create-home --shell /usr/sbin/nologin homelab \
 && mkdir /data && chown 10001:10001 /data
# Everything the app keeps (config.yaml, its SSH key, known_hosts, certificates, history) is in
# /data, written by the setup page. The process starts as root only to run as the owner of /data
# (uid 10001 if root owns it; PUID/PGID to choose), then switches to that user with no
# capabilities left. No chown is ever needed on the host.
ENV FLEETDECK_DATA=/data FLEETDECK_CONFIG=/data/config.yaml FLEETDECK_STATE=/data/state.db PORT=8080
VOLUME /data
EXPOSE 8080
CMD ["python", "-m", "fleetdeck"]
