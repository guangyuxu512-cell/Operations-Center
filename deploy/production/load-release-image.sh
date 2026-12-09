#!/usr/bin/env bash
# Load an off-host built archive without leaving an archive or build cache on the host.
set -euo pipefail

if [[ $# != 3 ]]; then
  echo 'usage: load-release-image.sh <ssh-target> <identity-file> <image-archive>' >&2
  exit 2
fi
target=$1
identity=$2
archive=$3
[[ -f "$identity" && -f "$archive" ]] || { echo 'identity or image archive missing' >&2; exit 2; }
bytes=$(wc -c < "$archive")
# Account for unpacking, temporary layers, and a safety margin; the existing
# production and rollback images are already reflected in available space.
required=$((bytes * 4 + 536870912))
ssh -i "$identity" -o BatchMode=yes "$target" sh -s -- "$required" <<'CHECK'
set -eu
required_kb=$((($1 + 1023) / 1024))
root=$(sudo -n docker info --format '{{.DockerRootDir}}')
set -- $(df -Pk "$root" | awk 'NR==2 {print $2, $4}')
total=$1
available=$2
remaining=$((available - required_kb))
if [ "$remaining" -le 0 ] || [ "$((remaining * 100 / total))" -lt 10 ]; then
  echo 'Insufficient projected disk space: deployment stopped.' >&2
  exit 1
fi
if [ "$((remaining * 100 / total))" -lt 20 ]; then
  echo 'Warning: projected free space is below 20%.' >&2
fi
echo "Docker disk check passed; projected free space: $((remaining * 100 / total))%."
CHECK
ssh -i "$identity" -o BatchMode=yes "$target" 'sudo -n docker load' < "$archive"
