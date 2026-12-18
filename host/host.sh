#!/bin/sh
# h-vault-mirror host helper: runs as root on the host (installed by install.sh as
# /usr/local/lib/h-vault-mirror/host.sh), so the mirror's container never has to see any drive but its own folder.
#   host.sh drives   list the drives the mirror may use, into $DATA_DIR/run/drives.json (a timer runs this every minute)
#   host.sh apply    move the files to the drive asked for in $DATA_DIR/run/storage-request, then recreate the container
#   host.sh create   (re)create the container from /opt/h-vault-mirror/install.env (install.sh and apply use this)
# Why a helper at all: the container is root, so any partition mounted into it is fully exposed. Here the host decides
# which drives exist and checks every request again, whatever the app (or anyone who got into it) asks for.
set -eu
set -f                                   # no globbing anywhere: paths are data
ENV_FILE="${HVM_ENV:-/opt/h-vault-mirror/install.env}"
# shellcheck disable=SC1090
. "$ENV_FILE"
NAME="${NAME:-h-vault-mirror}"
IMAGE="${IMAGE:-localhost/h-vault-mirror}"
RUN="$DATA_DIR/run"
SUBDIR=h-vault-mirror

# Writes stdin to $1 atomically (a half-written file is never seen)
put() { cat >"$1.tmp.$$" && mv -f "$1.tmp.$$" "$1"; }

# ---- drives ----
# Real disk partitions big enough (20 GB, with 1 GB free), one per device. Prints "target<TAB>free_gb<TAB>total_gb<TAB>main".
list_drives() {
	if command -v findmnt >/dev/null 2>&1; then mounted=$(findmnt -rn -o TARGET,FSTYPE,SOURCE 2>/dev/null || true)
	else mounted=$(awk '{print $2, $3, $1}' /proc/self/mounts 2>/dev/null || true); fi
	# The mount that holds DATA_DIR: the longest target that is a prefix of it (skipped or not)
	main_target="" main_src=""
	cands=""
	nl='
'
	while IFS= read -r line; do
		[ -n "$line" ] || continue
		# shellcheck disable=SC2086
		set -- $line
		[ $# -eq 3 ] || continue          # a target with a space has more fields: skipped
		t=$1 fs=$2 src=${3%%\[*}          # (btrfs shows /dev/x[/@subvolume]: subvolumes share one device)
		case "$t" in
			*[\\\'\"\ :\*\?\[\]]*) continue ;;
		esac
		if [ "$t" = / ] || case "$DATA_DIR/" in "$t"/*) true ;; *) false ;; esac; then
			if [ "${#t}" -gt "${#main_target}" ]; then main_target=$t; main_src=$src; fi
		fi
		case "$fs" in
			ext2|ext3|ext4|btrfs|xfs|zfs|f2fs|jfs|reiserfs|ntfs|ntfs3|fuseblk|exfat|vfat|bcachefs) ;;
			*) continue ;;
		esac
		case "$t" in
			/|/boot|/boot/*|/efi|/usr|/usr/*|/var|/nix|/nix/*|/proc|/proc/*|/sys|/sys/*|/dev|/dev/*|/snap|/snap/*) continue ;;
			/var/lib/containers|/var/lib/containers/*|/var/lib/docker|/var/lib/docker/*) continue ;;
			/mnt|/mnt/*|/media|/media/*|/run/media|/run/media/*) ;;
			/run|/run/*) continue ;;
		esac
		cands="$cands$t	$src$nl"
	done <<EOF
$mounted
EOF
	# The main drive may be skipped above (it is often /): look it up on its own
	if [ -n "$main_target" ]; then
		case "$cands" in *"$main_target	"*) ;; *) cands="$cands$main_target	$main_src$nl" ;; esac
	fi
	# Keep one target per device: the one holding DATA_DIR, otherwise the shortest
	chosen=$(printf '%s' "$cands" | awk -F'\t' -v mt="$main_target" '
		{ s = $2; if (!(s in best) || $1 == mt || (best[s] != mt && length($1) < length(best[s]))) best[s] = $1 }
		END { for (s in best) print best[s] "\t" s }')
	while IFS= read -r row; do
		[ -n "$row" ] || continue
		t=${row%%	*}
		sizes=$(df -Pk "$t" 2>/dev/null | awk 'NR==2 && $2 * 1024 >= 20e9 && $4 * 1024 >= 1e9 {printf "%.1f\t%.1f", $4 * 1024 / 1e9, $2 * 1024 / 1e9}') || sizes=""
		[ -n "$sizes" ] || continue
		m=false
		[ "$t" != "$main_target" ] || m=true
		printf '%s\t%s\t%s\n' "$t" "$sizes" "$m"
	done <<EOF
$chosen
EOF
}

cmd_drives() {
	mkdir -p "$RUN"
	chmod 700 "$RUN"
	rows=$(list_drives)
	{
		printf '[\n'
		first=1
		# the main drive first
		for pass in true false; do
			while IFS='	' read -r t free total m; do
				[ -n "$t" ] && [ "$m" = "$pass" ] || continue
				[ "$first" = 1 ] || printf ',\n'
				first=0
				printf '{"path": "%s", "label": "%s", "free_gb": %s, "total_gb": %s, "main": %s}' "$t" "$t" "$free" "$total" "$m"
			done <<EOF
$rows
EOF
		done
		printf '\n]\n'
	} | put "$RUN/drives.json"
}

# ---- the container ----
# The one place the container's arguments live. /data always; /store only when a drive other than the main one is chosen
# (just its own h-vault-mirror folder, relabelled for SELinux with :Z).
cmd_create() {
	set -- --name "$NAME" --network host -e HVM_LAN_PORT="$PORT" -e HVM_BIND="${HVM_BIND:-}" -e HVM_LAN="${HVM_LAN:-}" \
		-v "$DATA_DIR:/data:Z"
	if [ -n "${STORE:-}" ]; then
		set -- "$@" -e HVM_STORE_TARGET="${STORE%/$SUBDIR}" -v "$STORE:/store:Z"
	fi
	podman create "$@" "$IMAGE" >/dev/null
}

# ---- apply a storage request ----
json_field() { sed -n 's/.*"'"$1"'" *: *"\([^"]*\)".*/\1/p' "$REQ" | head -n1; }

result() {   # id ok storage [error]
	if [ "$2" = true ]; then printf '{"id": "%s", "ok": true, "storage": "%s"}\n' "$1" "$3" | put "$RUN/storage-result.json"
	else printf '{"id": "%s", "ok": false, "error": "%s"}\n' "$1" "$4" | put "$RUN/storage-result.json"; fi
}

nonempty() { [ -d "$1" ] && [ -n "$(ls -A "$1" 2>/dev/null)" ]; }

cmd_apply() {
	REQ="$RUN/storage-request"
	[ -f "$REQ" ] || exit 0
	trap 'rm -f "$REQ"' EXIT
	id=$(json_field id)
	case "$id" in ''|*[!A-Za-z0-9_-]*) exit 0 ;; esac
	[ "${#id}" -le 64 ] || exit 0
	target=$(json_field storage)
	rm -f "$RUN/storage-result.json" "$RUN/move-progress.json"
	fail() { result "$id" false "$1"; exit 0; }
	if [ -n "$target" ]; then
		cmd_drives
		list_drives | awk -F'\t' -v t="$target" '$1 == t && $4 == "false" {f=1} END {exit !f}' || fail "That drive isn't available any more."
		new="$target/$SUBDIR"
	else
		list_drives | awk -F'\t' '$4 == "true" {f=1} END {exit !f}' || fail "The main drive is too small or full."
		new="$DATA_DIR"
	fi
	old="${STORE:-$DATA_DIR}"
	if [ "$new" = "$old" ]; then result "$id" true "$target"; exit 0; fi
	# Links are never followed: a link where a folder should be could point the move (and its deletes) anywhere
	for p in "$new" "$new/files" "$new/fast" "$new/incoming"; do
		if [ -L "$p" ]; then fail "$p is a link; refusing."; fi
	done
	for p in files fast incoming; do
		if nonempty "$new/$p"; then fail "The new place already has files in it; refusing to mix them."; fi
	done
	[ -d "$new" ] || mkdir -m 0755 "$new" || fail "Couldn't create the folder on that drive."
	rc="$RUN/move-rc.$$"
	rm -f "$rc"
	# Only the two folders are visible, no network. :z (shared label) on both: the running mirror still uses /data, and
	# a private :Z relabel would lock it out of its own folder for the length of the move.
	{ c=0
	  podman run --rm --network none --read-only --entrypoint python3 -v "$old:/old:z" -v "$new:/new:z" "$IMAGE" -I /app/mover.py /old /new 2>/dev/null || c=$?
	  echo "$c" >"$rc"; } | while IFS= read -r line; do printf '%s\n' "$line" | put "$RUN/move-progress.json"; done
	code=$(cat "$rc" 2>/dev/null || echo 1)
	rm -f "$rc"
	[ "$code" = 0 ] || fail "The files could not be moved; they are still where they were."
	# Switch over: remember the new store, then recreate the container with it
	oldstore="${STORE:-}"
	if [ -n "$target" ]; then STORE="$new"; else STORE=""; fi
	if ! save_store; then STORE="$oldstore"; fail "Couldn't save the new setting."; fi
	result "$id" true "$target"
	rm -f "$REQ"
	systemctl stop "$NAME" || true
	podman rm -f "$NAME" >/dev/null 2>&1 || true
	cmd_create
	systemctl start "$NAME"
}

# Rewrites install.env with the current values (atomically); STORE is the only one that changes here
save_store() {
	{
		printf "DATA_DIR='%s'\nPORT='%s'\nHVM_BIND='%s'\nHVM_LAN='%s'\nSTORE='%s'\n" "$DATA_DIR" "$PORT" "${HVM_BIND:-}" "${HVM_LAN:-}" "${STORE:-}"
	} | put "$ENV_FILE"
}

case "${1:-}" in
	drives) cmd_drives ;;
	apply) cmd_apply ;;
	create) cmd_create ;;
	*) echo "usage: host.sh drives|apply|create" >&2; exit 2 ;;
esac
