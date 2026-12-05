#!/bin/sh
set -eu

source=$(realpath -e "$OPERATIONS_CAPTURE_STORAGE_SOURCE")
parent=$(realpath -e "$OPERATIONS_CAPTURE_MOUNT_PARENT")
target="$parent/nas"
test -d "$target" && test ! -L "$target"
case "$(findmnt -rn -o FSTYPE -T "$source" | tail -1)" in
    cifs|nfs|nfs4) ;;
    *) echo 'The operations capture source is unavailable'; exit 1;;
esac
test "$(cat "$source/.operations-capture-images-v1")" = 'operations-capture-images-v1'
if ! mountpoint -q "$target"; then
    mount --bind "$source" "$target"
fi
test "$(stat -c '%d:%i' "$source")" = "$(stat -c '%d:%i' "$target")"
