#!/bin/bash
# usage: vm.sh <155|163|hwe> <nvme|sata> <percent full> <plain|kill> <minutes>
set -euo pipefail
kernel=$1 disk=$2 full=$3 mode=$4 minutes=$5
mkdir -p out; out=$PWD/out src=$PWD
trap 'sudo tail -c 1500 "$out/serial.log" || true; sudo chmod a+r "$out"/* || true' EXIT
sudo rm -rf /usr/share/dotnet /usr/local/lib/android /opt/ghc
sudo apt-get -qq update; sudo apt-get -qq install -y qemu-system-x86 qemu-utils cloud-image-utils >/dev/null
work=$(mktemp -d); cd "$work"
curl -fsSLo base.img https://cloud-images.ubuntu.com/noble/current/noble-server-cloudimg-amd64.img
qemu-img create -q -f qcow2 -b base.img -F qcow2 root.qcow2 40G
truncate -s 60G data.raw
df -h . | tail -1
ssh-keygen -q -t ed25519 -N '' -f key
printf '#cloud-config\ndisable_root: false\nssh_authorized_keys: ["%s"]\n' "$(cat key.pub)" > user-data
cloud-localds seed.iso user-data
if [ "$disk" = nvme ]; then dev=(-device nvme,serial=data,drive=d); else dev=(-device ich9-ahci,id=ahci -device ide-hd,bus=ahci.0,drive=d,serial=data,rotation_rate=1); fi
sudo qemu-system-x86_64 -enable-kvm -cpu host -smp "$(nproc)" -m 8G -display none -serial "file:$out/serial.log" -daemonize -pidfile qemu.pid \
  -netdev user,id=net,hostfwd=tcp:127.0.0.1:2222-:22 -device virtio-net-pci,netdev=net \
  -drive file=root.qcow2,if=none,id=r -device virtio-blk-pci,drive=r,bootindex=0 -drive file=seed.iso,if=virtio,format=raw,readonly=on \
  -drive file=data.raw,format=raw,if=none,id=d,cache=none,aio=native "${dev[@]}"
o=(-i key -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null -o LogLevel=ERROR -o ConnectTimeout=5 -o ServerAliveInterval=15 -o ServerAliveCountMax=20)
vm() { timeout "${T:-1800}" ssh "${o[@]}" -p 2222 root@127.0.0.1 "$@"; }
up() { for _ in $(seq 150); do T=10 vm true 2>/dev/null && return; sleep 2; done; echo "VM does not answer"; exit 1; }
up; vm cloud-init status --wait >/dev/null || true
vm 'cat > /root/guest.sh' < "$src/guest.sh"
vm "bash /root/guest.sh install $kernel"
vm reboot || true; sleep 10; up; vm uname -r
vm "bash /root/guest.sh setup $full $mode"
code=0; T=$(( minutes * 60 + 1500 )) vm "bash /root/guest.sh load $mode $minutes" 2>&1 | tee "$out/load.log" || code=${PIPESTATUS[0]}
echo "== load ended with code $code"; [ "$code" = 0 ] || exit "$code"
vm reboot || true; sleep 15; up
vm "bash /root/guest.sh check"
