#!/bin/bash
# Same layers as a node with an image file: ext4 > image file > loop (direct I/O) > XFS > Docker > volume file > loop > XFS
set -uo pipefail
D=/var/lib/docker V=/vol H=/host
data() { readlink -f /dev/disk/by-id/*data* | grep -v p[0-9] | head -1; }
dio() { losetup --direct-io=on "$(findmnt -no SOURCE $D)"; }
case $1 in
install)
  set -e; export DEBIAN_FRONTEND=noninteractive
  apt-get -qq update; apt-get -qq install -y fio stress-ng xfsprogs >/dev/null
  curl -fsSL https://get.docker.com | sh >/dev/null 2>&1
  case $2 in
    hwe) apt-get -qq install -y linux-generic-hwe-24.04 >/dev/null;;
    *) apt-get -qq install -y "linux-image-6.8.0-$2-generic" "linux-modules-extra-6.8.0-$2-generic" >/dev/null;;
  esac
  for i in python:3.12 alpine; do docker pull -q $i; done
  docker save python:3.12 -o /root/big.tar; docker save alpine -o /root/alpine.tar
  systemctl disable -q --now docker docker.socket containerd; rm -rf $D/*;;
setup)
  set -e; dev=$(data); echo "data disk $dev $(cat /sys/block/"${dev##*/}"/queue/scheduler) wbt $(cat /sys/block/"${dev##*/}"/queue/wbt_lat_usec)"
  # kill mode: a small journal, so that many more kills meet a page the journal waits for
  [ "$3" = kill ] && mkfs.ext4 -qF -J size=8 "$dev" || mkfs.ext4 -qF "$dev"; mkdir -p $H $V
  echo "$dev $H ext4 defaults,nofail 0 2" >> /etc/fstab; mount $H
  fallocate -l 28G $H/docker.img; chmod 600 $H/docker.img; mkfs.xfs -q -f -K $H/docker.img
  echo "$H/docker.img $D xfs loop,pquota,noatime,nofail,x-systemd.requires-mounts-for=$H 0 0" >> /etc/fstab
  systemctl daemon-reload; mount $D; dio
  echo '{"storage-driver":"overlay2","features":{"containerd-snapshotter":false}}' > /etc/docker/daemon.json
  fallocate -l 6G $D/vol.img
  l=$(losetup --direct-io=on --sector-size 4096 --nooverlap -f --show $D/vol.img); mkfs.xfs -q -f -K "$l"; mount "$l" $V
  systemctl enable -q --now containerd docker; docker load -qi /root/alpine.tar
  # room for the load: 3.5 GB inside the image file stays free at 90 %
  for m in $H $D; do read -r size used < <(df -BM --output=size,used $m | tail -1 | tr -d M); add=$(( size * $2 / 100 - used )); [ $add -le 0 ] || fallocate -l ${add}M $m/fill; done
  losetup -O NAME,DIO,LOG-SEC,BACK-FILE; df -h $H $D $V;;
load)
  mode=$2 end=$(( $(date +%s) + $3 * 60 )); dev=$(data); R=/run/t; mkdir -p $R
  sysctl -q kernel.hung_task_timeout_secs=120 kernel.hung_task_warnings=50 kernel.sysrq=1; dmesg -n 7
  probe() { while :; do "${@:2}" >/dev/null 2>&1 && date +%s > $R/$1.n && mv $R/$1.n $R/$1; sleep 3; done; }
  w() { dd if=/dev/zero of=$1/probe bs=64k count=4 conv=fsync,notrunc; }
  loop() { while :; do "${@:2}" >/dev/null 2>>$R/err.$1; echo >> $R/count.$1; done; }
  images() { docker load -qi /root/big.tar && docker rmi -f python:3.12; }
  big() { docker run --rm --storage-opt size=1g alpine sh -c 'dd if=/dev/zero of=/f bs=1M count=500 conv=fsync'; }
  small() { docker rm -f "$(docker create --storage-opt size=1g alpine true)"; }
  vol() { fio --name=v --directory=$V --size=2g --rw=randrw --bs=16k --fsync=16 --numjobs=2 --time_based --runtime=120 --direct=$((RANDOM % 2)); }
  journal() { fio --name=j --directory=$H --size=64m --rw=write --bs=4k --fsync=1 --numjobs=3 --time_based --runtime=60; rm -f $H/j.*; }
  maps() { fio --name=m --filename=$V/v.0.0 --size=1g --ioengine=mmap --rw=randread --numjobs=2 --time_based --runtime=60; }
  mem() { stress-ng --vm 2 --vm-bytes 60% --vm-method write64 --timeout 60; sleep 10; }
  meta() { timeout -s KILL 0.0$((RANDOM % 9 + 1)) dumpe2fs "$dev"; blkid -p "$dev"; sleep 1; }
  syncs() { sync; sleep 20; }
  # kill mode: page faults on the journal's own disk blocks, killed while they wait for the page
  jr=$(debugfs -R 'stat <8>' "$dev" 2>/dev/null | grep -oP '\(\d+-\d+\):\K\d+-\d+' | head -1)
  faults() {
    timeout -s KILL 0.$((RANDOM % 6 + 1)) python3 - "$dev" "${jr%-*}" "${jr#*-}" <<'P'
import mmap,os,random,sys,threading
a,b=int(sys.argv[2])*4096,(int(sys.argv[3])+1)*4096
f=os.open(sys.argv[1],os.O_RDONLY); m=mmap.mmap(f,b-a,mmap.MAP_SHARED,mmap.PROT_READ,offset=a)
def r():
    while 1:
        o=random.randrange(0,b-a,4096); m[o]; m.madvise(mmap.MADV_DONTNEED,o,4096)
        os.posix_fadvise(f,a+o,4096,os.POSIX_FADV_DONTNEED)
for _ in range(8): threading.Thread(target=r).start()
P
    true; }
  trap 'kill $(jobs -p) 2>/dev/null' EXIT
  { probe host w $H & probe docker w $D & probe volume w $V & probe daemon timeout 100 docker ps & } >/dev/null 2>&1
  for l in images big big small small vol journal maps mem meta syncs; do loop $l $l >/dev/null 2>&1 & done
  if [ "$mode" = kill ]; then echo "journal blocks $jr"; for _ in 1 2 3 4; do loop faults faults >/dev/null 2>&1 & done; fi
  start=$(date +%s); for p in host docker volume daemon; do echo $start > $R/$p; done
  worst=0 last=0
  while now=$(date +%s); [ "$now" -lt $end ]; do
    for p in host docker volume daemon; do
      age=$(( now - $(cat $R/$p) )); [ $age -le $worst ] || worst=$age
      if [ $age -gt 120 ]; then
        echo "STUCK: no $p answer for $age s, $(( now - start )) s after the start"
        echo w > /proc/sysrq-trigger; sleep 5; echo l > /proc/sysrq-trigger
        grep -H . /sys/block/*/inflight | grep -v ' 0 *0$'
        for t in /proc/[0-9]*/task/*; do grep -q '^State:.D' $t/status 2>/dev/null && { echo "-- $(cat $t/comm)"; cat $t/stack; }; done 2>/dev/null | head -400
        old=$(cat $R/$p); for _ in $(seq 60); do sleep 10; [ "$(cat $R/$p)" = "$old" ] || { echo "RECOVERED: $p after $(( $(cat $R/$p) - old )) s"; exit 8; }; done
        echo "HANG: $p still stuck 10 minutes later"; exit 7
      fi
    done
    if [ $(( now - last )) -ge 300 ]; then last=$now; echo "$(( now - start )) s, longest gap $worst s, $(cd $R; wc -l count.* 2>/dev/null | awk '$2!="total"{sub("count.","",$2); printf "%s %s  ",$2,$1}')"; fi
    sleep 5
  done
  echo "PASS: $3 minutes on $(uname -r), longest gap $worst s"; tail -qn1 $R/err.* | sort | uniq -c | sort -rn | head -12; exit 0;;
check)
  set -e; systemctl is-active docker; findmnt $D; got=$(docker run --rm --storage-opt size=1g alpine df -k / | awk 'END{print $2}')
  [ "$got" -le 1048576 ] && echo "PASS: limit holds after the reboot ($got KB)";;
esac
