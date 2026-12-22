#!/usr/bin/env bash
# Cross-compile the gateway and restart it on the Pi.
# The same binary also runs on a laptop: cargo build -p materialize-gateway
set -euo pipefail

target="${TARGET:-aarch64-unknown-linux-gnu}"
host="${PI_HOST:?set PI_HOST}"
user="${PI_USER:-pi}"
remote="${PI_PATH:-/usr/local/bin/materialize-gateway}"
root="$(cd "$(dirname "$0")/.." && pwd)"

cd "$root"
cargo zigbuild --release --locked -p materialize-gateway --target "$target"
bin="target/${target}/release/materialize-gateway"
scp "$bin" "${user}@${host}:${remote}.new"
ssh "${user}@${host}" "sudo install -m 755 ${remote}.new ${remote} && sudo systemctl restart materialize-gateway"
echo "restarted materialize-gateway on ${host}"
