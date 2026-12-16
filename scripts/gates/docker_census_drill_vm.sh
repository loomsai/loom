#!/usr/bin/env bash
# Boot a disposable Ubuntu virtual machine and run scripts/gates/docker_census_drill.py
# in it. The drill runs a container as root in the Docker host's PID namespace without
# AppArmor; here that host is the guest. It boots twice from one overlay:
#
# 1. prepare, with user-mode networking and nothing from this checkout: cloud-init
#    installs Docker and pulls the ClickHouse release, then the guest powers off;
# 2. drill, with no network device at all: only then does the guest get this
#    checkout's files and the built image, on a read-only disk.
#
# The image under test never runs where it could reach the network, the runner's
# services included. No Actions token, runner environment, shared folder or Docker
# socket reaches the guest; the runner reads only its serial console.
#
#   scripts/gates/docker_census_drill_vm.sh IMAGE CLICKHOUSE_IMAGE WORKDIR
#
# Needs /dev/kvm, qemu-system-x86, qemu-utils, cloud-image-utils and gpgv.
set -euo pipefail

image=$1
clickhouse_image=$2
work=$3
release=https://cloud-images.ubuntu.com/noble/current
cloud=noble-server-cloudimg-amd64.img
mkdir -p "$work/data" "$work/base"

# The cloud image, checked against Ubuntu's signed checksums.
(
  cd "$work/base"
  for name in SHA256SUMS SHA256SUMS.gpg "$cloud"; do
    curl --fail --silent --show-error --location --proto '=https' --tlsv1.2 \
      --retry 3 --retry-all-errors --connect-timeout 10 --max-time 600 \
      "$release/$name" --output "$name"
  done
  gpgv --keyring /usr/share/keyrings/ubuntu-cloudimage-keyring.gpg SHA256SUMS.gpg SHA256SUMS
  grep -E " \*?$cloud\$" SHA256SUMS | sha256sum --check --strict
)
qemu-img create -q -f qcow2 -b "$work/base/$cloud" -F qcow2 "$work/root.qcow2" 40G

# boot NAME LOG TIMEOUT QEMU_ARGS...: each boot is a new cloud-init instance, so each
# runs its own commands once, then powers off.
boot() {
  local name=$1 log=$2 limit=$3
  shift 3
  printf 'instance-id: census-%s\n' "$name" >"$work/meta-$name"
  cloud-localds "$work/seed-$name.img" "$work/user-$name" "$work/meta-$name"
  timeout "$limit" qemu-system-x86_64 -enable-kvm -cpu host -smp "$(nproc)" -m 8G \
    -drive "file=$work/root.qcow2,if=virtio" \
    -drive "file=$work/seed-$name.img,if=virtio,format=raw" \
    "$@" -display none -serial "file:$log" -no-reboot || true
}

# The guest wrote these logs: print them with workflow commands off, under a token it
# could not have seen.
show() {
  local token
  token=$(od -An -N16 -tx1 /dev/urandom | tr -d ' \n')
  echo "::stop-commands::$token"
  tail -n 200 "$1"
  echo "::$token::"
}

# The serial console's login prompt can hang up the port under a long-running
# writer, so each command logs to a file and copies it to the port when it ends.
cat >"$work/user-prepare" <<EOF
#cloud-config
package_update: true
packages: [docker.io, docker-compose-v2, python3, curl]
runcmd:
  - systemctl enable --now docker.socket docker.service
  - sh -c 'until docker info > /dev/null 2>&1; do sleep 2; done; docker pull "$clickhouse_image" > /var/log/census-prepare.log 2>&1; rc=\$?; cat /var/log/census-prepare.log > /dev/ttyS0; echo "CENSUS-PREPARE-EXIT=\$rc" > /dev/ttyS0'
  - poweroff
EOF
boot prepare "$work/prepare.log" 25m -nic user,model=virtio-net-pci
show "$work/prepare.log"
grep -q '^CENSUS-PREPARE-EXIT=0' "$work/prepare.log"

# The data disk: the committed tree and the image under test.
git archive --format=tar HEAD >"$work/data/src.tar"
docker save "$image" >"$work/data/image.tar"
cat >"$work/data/drill.sh" <<EOF
#!/bin/sh
set -eu
tries=0
until docker info > /dev/null 2>&1; do
  tries=\$((tries + 1))
  [ "\$tries" -le 60 ] || { echo "dockerd did not start"; exit 1; }
  sleep 2
done
mkdir /drill-src
tar -xf /drill/src.tar -C /drill-src
docker load -i /drill/image.tar
cd /drill-src
LOOM_CENSUS_DRILL_GUEST=1 python3 scripts/gates/docker_census_drill.py \
  --image '$image' --clickhouse-image '$clickhouse_image'
EOF
size=$(($(du -sm "$work/data" | cut -f1) + 1024))
truncate -s "${size}M" "$work/data.img"
mkfs.ext4 -q -L drill -d "$work/data" "$work/data.img"
# The disk holds its own copy; a hosted runner has no room for two.
rm -rf "$work/data"

cat >"$work/user-drill" <<'EOF'
#cloud-config
runcmd:
  - mkdir -p /drill && mount -o ro LABEL=drill /drill
  - sh -c 'sh /drill/drill.sh > /var/log/census-drill.log 2>&1; rc=$?; cat /var/log/census-drill.log > /dev/ttyS0; echo "CENSUS-DRILL-EXIT=$rc" > /dev/ttyS0'
  - poweroff
EOF
boot drill "$work/serial.log" 40m -nic none \
  -drive "file=$work/data.img,if=virtio,format=raw,readonly=on"
show "$work/serial.log"
grep -q '^CENSUS-DRILL-EXIT=0' "$work/serial.log"
grep -q '^PASS census drill' "$work/serial.log"
