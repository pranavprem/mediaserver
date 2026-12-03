#!/usr/bin/env bash
# End-to-end test for config-backup.
#
# Usage: tests/config-backup/run.sh [--keep]
#
# Starts only the config-backup service, exactly as docker-compose.yaml
# defines it (image, inline script, root with four capabilities, read-only
# root filesystem, no network, no-new-privileges, memory and pids limits),
# under its own Compose project, against throwaway Docker volumes, and tries
# to break it. override.yaml only shortens time settings and points the two
# mounts at those volumes. Every start is checked with docker inspect, so the
# test can never pass while running with more privilege than production.
#
# Every verdict on a copy comes from a separate helper container (GNU find,
# coreutils, sha256sum): find -printf manifests, checksums and hardlink groups
# of source and snapshot, and a retention rule written here independently.
# The service's log is read only to check what the service says about itself.
#
# Nights. The schedule and the snapshot names use local time, so each "night"
# recreates the container with TZ one hour further ahead (a POSIX zone such as
# TST-5) and CONFIG_BACKUP_TIME just behind the new local time: the newest
# snapshot then reads an hour old and the next one is due. No clock is
# touched. Python accepts offsets up to 48 hours either way, room for about 90
# nights. Retention across ISO weeks uses snapshots seeded under older names.
#
# Needs Docker with Compose v2, and network access once to build the helper
# image (python:3.13-alpine plus bash, coreutils and findutils), which is kept
# as a cache (docker image rm config-backup-test-helper removes it). --keep
# leaves the containers and volumes for inspection.
set -Eeuo pipefail

readonly PROJECT=config-backup-test
readonly SERVICE=config-backup
readonly HELPER=config-backup-test-helper
readonly HELPER_IMAGE=config-backup-test-helper
readonly LABEL=config-backup-test
readonly TEST_DIR=tests/config-backup
REPO_ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
readonly REPO_ROOT
KEEP=false
[ "${1:-}" = "--keep" ] && KEEP=true

# Volume short names and how each is made: "disk" is a plain volume on
# Docker's own disk (ext4), anything else a tmpfs with those options. A tmpfs
# is a different filesystem from the disk, which is what the same-filesystem
# check looks at. The helper mounts each one at /v/<name>.
readonly VOLUME_SPECS="
src size=1g,mode=0755
bak disk
scratch disk
samefs-src disk
samefs-bak disk
full-src disk
full-bak size=2240m,nr_inodes=4000,mode=0755
idle-bak disk
edge-src size=256m,mode=0755
edge-bak disk
"
# The main story's folders, as the helper sees them.
readonly SRC=/v/src
readonly BAK=/v/bak
readonly LEDGER=/v/scratch/ledger
readonly FIXTURE=/v/scratch/fixture
# docker-compose.yaml's values that the cases below rely on; the hardening
# case fails if the container runs with anything else.
readonly KEEP_DAILY=7
readonly KEEP_WEEKLY=4
readonly RELIED_ON="KEEP_DAILY=$KEEP_DAILY KEEP_WEEKLY=$KEEP_WEEKLY SETTLE_PASSES=5 UNSETTLED_ALERT_RUNS=3 SHRINK_PERCENT=50 SHRINK_MIN_ENTRIES=50 MIN_FREE_MB=2048"
# A top-level folder whose name is not valid UTF-8 (charli + byte 0xE9), as
# the service's log writes it: bytes it cannot decode come out as \xNN.
# Docker's API carries command arguments as UTF-8 and replaces any other byte,
# so such names are never passed to docker exec: helper functions build them
# with printf, and runner paths say CHARLIE for that folder (h_with_charlie).
readonly CHARLIE_SHOWN='charli\xe9'

passes=0
failures=0
skips=0
starts=0
summary_printed=false
owns_resources=false
HELPER_FUNCTIONS=""
PRODUCTION_CONFIG=""
# The main story's clock: local time is UTC plus this many hours.
story_offset=-47
# Snapshots expected under $BAK/snapshots, sorted, one per line.
story_names=""
story_new=""
first_snapshot=""
# Holds the shrink cases expect, as epoch seconds (estimates to within ~2 s).
wiped_kept=""
hold_wiped_until=0
# What the last awaited run did, when it was seen, and how many outcomes of
# each kind the current container had logged before it.
run_outcome=""
run_snapshot=""
run_seen_at=0
published_seen=0
failed_seen=0
state_before=none

# Settings the runner must not inherit from the caller's shell.
unset TZ CONFIG_BACKUP_ROOT CONFIG_BACKUP_TIME CB_TEST_SOURCE_VOLUME CB_TEST_BACKUP_VOLUME \
  CB_TEST_STARTUP_DELAY_SECONDS CB_TEST_MAX_RUN_SECONDS CB_TEST_MAX_AGE_SECONDS

# ─── Reporting ────────────────────────────────────────────────────────────────

section() { printf '\n=== %s\n' "$*"; }
pass() { printf '  PASS  %s\n' "$*"; passes=$((passes + 1)); }
fail() { printf '  FAIL  %s\n' "$*"; failures=$((failures + 1)); }
skip() { printf '  SKIP  %s\n' "$*"; skips=$((skips + 1)); }
info() { printf '  ....  %s\n' "$*"; }
# awk reads all of its input, so the writer never dies of SIGPIPE (pipefail).
first_lines() { awk -v limit="$1" 'NR <= limit'; }
indent() { sed 's/^/        /'; }
check() { # check <description> <command...>
  local description="$1"
  shift
  if "$@" >/dev/null 2>&1; then pass "$description"; else fail "$description"; fi
}
refute() { # refute <description> <command...>: passes when the command fails
  local description="$1"
  shift
  if "$@" >/dev/null 2>&1; then fail "$description"; else pass "$description"; fi
}
check_output() { # like check, but shows the command's output when it fails
  local description="$1" output
  shift
  if output="$("$@" 2>&1)"; then
    pass "$description"
  else
    fail "$description"
    printf '%s\n' "$output" | first_lines 14 | indent
  fi
}
expect_equal() { # expect_equal <description> <actual> <expected>
  if [ "$2" = "$3" ]; then pass "$1"; else fail "$1 (got '$2', expected '$3')"; fi
}
wait_until() { # wait_until <seconds> <command...>: polls twice a second
  local deadline=$((SECONDS + $1))
  shift
  until "$@" >/dev/null 2>&1; do
    [ "$SECONDS" -lt "$deadline" ] || return 1
    sleep 0.5
  done
}
quiet() { # runs a command, showing its output only if it fails
  local output
  if ! output="$("$@" 2>&1)"; then
    printf '%s\n' "$output" >&2
    return 1
  fi
}

# ─── Lists, one item per line ─────────────────────────────────────────────────

in_list() { # in_list <item> <list>
  case $'\n'"$2"$'\n' in
    *$'\n'"$1"$'\n'*) return 0 ;;
    *) return 1 ;;
  esac
}
minus() { # minus <list> <list>: the items of the first that are not in the second
  local item
  while IFS= read -r item; do
    if [ -n "$item" ] && ! in_list "$item" "$2"; then printf '%s\n' "$item"; fi
  done <<<"$1"
}
sorted() { printf '%s\n' "$@" | sed '/^$/d' | LC_ALL=C sort -u; }
all_kept() { # all_kept <snapshot>...: every one is still in the main story's list
  local name
  for name in "$@"; do in_list "$name" "$story_names" || return 1; done
}
none_kept() { # none_kept <snapshot>...: none is in the main story's list any more
  local name
  for name in "$@"; do ! in_list "$name" "$story_names" || return 1; done
}
count_lines() { printf '%s\n' "$1" | sed '/^$/d' | wc -l | tr -d ' '; }
one_line() { printf '%s\n' "$1" | sed '/^$/d' | tr '\n' ' ' | sed 's/ $//'; }

# ─── Inside the helper container ─────────────────────────────────────────────
# Each h_* function is sent to the helper with declare -f and runs there as
# root, under bash 5 with GNU find and coreutils. They use no runner variables.

h_wait() { # h_wait <seconds> <command...>: retries at once, for triggers that must not lag
  local limit=$((SECONDS + $1))
  shift
  until "$@" 2>/dev/null; do
    [ "$SECONDS" -lt "$limit" ] || return 1
  done
}

h_build_fixture() { # h_build_fixture <dir>: the source tree the main story starts from
  mkdir -p "$1"
  cd "$1"
  h_fixture_alpha
  h_fixture_bravo
  h_fixture_charlie
  printf 'listen = 0.0.0.0\n' >top-file.conf
  ln -s alpha/config.xml top-link
  chown -h 1000:1000 top-link
  # Times well clear of the racy window, so a first run can count every file
  # clean; then a few unusual ones.
  find . -depth -exec touch -h -d @1767225600 {} +
  touch -d @4102444800 alpha/future-mtime
  touch -d '1969-07-20 20:17:40 UTC' alpha/before-1970
  touch -d @1767225600.123456789 alpha/nanoseconds
}

h_fixture_alpha() { # many owners, modes, link kinds and awkward names
  local long n cafe menu
  cafe="caf$(printf '\351')"
  menu="men$(printf '\374')"
  mkdir -p alpha/private alpha/nested/deeper alpha/sticky alpha/setgid-dir alpha/empty alpha/inner "alpha/$cafe"
  printf '<config/>\n' >alpha/config.xml
  head -c 3145745 /dev/urandom >alpha/db.sqlite
  # Sorts before alpha/inner and takes a moment to copy (the swap case).
  head -c 100663296 /dev/urandom >alpha/hhh-slow.bin
  printf 'nobody may read this\n' >alpha/locked
  printf 'key\n' >alpha/private/key
  printf 'locked inside a private folder\n' >alpha/private/locked
  printf '#!/bin/sh\n' >alpha/setuid
  printf '#!/bin/sh\n' >alpha/setgid
  printf 'shared\n' >alpha/setgid-dir/file
  printf 'one\n' >alpha/sticky/root-file
  printf 'two\n' >alpha/sticky/user-file
  printf 'three names, one inode\n' >alpha/hard-a
  ln alpha/hard-a alpha/nested/hard-b
  ln alpha/hard-a alpha/nested/deeper/hard-c
  printf 'shares an inode with a file in another top-level folder\n' >alpha/hl-cross
  ln -s does-not-exist alpha/link-dangling
  ln -s /etc/hosts alpha/link-absolute
  ln -s ../../outside/secret.txt alpha/link-outside
  ln -s nested alpha/link-dir
  mkfifo alpha/fifo
  python3 -I -c 'import socket, sys; socket.socket(socket.AF_UNIX).bind(sys.argv[1])' alpha/socket
  printf 'newline\n' >alpha/$'new\nline'
  printf 'dash\n' >alpha/-rf
  printf 'spaces\n' >'alpha/ spaced name '
  printf 'backslash\n' >'alpha/back\slash'
  printf 'latin-1\n' >"alpha/$cafe/$menu"
  printf -v long '%255s' ''
  printf 'the longest name Linux allows\n' >"alpha/${long// /L}"
  : >alpha/zero-bytes
  printf 'future\n' >alpha/future-mtime
  printf 'past\n' >alpha/before-1970
  printf 'nanoseconds\n' >alpha/nanoseconds
  for n in $(seq 1 40); do printf 'inner %s\n' "$n" >"alpha/inner/file-$n"; done
  mkdir alpha/sealed
  printf 'inside a folder nobody may enter\n' >alpha/sealed/inside
  chown -R 1008:1008 alpha/sealed
  chmod 000 alpha/sealed
  # chown clears set-id bits, so every mode goes on after its owner.
  chown 1000:1000 alpha/config.xml alpha/db.sqlite
  chmod 600 alpha/db.sqlite
  chown 1001:1001 alpha/locked alpha/setuid alpha/private alpha/private/key alpha/sticky/user-file
  chown 1002:1003 alpha/private/locked
  chmod 000 alpha/locked alpha/private/locked
  chmod 600 alpha/private/key alpha/sticky/user-file
  chmod 700 alpha/private
  chmod 4755 alpha/setuid
  chown 1001:1002 alpha/setgid
  chmod 2755 alpha/setgid
  chown 1000:1004 alpha/setgid-dir alpha/setgid-dir/file
  chmod 2775 alpha/setgid-dir
  chmod 664 alpha/setgid-dir/file
  chmod 1777 alpha/sticky
  chown 1003:1003 alpha/hard-a
  chmod 640 alpha/hard-a
  chown 1005:1005 alpha/hl-cross
  chown -h 1001:1001 alpha/link-dangling
  chmod 750 alpha/empty
  chown -R 1006:1006 alpha/inner
}

h_fixture_bravo() { # an app with a big database, a log, and secrets no other folder may show
  local n
  mkdir -p bravo/secrets
  head -c 4096 /dev/urandom >bravo/a-linked.db
  head -c 134217728 /dev/urandom >bravo/big.bin
  printf 'started\n' >bravo/app.log
  for n in 1 2 3; do printf 'CANARY bravo/secrets %s\n' "$n" >"bravo/secrets/token-$n"; done
  chown -R 999:999 bravo
  chown 1001:1001 bravo/a-linked.db
  chmod 640 bravo/a-linked.db
  chmod 600 bravo/big.bin
  chmod 700 bravo/secrets
}

h_fixture_charlie() { # 65 entries, above SHRINK_MIN_ENTRIES, under a name that is not UTF-8
  local charlie sub n
  charlie="$(h_charlie_name)"
  for sub in one two three; do
    mkdir -p "$charlie/$sub"
    for n in $(seq 1 20); do printf '%s %s\n' "$sub" "$n" >"$charlie/$sub/file-$n"; done
  done
  ln alpha/hl-cross "$charlie/hl-cross"
  chown -R 1005:1005 "$charlie"
}

h_charlie_name() { printf 'charli\351'; }

h_with_charlie() { # h_with_charlie <command> [args...]: runs it with CHARLIE in the arguments replaced by that folder's name
  local name argument
  local -a arguments=()
  name="$(h_charlie_name)"
  for argument in "$@"; do arguments+=("${argument//CHARLIE/$name}"); done
  "${arguments[@]}"
}

h_count_non_utf8_names() { # h_count_non_utf8_names <dir>: entries whose names are not valid UTF-8
  python3 -I -c '
import os, sys
count = 0
for folder, folders, files in os.walk(os.fsencode(sys.argv[1])):
    for name in folders + files:
        try:
            name.decode("utf-8")
        except UnicodeDecodeError:
            count += 1
print(count)
' "$1"
}

h_small_fixture() { # h_small_fixture <dir> [megabytes]: two folders with a few owners and modes
  mkdir -p "$1/a" "$1/b/sub"
  head -c "$((${2:-1} * 1048576))" /dev/zero >"$1/a/data.bin"
  printf 'one\n' >"$1/a/one.txt"
  printf 'two\n' >"$1/b/sub/two.txt"
  ln -s ../a/one.txt "$1/b/link"
  chown 1000:1000 "$1/a/one.txt"
  chmod 600 "$1/a/one.txt"
  chown -R 1001:1002 "$1/b"
  find "$1" -depth -exec touch -h -d @1767225600 {} +
}

h_deep_fixture() { # h_deep_fixture <dir> <levels>: a small tree plus one folder nested that deep
  local chain="" i
  h_small_fixture "$1"
  for ((i = 0; i < $2; i++)); do chain+="d/"; done
  mkdir -p "$1/deep/$chain"
  printf 'bottom\n' >"$1/deep/${chain}bottom.txt"
  find "$1" -depth -exec touch -h -d @1767225600 {} +
}

h_reset_tree() { # h_reset_tree <dir> <template>: makes dir an exact copy of template
  find "$1" -mindepth 1 -delete
  cp -a "$2/." "$1/"
}

h_empty_tree() { find "$1" -mindepth 1 -delete; }

h_keep_only() { # h_keep_only <dir> <top-level name>...: deletes every other top-level entry
  local dir="$1" entry keep name
  shift
  for entry in "$dir"/* "$dir"/.[!.]*; do
    [ -e "$entry" ] || [ -L "$entry" ] || continue
    keep=no
    for name in "$@"; do [ "${entry##*/}" = "$name" ] && keep=yes; done
    [ "$keep" = yes ] || rm -rf "$entry"
  done
}

h_add_files() { # h_add_files <new folder> <count>: that many small files, with old times
  local n
  mkdir "$1"
  for n in $(seq 1 "$2"); do printf '%s\n' "$n" >"$1/$n"; done
  find "$1" -exec touch -h -d @1767225600 {} +
}

h_change_file() { # h_change_file <path>: new bytes in place, modified ten seconds ago
  printf 'changed %s\n' "$(date +%s%N)" | dd of="$1" bs=1 seek=17 conv=notrunc status=none
  touch -d "@$(($(date +%s) - 10))" "$1"
}

h_manifest() ( # h_manifest <dir> [top-level name to leave out]: what a restore must reproduce, sorted
  cd "$1"
  # Fifos, sockets and devices are skipped by design, and the summary exists
  # only in snapshots. Folder sizes depend on the filesystem, so sizes are for
  # regular files only.
  find . \( -path ./.config-backup.json -o -path "./${2:-.config-backup.json}" \) -prune -o \
    ! -type p ! -type s ! -type b ! -type c \
    -printf '%p\t%y\t%m\t%U\t%G\t%T@\t%l\t' \( -type f -printf '%s\0' -o -printf '-\0' \) |
    LC_ALL=C sort -z
)

h_contents() ( # h_contents <dir> [leave out]: sha256 of every regular file
  cd "$1"
  find . \( -path ./.config-backup.json -o -path "./${2:-.config-backup.json}" \) -prune -o -type f -print0 |
    LC_ALL=C sort -z | xargs -0 -r sha256sum -z --
)

h_link_groups() ( # h_link_groups <dir> [leave out]: names that share one inode inside the tree
  cd "$1"
  find . \( -path ./.config-backup.json -o -path "./${2:-.config-backup.json}" \) -prune -o \
    -type f -links +1 -printf '%i\t%p\0' |
    python3 -I -c '
import collections, sys
groups = collections.defaultdict(list)
for record in sys.stdin.buffer.read().split(b"\0"):
    if record:
        inode, _, path = record.partition(b"\t")
        groups[inode].append(path)
lines = sorted(b"\t".join(sorted(paths)) for paths in groups.values() if len(paths) > 1)
sys.stdout.buffer.write(b"".join(line + b"\0" for line in lines))
'
)

h_same_tree() { # h_same_tree <expected dir> <actual dir> [top-level name to leave out]
  h_compare "$1" "$2" "${3:-}" manifest contents link_groups
}

h_same_entries() { # h_same_entries <expected dir> <actual dir>: like h_same_tree, but hardlink sharing may differ
  h_compare "$1" "$2" "" manifest contents
}

h_compare() { # h_compare <expected dir> <actual dir> <leave out> <kind>...
  local kind differs=0
  local -a kinds=("${@:4}")
  set -- "$1" "$2" "$3"
  for kind in "${kinds[@]}"; do
    if ! cmp -s <("h_$kind" "$1" "${3:-}") <("h_$kind" "$2" "${3:-}"); then
      differs=1
      echo "$kind differs (< $1, > $2):"
      diff <("h_$kind" "$1" "${3:-}" | tr '\0' '\n') <("h_$kind" "$2" "${3:-}" | tr '\0' '\n') | head -n 6 || true
    fi
  done
  return "$differs"
}

h_link_report() { # h_link_report <old snapshot> <new snapshot> <changed path>...: the rest must share inodes
  local old="$1" new="$2" inode path changed old_inode wrong=0
  shift 2
  while IFS=$'\t' read -r -d '' inode path; do
    changed=no
    for old_inode in "$@"; do [ "$path" = "$old_inode" ] && changed=yes; done
    old_inode="$(stat -c %i "$old/$path" 2>/dev/null || echo none)"
    if [ "$changed" = no ] && [ "$old_inode" != "$inode" ]; then echo "$path was copied, not linked"; wrong=1; fi
    if [ "$changed" = yes ] && [ "$old_inode" = "$inode" ]; then echo "$path is linked although it changed"; wrong=1; fi
  done < <(cd "$new" && find . -path ./.config-backup.json -prune -o -type f -printf '%i\t%p\0')
  return "$wrong"
}

h_fingerprint() ( # h_fingerprint <dir>: metadata and inode numbers of everything, sorted
  cd "$1"
  find . -printf '%p\t%y\t%m\t%U\t%G\t%T@\t%i\t%l\t' \( -type f -printf '%s\0' -o -printf '-\0' \) | LC_ALL=C sort -z
)

h_inode_hashes() { # h_inode_hashes <dir>...: "inode sha256" for each distinct regular-file inode
  find "$@" -type f -printf '%i\t%p\0' | LC_ALL=C sort -z -t $'\t' -k1,1 -u |
    while IFS=$'\t' read -r -d '' inode path; do
      printf '%s %s\n' "$inode" "$(sha256sum <"$path" | cut -c1-64)"
    done | LC_ALL=C sort
}

h_ledger_record() { # h_ledger_record <backup> <ledger> <snapshot>: remembers a published snapshot
  mkdir -p "$2"
  h_fingerprint "$1/snapshots/$3" >"$2/$3.meta"
  h_inode_hashes "$1/snapshots/$3" >"$2/$3.hashes"
}

h_ledger_check() { # h_ledger_check <backup> <ledger> [content]: no remembered snapshot has changed
  local meta name current changed=0
  local -a live=()
  for meta in "$2"/*.meta; do
    [ -e "$meta" ] || continue
    name="$(basename "$meta" .meta)"
    [ -d "$1/snapshots/$name" ] || continue
    live+=("$1/snapshots/$name")
    if ! cmp -s "$meta" <(h_fingerprint "$1/snapshots/$name"); then
      changed=1
      echo "snapshot $name changed after it was published:"
      diff <(tr '\0' '\n' <"$meta") <(h_fingerprint "$1/snapshots/$name" | tr '\0' '\n') | head -n 4 || true
    fi
  done
  if [ "${3:-}" = content ] && [ "${#live[@]}" -gt 0 ]; then
    current="$(h_inode_hashes "${live[@]}")"
    for meta in "${live[@]}"; do
      name="${meta##*/}"
      if [ -n "$(comm -23 "$2/$name.hashes" <(printf '%s\n' "$current"))" ]; then
        changed=1
        echo "the bytes of a file in snapshot $name changed after it was published"
      fi
    done
  fi
  return "$changed"
}

h_snapshot_names() { # every entry under snapshots/, whatever it is
  find "$1/snapshots" -mindepth 1 -maxdepth 1 -printf '%f\n' 2>/dev/null | LC_ALL=C sort || true
}

h_retained() { # h_retained <daily> <weekly> [held...] with names on stdin: what retention must keep
  local daily="$1" weekly="$2" name week i
  shift 2
  local -a names
  local -A kept=() present=() newest_of_week=()
  mapfile -t names
  [ "${#names[@]}" -gt 0 ] || return 0
  for ((i = ${#names[@]} - 1; i >= 0 && i >= ${#names[@]} - daily; i--)); do kept["${names[i]}"]=1; done
  for name in "${names[@]}"; do
    present["$name"]=1
    newest_of_week["$(date -u -d "${name:0:10}" +%G-%V)"]="$name"
  done
  while IFS= read -r week; do
    kept["${newest_of_week[$week]}"]=1
  done < <(printf '%s\n' "${!newest_of_week[@]}" | LC_ALL=C sort | tail -n "$weekly")
  for name in "$@"; do
    if [ -n "${present[$name]:-}" ]; then kept["$name"]=1; fi
  done
  printf '%s\n' "${!kept[@]}" | LC_ALL=C sort
}

h_local_name() { # h_local_name <offset hours> [days earlier]: a snapshot name for that local time
  date -u -d "@$(($(date +%s) + $1 * 3600 - ${2:-0} * 86400))" +%Y-%m-%d_%H%M%S
}

h_due_time() { # h_due_time <offset hours>: HH:MM five minutes ago in that zone
  date -u -d "@$(($(date +%s) + $1 * 3600 - 300))" +%H:%M
}

h_seconds_since_name() { # h_seconds_since_name <snapshot name> <offset hours>
  local taken
  taken="$(date -u -d "${1:0:10} ${1:11:2}:${1:13:2}:${1:15:2}" +%s)"
  echo $(($(date +%s) + $2 * 3600 - taken))
}

h_seed_days_ago() { # h_seed_days_ago <backup> <template snapshot> <offset> <days>...: hardlinked copies under older names
  local backup="$1" template="$2" offset="$3" days name
  shift 3
  for days in "$@"; do
    name="$(h_local_name "$offset" "$days")"
    cp -al "$backup/snapshots/$template" "$backup/snapshots/$name"
    echo "$name"
  done
}

h_seed_between() { # h_seed_between <backup> <older> <newer> <count>: copies of older, a minute apart, after it
  local backup="$1" older="$2" newer="$3" count="$4" base k name
  base="$(date -u -d "${older:0:10} ${older:11:2}:${older:13:2}:${older:15:2}" +%s)"
  for ((k = 1; k <= count; k++)); do
    name="$(date -u -d "@$((base + k * 60))" +%Y-%m-%d_%H%M%S)"
    [[ "$name" < "$newer" ]] || return 1
    cp -al "$backup/snapshots/$older" "$backup/snapshots/$name"
    echo "$name"
  done
}

h_seed_huge() { # h_seed_huge <backup> <name> <files>: an old snapshot that takes a while to delete
  mkdir "$1/snapshots/$2"
  python3 -I -c '
import os, sys
root, total = sys.argv[1], int(sys.argv[2])
for start in range(0, total, 1000):
    folder = os.path.join(root, "part-%d" % (start // 1000))
    os.mkdir(folder)
    for number in range(start, min(start + 1000, total)):
        os.close(os.open(os.path.join(folder, str(number)), os.O_CREAT | os.O_WRONLY, 0o644))
' "$1/snapshots/$2" "$3"
}

h_count_entries() { find "$1" -printf x 2>/dev/null | wc -c; }
# compgen is a builtin, so this is quick enough for a trigger.
h_has_entries() { compgen -G "$1/*" >/dev/null || compgen -G "$1/.[!.]*" >/dev/null; }
h_count_inodes() { find "$1" -type f -printf '%i\n' | sort -u | wc -l; }
h_empty_or_missing() { ! h_has_entries "$1"; }
h_has_inode() { [ "$(stat -c %i "$1" 2>/dev/null)" = "$2" ]; }
h_files_containing() { find "$1" -type f -exec grep -lF -- "$2" {} + || true; }

h_copy_in_progress() { # h_copy_in_progress <folder> <bytes>: a temporary copy at least that big is there
  local file
  for file in "$1"/.config-backup-*; do
    if [ -f "$file" ] && [ "$(stat -c %s "$file")" -ge "$2" ]; then return 0; fi
  done
  return 1
}

h_writer_during_copy() { # h_writer_during_copy <source> <backup> <inode of the previous a-linked.db>
  local bravo="$1/bravo" i
  if ! h_wait 120 h_has_inode "$2/.partial/bravo/a-linked.db" "$3"; then
    echo never-linked >/tmp/writer.result
    return 0
  fi
  # The run has just hardlinked a-linked.db to the previous snapshot. Change
  # its bytes, owner, mode and time in place, then keep big.bin growing while
  # it is read and walked again.
  printf 'changed after the run linked it\n' >>"$bravo/a-linked.db"
  chown 1002:1003 "$bravo/a-linked.db"
  chmod 604 "$bravo/a-linked.db"
  for ((i = 0; i < 30; i++)); do
    head -c 262144 /dev/urandom >>"$bravo/big.bin"
    sleep 0.1
  done
  echo linked-then-changed >/tmp/writer.result
}

h_inner_to_link() { mv "$1/inner" "$1/inner.real" && ln -s ../bravo/secrets "$1/inner"; }
h_inner_to_folder() { rm "$1/inner" && mv "$1/inner.real" "$1/inner"; }

h_swap_during_walk() { # h_swap_during_walk <source> <backup>: alpha/inner becomes a symlink to bravo/secrets mid-walk
  local alpha="$1/alpha" partial="$2/.partial/alpha" when stop
  if ! h_wait 120 h_copy_in_progress "$partial" 1048576; then
    echo never-saw-the-copy >/tmp/swap.result
    return 0
  fi
  if [ -e "$partial/inner" ]; then when="after-descent"; else when="between-listing-and-descent"; fi
  h_inner_to_link "$alpha"
  # Then flap between folder and symlink for a while, ending on the symlink.
  stop=$((SECONDS + 3))
  while [ "$SECONDS" -lt "$stop" ]; do
    h_inner_to_folder "$alpha"
    h_inner_to_link "$alpha"
  done
  echo "$when" >/tmp/swap.result
}

h_freeze_when() { # h_freeze_when <container id> <seconds> <command...>: freezes that container's cgroup the moment the command succeeds
  local id="$1" cgroup
  shift
  for cgroup in "/sys/fs/cgroup/docker/$id" "/sys/fs/cgroup/system.slice/docker-$id.scope" ""; do
    if [ -n "$cgroup" ] && [ -e "$cgroup/cgroup.freeze" ]; then break; fi
  done
  if [ -z "$cgroup" ]; then
    echo no-cgroup-v2
  elif h_wait "$@"; then
    # A frozen task stops on its next way back to user space, so a run
    # inside os.sync() still never reaches the rename that follows it.
    echo 1 >"$cgroup/cgroup.freeze"
    echo frozen
  else
    echo timeout
  fi
}

h_many_links() { # h_many_links <dir> <names>: one file under that many names
  mkdir "$1/links"
  printf 'one inode, many names\n' >"$1/links/0"
  python3 -I -c '
import os, sys
folder, total = sys.argv[1], int(sys.argv[2])
for number in range(1, total):
    os.link(os.path.join(folder, "0"), os.path.join(folder, str(number)))
' "$1/links" "$2"
  find "$1" -depth -exec touch -h -d @1767225600 {} +
}

h_busy_writer() { # h_busy_writer <file>: appends twice a second until /tmp/stop-busy exists
  rm -f /tmp/stop-busy
  while [ ! -e /tmp/stop-busy ]; do
    printf 'busy %s\n' "$(date +%s%N)" >>"$1"
    sleep 0.5
  done
}

h_fill_inodes() { # h_fill_inodes <filesystem dir> <leave free>: empty files until only that many inodes are left
  python3 -I -c '
import os, sys
root, leave = sys.argv[1], int(sys.argv[2])
folder = os.path.join(root, "filler")
os.mkdir(folder)
for number in range(os.statvfs(root).f_ffree - leave):
    os.close(os.open(os.path.join(folder, str(number)), os.O_CREAT | os.O_WRONLY, 0o600))
' "$1" "$2"
}

h_summary_matches() ( # h_summary_matches <snapshot>: the summary's counts against an independent count
  cd "$1"
  find . -mindepth 1 -path ./.config-backup.json -prune -o -printf '%P\t%y\t%s\0' | python3 -I -c '
import json, os, sys
summary = json.load(open(".config-backup.json"))
entries, size, folders = 0, 0, {}
for record in sys.stdin.buffer.read().split(b"\0"):
    if not record:
        continue
    path, kind, length = record.rsplit(b"\t", 2)
    top = folders.setdefault(os.fsdecode(path.split(b"/")[0]), {"entries": 0, "bytes": 0})
    entries += 1
    top["entries"] += 1
    if kind == b"f":
        size += int(length)
        top["bytes"] += int(length)
found = {"entries": entries, "bytes": size, "folders": folders}
wanted = {key: summary[key] for key in found}
if found != wanted:
    sys.exit("summary says %r, independent count %r" % (wanted, found))
'
)

h_settings_problems() { # stdin: docker-compose.yaml's config as JSON; $1: the container's Env, Cmd and Entrypoint as JSON
  python3 -I -c '
import json, sys
service = json.load(sys.stdin)["services"]["config-backup"]
running = json.loads(sys.argv[1])
env = dict(item.split("=", 1) for item in running["Env"])
# The only settings override.yaml may change, and only downwards.
shortened = {"POLL_SECONDS", "STARTUP_DELAY_SECONDS", "RETRY_SECONDS", "MAX_RUN_SECONDS",
             "MAX_AGE_SECONDS", "HOLD_SECONDS", "SHRINK_ALERT_SECONDS"}
# Stack variables, which each case sets.
stack = {"TZ", "BACKUP_TIME", "BACKUP_ROOT_SETTING"}
problems = []
for key, value in service["environment"].items():
    if key not in env:
        problems.append(key + " is missing")
    elif key in stack or env[key] == value:
        continue
    elif key not in shortened:
        problems.append("%s is %s, not %s as in docker-compose.yaml" % (key, env[key], value))
    elif int(env[key]) > int(value):
        problems.append("%s is %s, longer than %s in docker-compose.yaml" % (key, env[key], value))
if running["Cmd"] != service["command"] or running["Entrypoint"] != service["entrypoint"]:
    problems.append("the script or entrypoint differs from docker-compose.yaml")
print("\n".join(problems))
' "$1"
}

# ─── Docker ──────────────────────────────────────────────────────────────────

volume_name() { printf '%s-%s' "$PROJECT" "$1"; }

compose() { # the stack file plus the test override, under the test's own project name
  docker compose -p "$PROJECT" --env-file "$REPO_ROOT/$TEST_DIR/test.env" \
    -f "$REPO_ROOT/docker-compose.yaml" -f "$REPO_ROOT/$TEST_DIR/override.yaml" "$@"
}
production_config() { # docker-compose.yaml alone, as Portainer reads it
  docker compose -p "$PROJECT" --env-file "$REPO_ROOT/$TEST_DIR/test.env" \
    -f "$REPO_ROOT/docker-compose.yaml" config --format json config-backup
}

hx() { docker exec -i "$HELPER" "$@"; }
in_helper() { # in_helper <h_function> [args...]
  docker exec -i "$HELPER" bash -c "set -euo pipefail"$'\n'"$HELPER_FUNCTIONS"$'\n''"$@"' in_helper "$@"
}
collect_helper_functions() {
  local name
  while IFS= read -r name; do declare -f "$name"; done < <(compgen -A function h_)
}

service_log() { docker logs "$SERVICE" 2>&1; }
log_has() { grep -qF -- "$1" <<<"$(service_log)"; }
check_log() { # check_log <description> <text the log must contain>: on failure shows the lines with its first word
  if log_has "$2"; then
    pass "$1"
  else
    fail "$1"
    grep -F -- "${2%% *}" <<<"$(service_log)" | first_lines 3 | cut -c1-240 | indent || true
  fi
}
log_count() { grep -cF -- "$1" <<<"$(service_log)" || true; }
first_log_line() { grep -m 1 -F -- "$1" <<<"$(service_log)" | cut -c1-240 || true; }
show_log() { service_log | tail -n "${1:-12}" | cut -c1-240 | indent; }
health() { docker container inspect --format '{{if .State.Health}}{{.State.Health.Status}}{{end}}' "$SERVICE" 2>/dev/null; }
is_health() { [ "$(health)" = "$1" ]; }
container_env() { docker container inspect --format '{{range .Config.Env}}{{println .}}{{end}}' "$SERVICE" | sed -n "s/^$1=//p"; }
helper_now() { hx date +%s; }
seconds_left() { echo $(($1 - $(helper_now))); }
is_over() { [ "$(seconds_left "$1")" -lt -3 ]; }
# A night prunes about 12 s after it starts; the estimate of when a hold ends
# can be up to 2 s late. Without this margin a slow machine would turn a timing
# problem of the test into a retention failure of the service.
expect_hold_through_next_run() { # expect_hold_through_next_run <hold end> <snapshot>
  [ "$(seconds_left "$1")" -gt 20 ] || fail "test too slow: the hold on $2 may run out before the next run prunes"
}

state_id() { hx stat -c %i "/v/$1/state.json" 2>/dev/null || echo none; }
snapshot_names() { in_helper h_snapshot_names "/v/$1"; }
has_partial() { hx test -e "/v/$1/.partial"; }

# A docker kill issued from here arrives tens of milliseconds after the
# helper sees a condition, longer than some windows last. A one-off
# privileged container watches instead and freezes the service's own cgroup
# within microseconds; docker kill then ends the frozen process at that exact
# point (and, being a kill through Docker, keeps the restart policy from
# starting it again before the checks).
freeze_service_when() { # freeze_service_when <seconds> <command...>: prints frozen, timeout or no-cgroup-v2
  local id
  id="$(docker container inspect --format '{{.Id}}' "$SERVICE")"
  docker run --rm --privileged --cgroupns=host --network none --label "$LABEL=1" \
    -v "$(volume_name bak):$BAK" "$HELPER_IMAGE" \
    bash -c "set -euo pipefail"$'\n'"$HELPER_FUNCTIONS"$'\n''h_freeze_when "$@"' freeze "$id" "$@"
}

network_view() { # interfaces other than loopback that are up, and IPv4 routes, inside the service
  # shellcheck disable=SC2016 # expanded by the service's shell
  docker exec "$SERVICE" sh -c 'for i in /sys/class/net/*/operstate; do n="${i%/operstate}"; n="${n##*/}"; [ "$n" = lo ] || [ "$(cat "$i")" = down ] || echo "$n is up"; done; tail -n +2 /proc/net/route'
}

stop_service() { # removes the service container, which this test created
  if [ "$(docker container inspect --format '{{index .Config.Labels "com.docker.compose.project"}}' "$SERVICE" 2>/dev/null)" = "$PROJECT" ]; then
    docker rm -f "$SERVICE" >/dev/null
  fi
}

# ─── Hardening: the container under test has production's flags ─────────────

readonly EXPECTED_FLAGS='python:3.13-alpine|0:0|true|["ALL"]|none|["no-new-privileges:true"]|536870912|64|false|{"/tmp":""}|unless-stopped'
readonly EXPECTED_CAPABILITIES='CHOWN DAC_OVERRIDE FOWNER FSETID'
# CAP_CHOWN, CAP_DAC_OVERRIDE, CAP_FOWNER and CAP_FSETID: bits 0, 1, 3 and 4.
readonly EXPECTED_KERNEL='CapPrm:0000001b|CapEff:0000001b|CapBnd:0000001b|NoNewPrivs:1|Seccomp:2'

container_flags() {
  docker container inspect --format '{{.Config.Image}}|{{.Config.User}}|{{.HostConfig.ReadonlyRootfs}}|{{json .HostConfig.CapDrop}}|{{.HostConfig.NetworkMode}}|{{json .HostConfig.SecurityOpt}}|{{.HostConfig.Memory}}|{{.HostConfig.PidsLimit}}|{{.HostConfig.Privileged}}|{{json .HostConfig.Tmpfs}}|{{.HostConfig.RestartPolicy.Name}}' "$SERVICE"
}
container_capabilities() {
  docker container inspect --format '{{range .HostConfig.CapAdd}}{{println .}}{{end}}' "$SERVICE" | sed '/^$/d; s/^CAP_//' | LC_ALL=C sort | tr '\n' ' ' | sed 's/ $//'
}
container_mounts() {
  docker container inspect --format '{{range .Mounts}}{{println .Destination .Type .Name .RW}}{{end}}' "$SERVICE" | sed '/^$/d' | LC_ALL=C sort | tr '\n' ';'
}
kernel_view() { # what the kernel says about the service's main process
  docker exec "$SERVICE" cat /proc/1/status |
    awk '/^(CapPrm|CapEff|CapBnd|NoNewPrivs|Seccomp):/ { value = $2; if (length(value) == 16) value = substr(value, 9); printf "%s%s:%s", separator, substr($1, 1, length($1) - 1), value; separator = "|" }'
}

flag_problems() { # flag_problems <source volume> <backup volume>: empty when docker container inspect matches production
  local mounts
  mounts="/backup volume $(volume_name "$2") true;/source volume $(volume_name "$1") false;"
  [ "$(container_flags)" = "$EXPECTED_FLAGS" ] || echo "flags are $(container_flags)"
  [ "$(container_capabilities)" = "$EXPECTED_CAPABILITIES" ] || echo "capabilities are $(container_capabilities)"
  [ "$(container_mounts)" = "$mounts" ] || echo "mounts are $(container_mounts)"
}

settings_problems() { # empty when every setting is production's, or a shorter time
  printf '%s' "$PRODUCTION_CONFIG" | in_helper h_settings_problems \
    "$(docker container inspect --format '{"Env": {{json .Config.Env}}, "Cmd": {{json .Config.Cmd}}, "Entrypoint": {{json .Config.Entrypoint}}}' "$SERVICE")"
}

verify_hardening() { # after every start: any difference from production fails the run
  local problems
  starts=$((starts + 1))
  problems="$(flag_problems "$@"; settings_problems)"
  if [ -n "$problems" ]; then
    fail "start $starts differs from production:"
    printf '%s\n' "$problems" | indent
  fi
}

# ─── Starting the service and waiting for runs ───────────────────────────────

start_service() { # start_service <source volume> <backup volume> [NAME=value...]: a fresh container
  local source="$1" backup="$2" setting
  shift 2
  state_before="$(state_id "$backup")"
  (
    export CB_TEST_SOURCE_VOLUME CB_TEST_BACKUP_VOLUME
    CB_TEST_SOURCE_VOLUME="$(volume_name "$source")"
    CB_TEST_BACKUP_VOLUME="$(volume_name "$backup")"
    for setting in "$@"; do export "${setting?}"; done
    quiet compose up -d --force-recreate config-backup
  )
  published_seen=0
  failed_seen=0
  verify_hardening "$source" "$backup"
}

restart_service() { # restart_service <source volume> <backup volume>: the same container again, as after a crash
  published_seen="$(log_count ' PUBLISHED: ')"
  failed_seen="$(log_count ' FAILED: ')"
  docker start "$SERVICE" >/dev/null
  verify_hardening "$1" "$2"
}

zone() { # zone <offset hours>: a POSIX TZ whose local time is UTC plus that
  if [ "$1" -ge 0 ]; then echo "TST-$1"; else echo "TST+$((-$1))"; fi
}

start_story() { # start_story [NAME=value...]: the main story's volumes at the story clock
  start_service src bak TZ="$(zone "$story_offset")" CONFIG_BACKUP_TIME="$(in_helper h_due_time "$story_offset")" \
    CONFIG_BACKUP_ROOT=/srv/test/config-snapshots "$@"
}

new_outcome() { # new_outcome <published|failed|any>: more such lines than when last seen
  local published failed
  published="$(log_count ' PUBLISHED: ')"
  failed="$(log_count ' FAILED: ')"
  case "$1" in
    published) [ "$published" -gt "$published_seen" ] ;;
    failed) [ "$failed" -gt "$failed_seen" ] ;;
    *) [ "$published" -gt "$published_seen" ] || [ "$failed" -gt "$failed_seen" ] ;;
  esac
}

run_finished() { # run_finished <backup volume> <state.json inode before the run>
  [ "$(state_id "$1")" != "$2" ] && ! has_partial "$1" && in_helper h_empty_or_missing "/v/$1/.trash"
}

# Waits for the next PUBLISHED (or FAILED) line, then for the run to finish:
# state saved, no .partial, .trash empty. Sets run_outcome, run_snapshot and
# run_seen_at.
await_run_end() { # await_run_end <backup volume> [published|failed|any] [seconds]
  local backup="$1" kind="${2:-any}" limit="${3:-150}" published line
  run_outcome=none
  run_snapshot=""
  if ! wait_until "$limit" new_outcome "$kind"; then
    fail "no run ${kind/any/published or failed} within ${limit}s"
    show_log
    return 0
  fi
  run_seen_at="$(helper_now)"
  published="$(log_count ' PUBLISHED: ')"
  if [ "$published" -gt "$published_seen" ]; then
    run_outcome=published
    line="$(grep -F ' PUBLISHED: ' <<<"$(service_log)" | sed -n "${published}p")"
    run_snapshot="${line#* PUBLISHED: snapshots/}"
    run_snapshot="${run_snapshot%%:*}"
    if ! wait_until 60 run_finished "$backup" "$state_before"; then
      fail "the run published but did not save its state and clean up within 60s"
    fi
  else
    run_outcome=failed
    # A failed run saves its state just after it logs; on a full disk it may not.
    wait_until 5 test "$(state_id "$backup")" != "$state_before" || true
  fi
  published_seen="$published"
  failed_seen="$(log_count ' FAILED: ')"
  state_before="$(state_id "$backup")"
}

# ─── Checks shared by the main story's nights ────────────────────────────────

retention_problems() { # retention_problems <names before prune> <names after> [held...]
  local before="$1" after="$2" expected
  shift 2
  expected="$(printf '%s\n' "$before" | sed '/^$/d' | in_helper h_retained "$KEEP_DAILY" "$KEEP_WEEKLY" "$@")"
  if [ "$expected" != "$after" ]; then
    echo "retention kept the wrong snapshots: missing [$(one_line "$(minus "$expected" "$after")")], unexpected [$(one_line "$(minus "$after" "$expected")")]"
  fi
}

source_problems() { # source_problems <snapshot> [top-level folder left out]
  if [ -n "${2:-}" ]; then
    in_helper h_same_tree "$SRC" "$BAK/snapshots/$1" "$2" || true
  else
    in_helper h_same_tree "$SRC" "$BAK/snapshots/$1" || true
  fi
}

# The checks every published night of the main story passes: exactly one new
# snapshot, the newest; it matches the source (optionally leaving out one
# folder); retention kept exactly what the rule above says, given the
# snapshots that must be held; no earlier snapshot changed; no leftovers. One
# PASS line, or a FAIL line with every problem.
night_report() { # night_report <label> <folder left out, or -> [held snapshot...]
  local label="$1" left_out="$2" actual new newest problems
  shift 2
  actual="$(snapshot_names bak)"
  new="$(minus "$actual" "$story_names")"
  if [ "$run_outcome" != published ] || [ "$(count_lines "$new")" != 1 ]; then
    fail "$label: expected one new snapshot; the run $run_outcome, new entries: [$(one_line "$new")]"
    show_log 6
    story_names="$actual"
    return 0
  fi
  story_new="$new"
  newest="$(printf '%s\n' "$actual" | tail -n 1)"
  [ "$left_out" = - ] && left_out=""
  problems="$(
    [ "$new" = "$newest" ] || echo "the new snapshot $new is not the newest ($newest)"
    [ "$new" = "$run_snapshot" ] || echo "the log names $run_snapshot, but the new folder is $new"
    source_problems "$new" "$left_out"
    retention_problems "$(sorted "$story_names" "$new")" "$actual" "$@"
    in_helper h_ledger_check "$BAK" "$LEDGER/bak" || true
    ! has_partial bak || echo ".partial was left behind"
  )"
  in_helper h_ledger_record "$BAK" "$LEDGER/bak" "$new"
  story_names="$actual"
  if [ -z "$problems" ]; then
    pass "$label: $new published, matches the source${left_out:+ except $left_out}, retention kept the expected $(count_lines "$actual"), earlier snapshots unchanged"
  else
    fail "$label: snapshot $new has problems:"
    printf '%s\n' "$problems" | first_lines 20 | indent
  fi
}

check_bytes_unchanged() { # every earlier snapshot still has its bytes, by checksum
  check_output "$1" in_helper h_ledger_check "$BAK" "$LEDGER/bak" content
}

night() { # the clock moves an hour, then a run
  story_offset=$((story_offset + 1))
  start_story
  await_run_end bak
}

# ─── The main story ──────────────────────────────────────────────────────────

case_hardening() {
  section "0. The container under test runs exactly as production would"
  local problems setting
  problems="$(flag_problems src bak)"
  if [ -z "$problems" ]; then
    pass "docker inspect: python:3.13-alpine, user 0:0, read-only root, cap_drop ALL plus only $EXPECTED_CAPABILITIES, network none, no-new-privileges, 512 MB, 64 pids, not privileged, /source read-only"
  else
    fail "docker container inspect differs from production:"
    printf '%s\n' "$problems" | indent
  fi
  check_output "the script and every setting are docker-compose.yaml's, except times override.yaml shortens" settings_problems_fail
  expect_equal "the kernel's view of the main process: capabilities, no-new-privileges, seccomp" "$(kernel_view)" "$EXPECTED_KERNEL"
  refute "the config folder cannot be written from inside" docker exec "$SERVICE" touch /source/written-by-backup
  refute "the root filesystem cannot be written" docker exec "$SERVICE" touch /written-by-backup
  expect_equal "no network interface but loopback is up, and there is no route" "$(network_view)" ""
  expect_equal "only config-backup was started in the test project" \
    "$(docker ps -a --filter "label=com.docker.compose.project=$PROJECT" --format '{{.Names}}' | tr '\n' ' ')" "$SERVICE "
  expect_equal "Compose created no network and no volume for it" \
    "$(docker network ls -q --filter "label=com.docker.compose.project=$PROJECT")$(docker volume ls -q --filter "label=com.docker.compose.project=$PROJECT")" ""
  for setting in $RELIED_ON; do
    [ "$(container_env "${setting%%=*}")" = "${setting#*=}" ] ||
      fail "${setting%%=*} is $(container_env "${setting%%=*}"); the cases below assume ${setting#*=}"
  done
}
settings_problems_fail() { # fails, printing them, when there are settings problems
  local problems
  problems="$(settings_problems)"
  [ -z "$problems" ] || { printf '%s\n' "$problems"; return 1; }
}

case_first_night() {
  section "1. First night: a complete, exact copy"
  local age
  story_offset=$((story_offset + 1))
  start_story
  case_hardening
  section "1. First night (continued)"
  await_run_end bak
  night_report "first night" -
  first_snapshot="$story_new"
  expect_equal "the names that are not valid UTF-8 are all in the snapshot (and the manifest above matched them byte for byte)" \
    "$(in_helper h_count_non_utf8_names "$BAK/snapshots/$story_new")" "$(in_helper h_count_non_utf8_names "$SRC")"
  expect_equal "the backup folder is private: mode 700, owner root" "$(hx stat -c '%a %u:%g' "$BAK")" "700 0:0"
  age="$(in_helper h_seconds_since_name "$story_new" "$story_offset")"
  check "the snapshot is named by the local time of the run (TZ $(zone "$story_offset") honoured, ${age}s ago)" test "$age" -ge 0 -a "$age" -lt 120
  check_output "the summary's entry and byte counts, overall and per folder, match an independent count" \
    in_helper h_summary_matches "$BAK/snapshots/$story_new"
  check_log "the log counts the fifo and the socket as 2 skipped special files" " 2 special files skipped"
  check "healthy after the run" wait_until 10 is_health healthy
}

case_restore() {
  section "2. Restore one folder with cp -a"
  hx rm -rf /v/scratch/restore
  hx mkdir -p /v/scratch/restore
  hx cp -a "$BAK/snapshots/$first_snapshot/alpha" /v/scratch/restore/alpha
  check_output "alpha copied back with cp -a matches the live alpha entry by entry: kind, mode, owner, group, size, times, link targets, hardlinks, bytes (the fifo and socket are not backed up, by design)" \
    in_helper h_same_tree "$SRC/alpha" /v/scratch/restore/alpha
}

case_second_night() {
  section "3. Second night: unchanged files are shared, changed ones copied"
  local previous="$story_new"
  in_helper h_change_file "$SRC/alpha/config.xml"
  hx chmod 640 "$SRC/alpha/db.sqlite"
  hx chown 1007:1007 "$SRC/alpha/zero-bytes"
  hx sh -c "printf 'added\n' > $SRC/alpha/added.txt && touch -d @1767225600 $SRC/alpha/added.txt"
  in_helper h_with_charlie rm "$SRC/CHARLIE/one/file-1"
  night
  night_report "second night" -
  check_output "every file whose bytes, mode and owner did not change shares its inode with the first snapshot; the changed and added ones do not" \
    in_helper h_link_report "$BAK/snapshots/$previous" "$BAK/snapshots/$story_new" \
    ./alpha/config.xml ./alpha/db.sqlite ./alpha/zero-bytes ./alpha/added.txt
}

case_writer() {
  section "4. A writer changes files during the copy, one of them already linked"
  local previous="$story_new" linked_inode writer result
  linked_inode="$(hx stat -c %i "$BAK/snapshots/$previous/bravo/a-linked.db")"
  in_helper h_change_file "$SRC/bravo/big.bin"
  check_bytes_unchanged "before the run: every earlier snapshot matches its checksums"
  story_offset=$((story_offset + 1))
  start_story
  in_helper h_writer_during_copy "$SRC" "$BAK" "$linked_inode" &
  writer=$!
  await_run_end bak
  wait "$writer" || true
  result="$(hx cat /tmp/writer.result 2>/dev/null || echo none)"
  expect_equal "the writer changed bravo/a-linked.db after the run had hardlinked it to the previous snapshot, then grew big.bin for 3 s while it was read" "$result" linked-then-changed
  night_report "writer night" -
  check_bytes_unchanged "afterwards every earlier snapshot, the previous one included, still matches its checksums"
  expect_equal "the previous snapshot's a-linked.db kept its inode, mode, owner and time" \
    "$(hx stat -c '%i %a %u:%g %Y' "$BAK/snapshots/$previous/bravo/a-linked.db")" \
    "$linked_inode 640 1001:1001 1767225600"
  check "the new snapshot holds the changed a-linked.db in a new inode (mode 604, owner 1002:1003)" \
    test "$(hx stat -c '%a %u:%g' "$BAK/snapshots/$story_new/bravo/a-linked.db")" = "604 1002:1003" \
    -a "$(hx stat -c %i "$BAK/snapshots/$story_new/bravo/a-linked.db")" != "$linked_inode"
}

case_swap() {
  section "5. A folder is swapped for a symlink to another folder during the walk"
  local swapper result
  in_helper h_change_file "$SRC/alpha/hhh-slow.bin"
  story_offset=$((story_offset + 1))
  start_story
  in_helper h_swap_during_walk "$SRC" "$BAK" &
  swapper=$!
  await_run_end bak
  wait "$swapper" || true
  result="$(hx cat /tmp/swap.result 2>/dev/null || echo none)"
  case "$result" in
    between-listing-and-descent) pass "alpha/inner was swapped after the run listed alpha and before it reached inner, then flapped for 3 s" ;;
    after-descent) info "the swap landed after the run had descended into alpha/inner; it then flapped for 3 s" ;;
    *) fail "the swap never happened ($result)" ;;
  esac
  night_report "swap night" -
  expect_equal "alpha/inner in the snapshot is the symlink itself" \
    "$(hx readlink "$BAK/snapshots/$story_new/alpha/inner")" "../bravo/secrets"
  expect_equal "nothing from bravo/secrets appears anywhere under alpha in the snapshot" \
    "$(in_helper h_files_containing "$BAK/snapshots/$story_new/alpha" CANARY)" ""
}

case_kill_during_copy() {
  section "6. The container is killed during the copy"
  local before="$story_names"
  in_helper h_change_file "$SRC/bravo/big.bin"
  story_offset=$((story_offset + 1))
  start_story
  if ! in_helper h_wait 120 test -d "$BAK/.partial/bravo"; then
    fail "the run never reached bravo"
    return 0
  fi
  docker kill "$SERVICE" >/dev/null
  check "killed mid-run: the half-built tree is in .partial" has_partial bak
  expect_equal "no new or partial snapshot is listed under snapshots/" "$(snapshot_names bak)" "$before"
  check_output "earlier snapshots unchanged" in_helper h_ledger_check "$BAK" "$LEDGER/bak"
  restart_service src bak
  await_run_end bak
  night_report "after the restart" -
}

case_kill_before_publish() {
  section "7. The container is killed after the copy, between summary and rename"
  local before="$story_names" result new
  story_offset=$((story_offset + 1))
  start_story
  result="$(freeze_service_when 120 test -e "$BAK/.partial/.config-backup.json")"
  docker kill "$SERVICE" >/dev/null
  new="$(minus "$(snapshot_names bak)" "$before")"
  if [ "$result" = frozen ] && [ -z "$new" ]; then
    pass "frozen and killed the moment the summary appeared in .partial: nothing is published"
    check "the finished tree waits in .partial with its summary" hx test -e "$BAK/.partial/.config-backup.json"
    restart_service src bak
    await_run_end bak
    night_report "after the restart" -
    check_log "the leftover .partial, summary and all, was removed rather than published" "STARTED: snapshot $story_new"
  else
    skip "could not stop the run between summary and rename ($result${new:+, published $new first})"
    restart_service src bak
    if [ -n "$new" ]; then
      run_outcome=published
      run_snapshot="$new"
    else
      await_run_end bak
    fi
    night_report "the run around the missed kill" -
  fi
  check_bytes_unchanged "earlier snapshots keep their bytes"
}

case_retention() {
  section "8. Retention: 7 daily and the newest of each of the last 4 ISO weeks"
  local seeds pruned
  seeds="$(in_helper h_seed_days_ago "$BAK" "$first_snapshot" "$story_offset" 2 3 5 8 10 15 17 22 29 36 43)"
  story_names="$(sorted "$story_names" "$seeds")"
  info "seeded $(count_lines "$seeds") older snapshots (hardlinked copies) dated 2 to 43 days back"
  hx sh -c "printf 'not json {' > $BAK/state.json"
  night
  night_report "retention night" -
  check_log "a state.json that is not JSON is reported and replaced" "STATE: state.json could not be read"
  expect_equal "... without a crash: the container never restarted" "$(docker container inspect --format '{{.RestartCount}}' "$SERVICE")" 0
  pruned="$(minus "$seeds" "$story_names")"
  info "kept: $(one_line "$story_names")"
  check "seeded snapshots were pruned ($(count_lines "$pruned")) and others kept as weeklies ($(count_lines "$(minus "$seeds" "$pruned")"))" \
    test -n "$pruned" -a -n "$(minus "$seeds" "$pruned")"
}

case_kill_during_prune() {
  section "9. The container is killed while a snapshot is being deleted"
  local huge before after left new result
  huge="$(in_helper h_local_name "$story_offset" 60)"
  in_helper h_seed_huge "$BAK" "$huge" 150000
  story_names="$(sorted "$story_names" "$huge")"
  before="$story_names"
  story_offset=$((story_offset + 1))
  start_story
  result="$(freeze_service_when 180 h_has_entries "$BAK/.trash")"
  docker kill "$SERVICE" >/dev/null
  left="$(in_helper h_count_entries "$BAK/.trash")"
  after="$(snapshot_names bak)"
  new="$(minus "$after" "$before")"
  if [ "$result" != frozen ]; then
    fail "the prune was never caught ($result)"
  elif [ "$left" -le 1 ]; then
    skip "the delete had finished before the freeze landed"
  else
    pass "frozen and killed mid-delete: $((left - 1)) of the old snapshot's 151,151 entries are still in .trash"
  fi
  expect_equal "snapshots/ lists the new snapshot and every earlier one except the one being deleted" \
    "$after" "$(minus "$(sorted "$before" "$new")" "$huge")"
  check_output "every listed snapshot is whole: unchanged since it was published" in_helper h_ledger_check "$BAK" "$LEDGER/bak"
  check_output "the new snapshot matches the source" in_helper h_same_tree "$SRC" "$BAK/snapshots/$new"
  in_helper h_ledger_record "$BAK" "$LEDGER/bak" "$new"
  story_names="$after"
  story_new="$new"
  restart_service src bak
  sleep 5
  expect_equal "after the restart nothing more runs, and the half-deleted tree is still not listed" "$(snapshot_names bak)" "$after"
  check "healthy after the restart" wait_until 10 is_health healthy
}

case_folder_wiped() {
  section "10. One top-level folder wiped: its last good copy is held"
  local kept seeds first_seed next_name
  kept="$story_new"
  in_helper h_with_charlie h_empty_tree "$SRC/CHARLIE"
  night
  hold_wiped_until=$((run_seen_at + $(container_env HOLD_SECONDS)))
  night_report "wiped night (it also empties .trash and finishes the interrupted prune)" - "$kept"
  check_log "the log holds $kept" "HELD: snapshot $kept is kept until"
  check_log "... because $CHARLIE_SHOWN lost more than 50% of its entries" "lost more than 50% of its entries or bytes since: $CHARLIE_SHOWN"
  check "the .trash left by the killed prune is empty" in_helper h_empty_or_missing "$BAK/.trash"
  check "one wiped folder does not make the container unhealthy" wait_until 10 is_health healthy
  sleep 4
  check "... and it stays healthy" is_health healthy
  seeds="$(in_helper h_seed_between "$BAK" "$kept" "$story_new" 6)"
  story_names="$(sorted "$story_names" "$seeds")"
  first_seed="$(printf '%s\n' "$seeds" | sed -n 1p)"
  in_helper h_with_charlie cp -a "$FIXTURE/CHARLIE/." "$SRC/CHARLIE/"
  next_name="$(in_helper h_local_name $((story_offset + 1)))"
  refute "precondition: without its hold, retention would prune $kept at the next run" \
    in_list "$kept" "$(sorted "$story_names" "$next_name" | in_helper h_retained "$KEEP_DAILY" "$KEEP_WEEKLY")"
  expect_hold_through_next_run "$hold_wiped_until" "$kept"
  night
  night_report "next night, hold still running" - "$kept"
  check "$kept survived pruning because it is held" all_kept "$kept"
  check "$first_seed, just after it, was pruned" none_kept "$first_seed"
  wiped_kept="$kept"
}

case_source_shrunk() {
  section "11. The config folder nearly emptied: published, previous held, unhealthy, both clear by themselves"
  local previous seeds alert hold_until healthy_at
  previous="$story_new"
  in_helper h_keep_only "$SRC" top-file.conf top-link
  expect_hold_through_next_run "$hold_wiped_until" "$wiped_kept"
  night
  hold_until=$((run_seen_at + $(container_env HOLD_SECONDS)))
  alert="$(container_env SHRINK_ALERT_SECONDS)"
  night_report "nearly empty night: still published" - "$wiped_kept" "$previous"
  check_log "the log holds $previous because the whole folder lost more than 50%" "HELD: snapshot $previous is kept until"
  check "unhealthy within 15 s" wait_until 15 is_health unhealthy
  check_log "the log says the folder lost more than 50% and names $previous as the last full copy" \
    "UNHEALTHY: the config folder lost more than 50% of its entries or bytes since snapshot $previous, which is kept as the last full copy"
  seeds="$(in_helper h_seed_between "$BAK" "$previous" "$story_new" 6)"
  story_names="$(sorted "$story_names" "$seeds")"
  in_helper h_reset_tree "$SRC" "$FIXTURE"
  if wait_until $((alert + 20)) is_health healthy; then
    healthy_at="$(helper_now)"
    check "healthy again by itself, with nothing set, $((healthy_at - run_seen_at)) s after the shrink (alert: ${alert} s)" \
      test "$((healthy_at - run_seen_at))" -ge "$((alert - 2))"
  else
    fail "still unhealthy $((alert + 20)) s after the shrink"
  fi
  expect_hold_through_next_run "$hold_wiped_until" "$wiped_kept"
  expect_hold_through_next_run "$hold_until" "$previous"
  night
  night_report "next night, both holds still running" - "$wiped_kept" "$previous"
  check "$wiped_kept (held for the wiped folder) and $previous are both still there" all_kept "$wiped_kept" "$previous"
  wait_until 150 is_over "$hold_until" || fail "the hold on $previous never ran out"
  night
  night_report "next night, both holds have run out" -
  check "$wiped_kept and $previous are pruned now that their holds ran out, with nothing set" none_kept "$wiped_kept" "$previous"
}

case_source_empty() {
  section "12. The config folder completely empty: nothing published, unhealthy, recovers once refilled"
  local before="$story_names"
  in_helper h_empty_tree "$SRC"
  story_offset=$((story_offset + 1))
  start_story
  await_run_end bak failed
  expect_equal "the run failed" "$run_outcome" failed
  check_log "the log says the config folder is empty and the snapshots are kept" \
    "FAILED: the config folder is empty, so nothing was copied and the existing snapshots are kept"
  check "unhealthy within 15 s" wait_until 15 is_health unhealthy
  check_log "... with the reason in an UNHEALTHY line" "UNHEALTHY: the last run failed and none has succeeded since: the config folder is empty"
  expect_equal "no snapshot was published or removed" "$(snapshot_names bak)" "$before"
  in_helper h_reset_tree "$SRC" "$FIXTURE"
  await_run_end bak published
  night_report "the retry (hourly; 5 s here) after refilling, with nothing set" -
  check "healthy again" wait_until 15 is_health healthy
}

case_unsettled() {
  section "13. A folder written to all the time never settles"
  local number
  docker exec -d "$HELPER" bash -c "$HELPER_FUNCTIONS"$'\n''h_busy_writer "$1"' busy "$SRC/bravo/app.log"
  for number in 1 2 3; do
    night
    night_report "busy night $number: published anyway" bravo
    check_log "the log names bravo as unsettled" "UNSETTLED: these kept changing throughout the copy and may not be consistent: bravo"
    if [ "$number" -lt 3 ]; then
      check "still healthy after $number unsettled run(s) in a row" wait_until 10 is_health healthy
    else
      check "unhealthy after 3 unsettled runs in a row" wait_until 15 is_health unhealthy
      check_log "the log says bravo kept changing in 3 or more runs in a row" \
        "UNHEALTHY: bravo kept changing throughout the copy in 3 or more runs in a row"
    fi
  done
  hx touch /tmp/stop-busy
  sleep 3
  night
  night_report "quiet night" -
  check "healthy again after a run in which bravo settled" wait_until 15 is_health healthy
}

case_stalled_run() {
  section "14. A run that stops making progress turns unhealthy"
  local stopped_at
  story_offset=$((story_offset + 1))
  start_story
  in_helper h_wait 60 test -d "$BAK/.partial" || fail "the run never started"
  check "healthy while the run makes progress" is_health healthy
  docker kill --signal STOP "$SERVICE" >/dev/null
  stopped_at="$SECONDS"
  if wait_until 25 is_health unhealthy; then
    pass "unhealthy $((SECONDS - stopped_at)) s after the run froze (bound: 3 x POLL_SECONDS plus one healthcheck interval)"
  else
    fail "still healthy 25 s after the run froze"
  fi
  docker kill --signal CONT "$SERVICE" >/dev/null
  check "healthy again once it makes progress" wait_until 15 is_health healthy
  await_run_end bak
  night_report "the resumed run" -
}

case_run_time_limit() {
  section "15. A run longer than MAX_RUN_SECONDS is stopped and counts as failed"
  local before="$story_names"
  story_offset=$((story_offset + 1))
  start_story CB_TEST_MAX_RUN_SECONDS=3
  await_run_end bak failed
  check_log "the log says the run took longer than MAX_RUN_SECONDS" "FAILED: the run took longer than MAX_RUN_SECONDS"
  check "unhealthy, naming the failure" wait_until 15 is_health unhealthy
  expect_equal "nothing was published" "$(snapshot_names bak)" "$before"
  refute "nothing is left in .partial" has_partial bak
  start_story
  await_run_end bak
  night_report "the next run, with the normal limit" -
  check "healthy again" wait_until 15 is_health healthy
}

case_overdue_and_clock() {
  section "16. Overdue, and a clock set back behind the newest snapshot"
  local newest_offset="$story_offset"
  story_offset=$((newest_offset + 3))
  start_story CB_TEST_STARTUP_DELAY_SECONDS=600
  check "with no run possible and the newest snapshot 3 hours old (limit here 2), unhealthy" wait_until 15 is_health unhealthy
  check_log "the log names the newest snapshot as overdue" "UNHEALTHY: the newest snapshot, $story_new, is more than 2 hours old"
  refute "no run started" log_has "STARTED:"
  story_offset=$((newest_offset - 2))
  start_story
  check "with the clock 2 hours behind the newest snapshot, unhealthy" wait_until 15 is_health unhealthy
  check_log "the log says the clock reads earlier than the newest snapshot" "UNHEALTHY: the clock reads earlier than the newest snapshot, $story_new"
  sleep 4
  refute "no run started" log_has "STARTED:"
  expect_equal "no snapshot was added" "$(snapshot_names bak)" "$story_names"
  story_offset=$((newest_offset + 4))
  start_story
  await_run_end bak
  night_report "the clock back to normal" -
  check "healthy again" wait_until 15 is_health healthy
}

case_final() {
  section "17. At the end of the main story: every snapshot kept its bytes"
  check_bytes_unchanged "every remaining snapshot matches the checksums taken when it was published"
}

# ─── Separate setups ─────────────────────────────────────────────────────────

case_same_filesystem() {
  section "18. Backup on the same filesystem as the config folder"
  local name
  in_helper h_small_fixture /v/samefs-src
  expect_equal "precondition: both volumes report the same device" \
    "$(hx stat -c %d /v/samefs-src)" "$(hx stat -c %d /v/samefs-bak)"
  start_service samefs-src samefs-bak TZ=UTC CONFIG_BACKUP_TIME=00:00 CONFIG_BACKUP_ROOT=/srv/test/same-disk
  await_run_end samefs-bak
  name="$(snapshot_names samefs-bak)"
  expect_equal "the snapshot is still taken" "$run_outcome:$(count_lines "$name")" "published:1"
  check_output "... and matches the source" in_helper h_same_tree /v/samefs-src "/v/samefs-bak/snapshots/$name"
  check "unhealthy" wait_until 15 is_health unhealthy
  check_log "the log says it is on the same filesystem and what to do" \
    "UNHEALTHY: the backup folder is on the same filesystem as the config folder, so losing that disk loses both. Point CONFIG_BACKUP_ROOT"
}

case_bad_settings() {
  section "19. A bare word, a relative path, and an empty setting"
  local output
  if output="$(CONFIG_BACKUP_ROOT=backups production_config 2>&1)"; then
    fail "Compose accepted a bare word for CONFIG_BACKUP_ROOT"
  else
    check "Compose rejects the whole file for a bare word, as the README says" grep -q 'undefined volume backups' <<<"$output"
  fi
  start_service src idle-bak TZ=UTC CONFIG_BACKUP_ROOT=./x
  check "relative path: unhealthy" wait_until 15 is_health unhealthy
  check_log "relative path: the log names CONFIG_BACKUP_ROOT, says it is not absolute and what to do" \
    "SETTINGS: CONFIG_BACKUP_ROOT is './x', which is not an absolute path"
  refute "relative path: nothing runs" log_has "STARTED:"
  expect_equal "relative path: nothing written to the backup volume" "$(hx ls -A /v/idle-bak)" ""
  start_service src idle-bak TZ=UTC CONFIG_BACKUP_ROOT=
  check "disabled: healthy" wait_until 15 is_health healthy
  check_log "disabled: the log says snapshots are off and how to turn them on" "DISABLED: CONFIG_BACKUP_ROOT is empty, so no snapshots are taken"
  sleep 7
  check "disabled: still healthy after several polls" is_health healthy
  refute "disabled: nothing runs" log_has "STARTED:"
  expect_equal "disabled: nothing written to the backup volume" "$(hx ls -A /v/idle-bak)" ""
}

case_never_ran() {
  section "20. Enabled, but no snapshot since the container started"
  start_service src idle-bak TZ=UTC CONFIG_BACKUP_ROOT=/srv/test/config-snapshots \
    CB_TEST_MAX_AGE_SECONDS=5 CB_TEST_STARTUP_DELAY_SECONDS=600
  check "healthy at first" wait_until 10 is_health healthy
  check "unhealthy once MAX_AGE_SECONDS (5 s here) passes with no snapshot" wait_until 25 is_health unhealthy
  check_log "the log says no snapshot has been taken since the container started" \
    "UNHEALTHY: no snapshot has been taken in the "
  expect_equal "nothing written to the backup volume" "$(hx ls -A /v/idle-bak)" ""
}

start_small_disk() { # start_small_disk <hours on its clock>
  start_service full-src full-bak TZ="$(zone "$1")" CONFIG_BACKUP_TIME="$(in_helper h_due_time "$1")" \
    CONFIG_BACKUP_ROOT=/srv/test/small-disk
}

case_disk_full() {
  section "21. The backup disk fills up mid-run (free-space floor, MIN_FREE_MB at production's 2048)"
  local first second
  in_helper h_small_fixture /v/full-src 32
  start_small_disk 0
  await_run_end full-bak published
  first="$(snapshot_names full-bak)"
  in_helper h_ledger_record /v/full-bak "$LEDGER/full" "$first"
  info "first snapshot $first on a 2240 MB tmpfs"
  hx sh -c 'head -c 209715200 /dev/zero > /v/full-src/a/new-big.bin && touch -d @1767225600 /v/full-src/a/new-big.bin'
  start_small_disk 1
  await_run_end full-bak failed
  check_log "copying a new 200 MB file crosses the floor mid-copy and the run fails, saying so" \
    "FAILED: the backup disk is down to"
  check_log "... naming MIN_FREE_MB and what to do" "under MIN_FREE_MB (2048 MB), so the copy stopped"
  expect_equal "no partial snapshot is listed" "$(snapshot_names full-bak)" "$first"
  refute ".partial is gone" has_partial full-bak
  check_output "the earlier snapshot is byte for byte unchanged" in_helper h_ledger_check /v/full-bak "$LEDGER/full" content
  check "unhealthy" wait_until 15 is_health unhealthy
  check_log "... with the reason in an UNHEALTHY line" "UNHEALTHY: the last run failed and none has succeeded since: the backup disk is down to"
  hx rm /v/full-src/a/new-big.bin
  await_run_end full-bak published
  second="$(snapshot_names full-bak | tail -n 1)"
  check "with space back, the retry publishes by itself" test "$run_outcome:$second" = "published:$run_snapshot"
  check "healthy again" wait_until 15 is_health healthy
  in_helper h_ledger_record /v/full-bak "$LEDGER/full" "$second"

  section "22. The backup filesystem runs out of space for real (ENOSPC: no inodes left)"
  local before
  before="$(snapshot_names full-bak)"
  # The filler goes under snapshots/, where the service ignores names that are not
  # snapshot names. At the top of the backup folder it would make the folder count
  # as not the service's own, and the run would be refused before the disk ran out.
  in_helper h_fill_inodes /v/full-bak/snapshots 15
  in_helper h_add_files /v/full-src/b/many 40
  start_small_disk 2
  await_run_end full-bak failed
  check_log "the run fails with ENOSPC and says the disk is full" "No space left on device (ENOSPC). The disk is full"
  info "$(first_log_line 'FAILED:')"
  expect_equal "no partial snapshot is listed" "$(minus "$(snapshot_names full-bak)" filler)" "$before"
  refute ".partial is gone" has_partial full-bak
  check_output "earlier snapshots are byte for byte unchanged" in_helper h_ledger_check /v/full-bak "$LEDGER/full" content
  check "unhealthy" wait_until 15 is_health unhealthy
  check_log "... with the reason in an UNHEALTHY line" "UNHEALTHY: the last run failed and none has succeeded since: "
  hx rm -rf /v/full-bak/snapshots/filler
  await_run_end full-bak published
  check_output "once space is freed, the retry publishes a snapshot that matches the source" \
    in_helper h_same_tree /v/full-src "/v/full-bak/snapshots/$run_snapshot"
  check "healthy again" wait_until 15 is_health healthy
}

start_edge() { # start_edge <title> <fixture command...>: a fresh small source on the edge volumes, one run
  section "$1"
  shift
  stop_service
  in_helper h_empty_tree /v/edge-src
  in_helper h_empty_tree /v/edge-bak
  "$@"
  start_service edge-src edge-bak TZ=UTC CONFIG_BACKUP_TIME=00:00 CONFIG_BACKUP_ROOT=/srv/test/edge
  await_run_end edge-bak
}

case_deep_folder() {
  start_edge "23. A folder nested 400 levels deep (any app can make one)" in_helper h_deep_fixture /v/edge-src 400
  if [ "$run_outcome" = published ]; then
    check_output "it is copied and matches the source" in_helper h_same_tree /v/edge-src "/v/edge-bak/snapshots/$run_snapshot"
  else
    fail "the run fails, so no app's config is backed up while that folder exists:"
    first_log_line 'FAILED:' | indent
  fi
}

case_summary_name() {
  start_edge "24. A top-level entry named .config-backup.json (a whole-folder restore that kept the summary)" \
    hx sh -c 'mkdir -p /v/edge-src/app && echo x > /v/edge-src/app/f && echo "{}" > /v/edge-src/.config-backup.json'
  if [ "$run_outcome" = published ]; then
    pass "published anyway"
  elif log_has ".config-backup.json"; then
    pass "the run fails and the log names .config-backup.json, so the cause can be found"
  else
    fail "every run fails, and the log neither names .config-backup.json nor says what to remove:"
    first_log_line 'FAILED:' | indent
  fi
}

case_many_links() {
  start_edge "25. One file under 65,010 names, past ext4's limit of 65,000 links per inode (EMLINK)" \
    in_helper h_many_links /v/edge-src 65010
  if [ "$run_outcome" != published ]; then
    fail "the run fails:"
    first_log_line 'FAILED:' | indent
    return 0
  fi
  check_output "every name is in the snapshot with the right bytes, owner, mode and time" \
    in_helper h_same_entries /v/edge-src "/v/edge-bak/snapshots/$run_snapshot"
  info "the names share $(in_helper h_count_inodes "/v/edge-bak/snapshots/$run_snapshot/links") inodes in the snapshot (one cannot hold them all)"
  start_service edge-src edge-bak TZ="$(zone 1)" CONFIG_BACKUP_TIME="$(in_helper h_due_time 1)" CONFIG_BACKUP_ROOT=/srv/test/edge
  await_run_end edge-bak
  if [ "$run_outcome" = published ]; then
    check_output "next night, when linking to the previous snapshot hits the limit too: every name again" \
      in_helper h_same_entries /v/edge-src "/v/edge-bak/snapshots/$run_snapshot"
  else
    fail "next night, the run fails:"
    first_log_line 'FAILED:' | indent
  fi
}

case_backup_inside_source() {
  section "26. CONFIG_BACKUP_ROOT set to the config folder itself"
  stop_service
  in_helper h_empty_tree /v/edge-src
  in_helper h_small_fixture /v/edge-src
  local before
  before="$(folder_listing edge-src)"
  start_service edge-src edge-src TZ=UTC CONFIG_BACKUP_TIME=00:00 CONFIG_BACKUP_ROOT=/srv/test/config
  await_run_end edge-src any 60
  check "unhealthy" wait_until 15 is_health unhealthy
  check_log "the log says the backup folder is on the same filesystem as the config folder, and what to do" \
    "UNHEALTHY: the backup folder is on the same filesystem as the config folder"
  info "what the run did: $(first_log_line ' PUBLISHED: ')$(first_log_line ' FAILED: ')"
  expect_equal "nothing was written into the config folder, and no owner or mode changed" "$(folder_listing edge-src)" "$before"
}

folder_listing() { # folder_listing <volume>: every entry with its owner, mode, size and time
  # The single quotes are deliberate: $1 is expanded by the sh inside the helper.
  # shellcheck disable=SC2016
  hx sh -c 'cd "$1" && find . -printf "%p %u:%g %m %s %T@\n" | LC_ALL=C sort' sh "/v/$1"
}

failed_runs_at_least() { [ "$(log_count ' FAILED: ')" -ge "$1" ]; }

case_backup_folder_not_its_own() {
  section "27. A backup folder that holds anything else is refused, and nothing is written to it"
  local before
  stop_service
  in_helper h_empty_tree /v/edge-src
  in_helper h_empty_tree /v/edge-bak
  in_helper h_small_fixture /v/edge-src
  hx sh -c 'mkdir /v/edge-bak/photos && echo mine > /v/edge-bak/notes.txt && chown -R 1234:1234 /v/edge-bak && chmod 755 /v/edge-bak'
  before="$(folder_listing edge-bak)"
  start_service edge-src edge-bak TZ=UTC CONFIG_BACKUP_TIME=00:00 CONFIG_BACKUP_ROOT=/srv/test/edge
  await_run_end edge-bak failed
  check_log "the log names the unexpected entries and says to use a new, empty folder" \
    "FAILED: the backup folder holds entries this service did not make (notes.txt, photos), so nothing was written to it. CONFIG_BACKUP_ROOT must be a new, empty folder"
  check "unhealthy" wait_until 15 is_health unhealthy
  check "the hourly retry (5 s here) is refused too" wait_until 30 failed_runs_at_least 2
  expect_equal "after the retry still nothing written, moved, deleted or re-owned there" "$(folder_listing edge-bak)" "$before"

  section "28. Once the backup folder is the service's own, it becomes root's, mode 0700"
  hx rm -rf /v/edge-bak/photos /v/edge-bak/notes.txt
  await_run_end edge-bak published
  expect_equal "owner, group and mode of the backup folder" "$(hx stat -c '%u:%g %a' /v/edge-bak)" "0:0 700"
  check_output "the snapshot matches the source" in_helper h_same_tree /v/edge-src "/v/edge-bak/snapshots/$run_snapshot"
  check "healthy again" wait_until 15 is_health healthy
}

case_config_folder_is_a_snapshot() {
  section "29. CONFIG_ROOT pointed at a snapshot (a quick restore) is refused, and nothing in it changes"
  local snapshot before mountpoint
  snapshot="$(snapshot_names edge-bak | tail -n 1)"
  stop_service
  # A volume that is that snapshot's folder inside the backup volume, as a bind
  # mount of a path under CONFIG_BACKUP_ROOT would be.
  mountpoint="$(docker volume inspect --format '{{.Mountpoint}}' "$(volume_name edge-bak)")"
  docker volume create --label "$LABEL=1" --driver local --opt type=none --opt o=bind \
    --opt device="$mountpoint/snapshots/$snapshot" "$(volume_name snapshot-src)" >/dev/null
  before="$(folder_listing edge-bak)"
  start_service snapshot-src edge-bak TZ=UTC CONFIG_BACKUP_TIME=00:00 CONFIG_BACKUP_ROOT=/srv/test/edge
  check "unhealthy from the first health check" wait_until 15 is_health unhealthy
  check_log "the log says the config folder is that snapshot, and to copy it out with cp -a instead" \
    "UNHEALTHY: the config folder (CONFIG_ROOT) is snapshot $snapshot in the backup folder, so nothing was written. A snapshot must be copied out with cp -a"
  sleep 5
  expect_equal "nothing in the backup folder changed, the snapshot used as the config folder included" \
    "$(folder_listing edge-bak)" "$before"
  stop_service
}

# ─── Setup and cleanup ───────────────────────────────────────────────────────

refuse_foreign_containers() { # never touch a container this test did not create
  local name owner
  for name in "$SERVICE" "$HELPER"; do
    docker container inspect "$name" >/dev/null 2>&1 || continue
    owner="$(docker container inspect --format '{{index .Config.Labels "com.docker.compose.project"}}{{index .Config.Labels "config-backup-test"}}' "$name")"
    case "$owner" in
      "$PROJECT" | 1) ;;
      *)
        echo "A container named $name exists and was not made by this test; stopping without touching anything." >&2
        exit 2
        ;;
    esac
  done
}

remove_test_resources() {
  local volumes
  CB_TEST_SOURCE_VOLUME=unused CB_TEST_BACKUP_VOLUME=unused compose down -v --remove-orphans --timeout 5 >/dev/null 2>&1 || true
  docker rm -f "$HELPER" >/dev/null 2>&1 || true
  volumes="$(docker volume ls -q --filter "label=$LABEL=1")"
  if [ -n "$volumes" ]; then
    # shellcheck disable=SC2086 # one volume name per word
    docker volume rm $volumes >/dev/null
  fi
}

print_result() {
  summary_printed=true
  section "Result"
  echo "$passes passed, $failures failed, $skips skipped, in $((SECONDS / 60))m$((SECONDS % 60))s ($starts container starts, each checked against production's flags)"
}

cleanup() {
  local status=$?
  if [ "$summary_printed" = false ]; then
    print_result
    echo "Stopped early (exit status $status)."
  fi
  if [ "$owns_resources" = false ]; then
    return
  elif [ "$KEEP" = true ]; then
    echo "Kept for inspection: $SERVICE and $HELPER (docker exec -it $HELPER bash; volumes under /v)."
    echo "Remove: docker rm -f $SERVICE $HELPER; docker volume rm \$(docker volume ls -q --filter label=$LABEL=1)"
  else
    remove_test_resources
  fi
}

setup() {
  section "Set up"
  local short spec name
  local -a mounts=()
  docker info >/dev/null
  refuse_foreign_containers
  owns_resources=true
  remove_test_resources
  printf 'FROM python:3.13-alpine\nRUN apk add --no-cache bash coreutils findutils\n' |
    quiet docker build -q -t "$HELPER_IMAGE" --label "$LABEL=helper" -
  while read -r short spec; do
    [ -n "$short" ] || continue
    name="$(volume_name "$short")"
    if [ "$spec" = disk ]; then
      docker volume create --label "$LABEL=1" "$name" >/dev/null
    else
      docker volume create --label "$LABEL=1" --driver local --opt type=tmpfs --opt device=tmpfs --opt "o=$spec" "$name" >/dev/null
    fi
    mounts+=(-v "$name:/v/$short")
  done <<<"$VOLUME_SPECS"
  # The helper also keeps every tmpfs volume mounted: Docker unmounts one, and
  # its contents are lost, when the last container using it stops.
  docker run -d --name "$HELPER" --label "$LABEL=1" --network none "${mounts[@]}" "$HELPER_IMAGE" sleep infinity >/dev/null
  HELPER_FUNCTIONS="$(collect_helper_functions)"
  if LC_ALL=C grep -q $'[\x80-\xff]' <<<"$HELPER_FUNCTIONS"; then
    echo "A helper function holds a byte that is not ASCII; Docker would replace it. Build it with printf instead." >&2
    exit 2
  fi
  PRODUCTION_CONFIG="$(production_config)"
  in_helper h_build_fixture "$FIXTURE"
  in_helper h_reset_tree "$SRC" "$FIXTURE"
  info "fixture: $(in_helper h_count_entries "$SRC") entries, $(in_helper h_count_non_utf8_names "$SRC") of them named with bytes that are not UTF-8, $(hx du -sm "$SRC" | cut -f1) MB on a tmpfs; backups on Docker's ext4 disk"
}

main() {
  trap cleanup EXIT
  trap 'exit 130' INT TERM
  trap 'echo "Aborted at line $LINENO: $BASH_COMMAND" >&2' ERR
  setup
  case_first_night
  case_restore
  case_second_night
  case_writer
  case_swap
  case_kill_during_copy
  case_kill_before_publish
  case_retention
  case_kill_during_prune
  case_folder_wiped
  case_source_shrunk
  case_source_empty
  case_unsettled
  case_stalled_run
  case_run_time_limit
  case_overdue_and_clock
  case_final
  case_same_filesystem
  case_bad_settings
  case_never_ran
  case_disk_full
  case_deep_folder
  case_summary_name
  case_many_links
  case_backup_inside_source
  case_backup_folder_not_its_own
  case_config_folder_is_a_snapshot
  print_result
  if [ "$failures" -gt 0 ]; then exit 1; fi
}

main
