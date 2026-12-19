#!/usr/bin/env bash
# Runs as root on a fresh Ubuntu 24.04 builder. Never join Headscale here.
set -euo pipefail
# Ubuntu 24.04.5+ google-guest-agent logs startup-script output to journald only;
# mirror stdout/stderr to ttyS0 so build-image.sh sees CI_IMAGE_BAKE_* sentinels.
[ -w /dev/ttyS0 ] && exec > >(tee /dev/ttyS0) 2>&1
trap 'echo CI_IMAGE_BAKE_FAILED >&2' ERR
export DEBIAN_FRONTEND=noninteractive
apt-get update -y
apt-get install -y ca-certificates curl gnupg
install -m 0755 -d /etc/apt/keyrings
curl --retry 3 -fsSL https://download.docker.com/linux/ubuntu/gpg -o /etc/apt/keyrings/docker.asc
chmod a+r /etc/apt/keyrings/docker.asc
source /etc/os-release
echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.asc] https://download.docker.com/linux/ubuntu ${VERSION_CODENAME} stable" > /etc/apt/sources.list.d/docker.list
# Pin Tailscale to match woodpecker-tailscale (1.106.4) so tailnet protocol stays aligned.
curl --retry 3 -fsSL "https://pkgs.tailscale.com/stable/ubuntu/${VERSION_CODENAME}.noarmor.gpg" -o /usr/share/keyrings/tailscale-archive-keyring.gpg
curl --retry 3 -fsSL "https://pkgs.tailscale.com/stable/ubuntu/${VERSION_CODENAME}.tailscale-keyring.list" -o /etc/apt/sources.list.d/tailscale.list
apt-get update -y
apt-get install -y docker-ce docker-ce-cli containerd.io tailscale=1.106.4
systemctl enable --now docker tailscaled
IMAGES=(
  woodpeckerci/woodpecker-agent:v3
  ghcr.io/astral-sh/uv:python3.12-bookworm-slim
  ghcr.io/astral-sh/uv:python3.12-bookworm-slim@sha256:e5b65587bce7de595f299855d7385fe7fca39b8a74baa261ba1b7147afa78e58
  node:24-bookworm-slim
  eclipse-temurin:21-jre
  mcr.microsoft.com/playwright:v1.63.0-noble
)
for img in "${IMAGES[@]}"; do
  docker pull "$img"
done
docker image inspect "${IMAGES[@]}" --format '{{json .RepoDigests}}'
# Pre-bake read-only CI tool binaries/JARs into /opt/ci-cache (mounted :ro into steps)
# and writable per-VM package cache dirs under /var/cache/ci.
install -d -m 0755 /opt/ci-cache/bin /opt/ci-cache/npm-global /opt/ci-cache/tla
install -d -m 0777 /var/cache/ci/uv /var/cache/ci/pnpm
uv_cid=$(docker create ghcr.io/astral-sh/uv:python3.12-bookworm-slim)
docker cp "${uv_cid}:/usr/local/bin/uv" /opt/ci-cache/bin/uv
docker cp "${uv_cid}:/usr/local/bin/uvx" /opt/ci-cache/bin/uvx
docker rm "$uv_cid" >/dev/null
chmod 0755 /opt/ci-cache/bin/uv /opt/ci-cache/bin/uvx
curl --retry 3 -fsSL -o /opt/ci-cache/bin/bombadil \
  "https://github.com/antithesishq/bombadil/releases/download/v0.8.0/bombadil-x86_64-linux"
echo "d9d1d2832cb23c874744a4f20526d2064ce8571c31f8ecd01ddf8e1c44da4814  /opt/ci-cache/bin/bombadil" | sha256sum -c -
chmod 0755 /opt/ci-cache/bin/bombadil
docker run --rm -v /opt/ci-cache/npm-global:/opt/ci-cache/npm-global node:24-bookworm-slim \
  npm install --global --prefix /opt/ci-cache/npm-global pnpm@12.15.0
curl --retry 3 -fsSL -o /opt/ci-cache/tla/tla2tools-v1.7.4.jar \
  "https://github.com/tlaplus/tlaplus/releases/download/v1.7.4/tla2tools.jar"
echo "936a262061c914694dfd669a543be24573c45d5aa0ff20a8b96b23d01e050e88  /opt/ci-cache/tla/tla2tools-v1.7.4.jar" | sha256sum -c -
docker run --rm -v /opt/ci-cache:/opt/ci-cache:ro mcr.microsoft.com/playwright:v1.63.0-noble bash -euo pipefail -c \
  '/opt/ci-cache/bin/uv --version && /opt/ci-cache/npm-global/bin/pnpm --version && /opt/ci-cache/bin/bombadil --version'
df -h /
systemctl is-enabled docker tailscaled
# Workers must match the Tailscale version of the Woodpecker tailnet endpoint.
echo "CI_IMAGE_TAILSCALE_VERSION=$(tailscale version | head -n 1)"
test -z "$(docker ps -aq)"
# Preserve Docker's layer cache, remove per-machine identity and build logs.
systemctl stop tailscaled docker docker.socket containerd
rm -rf /var/lib/tailscale/*
apt-get clean
rm -rf /var/lib/apt/lists/*
rm -f /etc/ssh/ssh_host_*
cloud-init clean --logs --machine-id
sync
echo CI_IMAGE_BAKE_SUCCESS
