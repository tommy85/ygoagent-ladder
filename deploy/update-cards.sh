#!/bin/bash
# Bring the card scripts and the card database to the newest versions, as root:
#   /opt/agent-ladder/ladder/deploy/update-cards.sh
# or, so that a broken connection does not end it, by the file UPDATE_CARDS that the administrator's page leaves.
# The scripts are those of MyCard's official server, which Neos plays our replays with: the library of that server, and
# over it the scripts of the repository of its new cards, as the library's README tells. They are fetched and tried
# while the ladder goes on. Then matchmaking pauses until the running matches are over, and the services restart; if
# they do not come up, the old cards are put back. Without a change nothing is stopped.
# --service, for agent-ladder-cards.service: does it when the administrator asked on the page (the file UPDATE_CARDS),
# or when a week has passed and AUTO_CARDS is there; otherwise it only looks what is new.
# What it found and did stands in cards.json, which the administrator's page shows. Old and new cards change places in
# one step: a run that is cut off, by a loss of power for one, leaves either whole, and the next run tidies up.
set -euo pipefail
here=$(cd "$(dirname "$0")/.." && pwd)
root=${here%/ladder}
name=${root##*/}
state=/var/lib/$name
[ "$here" = "$root/ladder" ] && [ -d "$root/engine" ] && [ -d "$state/ladder" ] || { echo "run the installed copy, below /opt" >&2; exit 1; }
base=$root/engine/resources/current/ygopro/base edopro=$root/engine/resources/current/edopro/databases/cards.cdb
node=/opt/node/bin/node services=("$name"-{engine,gateway,web}.service)
library=https://code.moenext.com/mycard/ygopro-scripts-888.git new=https://code.moenext.com/mycard/pre-release-database-cdb.git
database=https://cdntx.moecube.com/ygopro-database/zh-CN/cards.cdb
. "$here/deploy/drain.sh"
as_ladder() { runuser -u ladder -- "$@"; }
note() {  # key=value ...: into cards.json
    as_ladder python3 -I -c 'import json, os, sys, time
path, pairs = sys.argv[1], [pair.split("=", 1) for pair in sys.argv[2:]]
try: value = json.load(open(path))
except (OSError, ValueError): value = {}
value.update({key: time.time() if text == "now" else text for key, text in pairs})
json.dump(value, open(path + ".new", "w"), ensure_ascii=False); os.replace(path + ".new", path)' "$state/ladder/cards.json" "$@"
}
fail() { detail=$1; echo "$1" >&2; exit 1; }
swap() {  # the cards in place and those beside them change places, in one step
    python3 -I -c 'import ctypes, os, sys
libc, exchange = ctypes.CDLL(None, use_errno=True), 2
if libc.renameat2(-100, os.fsencode(sys.argv[1]), -100, os.fsencode(sys.argv[2]), exchange): sys.exit(os.strerror(ctypes.get_errno()))' "$base" "$base.new"
}
known() {  # what else goes with the cards in place
    install -m 644 "$base/cards.cdb" "$edopro" \
        && python3 "$here/tools/check_scripts.py" --write --cards "$base/cards.cdb" --scripts "$base/script" "$here"/environments/*.json
}
put() { swap && swapped=1 && known && echo "$version" > "$root/ENGINE"; }
back() {
    if [ -n "$swapped" ]; then swap || return 1; swapped=; fi
    touch "$base/cards.cdb"  # not tried again by itself for a week
    echo "$before" > "$root/ENGINE"
    known || true
}
finish() {
    set +e
    if [ -n "$stopped" ]; then
        systemctl stop "${services[@]}"
        back || note stuck=1
        systemctl start "${services[@]}"
    fi
    resume
    rm -rf "$work"
    [ -n "$swapped" ] && [ -z "$complete" ] || rm -rf "$base.new"  # the old cards, if they could not be put back
    [ -n "$complete" ] || note state=failed "step=$step" "detail=${detail:-cut off}" ended=now
}
asked=1
if [ "${1:-}" = --service ]; then
    asked=; [ ! -e "$state/ladder/UPDATE_CARDS" ] || { rm -f "$state/ladder/UPDATE_CARDS"; asked=1; }
fi
exec 9> "/run/lock/$name.lock" && flock -w 7200 9  # one at a time, and not while install.sh runs
step=fetch stopped= swapped= complete= before=$(cat "$root/ENGINE") work=$(mktemp -d) && chmod 755 "$work"
trap finish EXIT
leftover
# the last run was cut off while the services were stopped
! grep -qs '"state": "running", "step": "restart"' "$state/ladder/cards.json" || systemctl start "${services[@]}"
note state=running step=fetch detail= stuck= began=now

# what comes from outside is fetched without rights, and only plain files are taken over
fetched=$work/fetched && install -d -o ladder "$fetched"
outside() { (cd "$fetched" && as_ladder env HOME="$fetched" GIT_TERMINAL_PROMPT=0 timeout 900 "$@"); }
outside git clone -q --depth 1 "$library" library || fail "could not fetch $library"
outside git clone -q --depth 1 --filter=blob:none --sparse "$new" new && outside git -C new sparse-checkout set --no-cone '/script/*.lua' \
    || fail "could not fetch $new"
outside curl -fsSL --retry 3 -D headers -o cards.cdb "$database" || fail "could not fetch $database"
mkdir -p "$work/base/script"
for from in library new/script; do
    find "$fetched/$from" -maxdepth 1 -type f -name '*.lua' -exec cp -t "$work/base/script/" {} +
done
cp "$fetched/cards.cdb" "$work/base/"
chmod -R a+rX "$work/base"
count=$(find "$work/base/script" -name 'c*.lua' | wc -l) rows=$(as_ladder sqlite3 -readonly "$work/base/cards.cdb" 'SELECT COUNT(*) FROM datas' || echo 0)
[ "$count" -gt 13000 ] && [ "$rows" -gt 15000 ] || fail "an incomplete download: $count scripts, $rows cards"
scripts=$(outside git -C library log -1 --format='%h (%cs)' --abbrev=8)
cards=$(date -d "$(grep -i '^last-modified:' "$fetched/headers" | tail -1 | cut -d: -f2-)" +%F)
core=$(cd "$root/engine" && $node -p 'JSON.parse(require("fs").readFileSync("node_modules/koishipro-core.js/package.json")).version')
core_newest=$(outside curl -fsSL --retry 3 https://registry.npmjs.org/koishipro-core.js/latest | python3 -I -c 'import json, sys; print(json.load(sys.stdin)["version"])' || echo "?")
version="ocgcore $core, scripts $scripts, cards $cards"
differences=$(diff -rq "$base/script" "$work/base/script") || [ $? = 1 ] || fail "could not compare the scripts with those in place"
changed=$(grep -c . <<< "$differences" || true)
cards_changed=0
cmp -s "$base/cards.cdb" "$work/base/cards.cdb" || cards_changed=1
note "scripts_newest=$scripts" "cards_newest=$cards" "core=$core" "core_newest=$core_newest" "changed=$changed" "cards_changed=$cards_changed" checked=now
[ "$core" = "$core_newest" ] || echo "note: core $core is installed, $core_newest is on npm; update it in a test copy of the engine first"

if [ "$changed" = 0 ] && [ "$cards_changed" = 0 ]; then
    [ "$before" = "$version" ] || { known && echo "$version" > "$root/ENGINE"; }  # only the number is new, or a run was cut off
    note state=same ended=now
    complete=1
    echo "nothing new: $version"
    exit
fi
if [ -z "$asked" ]; then
    updated=$(stat -c %Y "$base/cards.cdb")
    if [ ! -e "$state/ladder/AUTO_CARDS" ] || [ $(($(date +%s) - updated)) -lt $((6 * 86400 + 43200)) ]; then
        note state=available ended=now
        complete=1
        echo "$changed scripts have changed; not installed now"
        exit
    fi
fi

step=try
note step=try
result=$(cd "$work" && as_ladder timeout -k 10 1800 nice "$node" --no-warnings "$here/tools/try_cards.cjs" "$root/engine" "$base" "$work/base" "$state/ladder" "$here"/environments/*.json | tail -1) \
    || fail "${result:-the trial gave no result, exit code $?}"
echo "$result"
rm -rf "$base.new"
rsync -a --exclude /script --exclude /cards.cdb "$base/" "$base.new/"  # what else is there stays
rsync -a "$work/base/" "$base.new/"
chown -R root:root "$base.new"
chmod -R a+rX,go-w "$base.new"
touch "$base.new/cards.cdb"  # its time is that of the last update, or of the last that failed

port() { grep -oE -- "$2[ =][0-9]+" "/etc/systemd/system/$name-$1.service" | head -1 | grep -oE '[0-9]+$'; }
engine=$(port engine YGOPRO_PORT) gateway=$(port gateway --tcp-port) web=$(port web --port) || true
[ -n "$engine" ] && [ -n "$gateway" ] && [ -n "$web" ] || fail "the services do not tell their ports"
answer() {
    (: < "/dev/tcp/127.0.0.1/$engine") 2> /dev/null && (: < "/dev/tcp/127.0.0.1/$gateway") 2> /dev/null \
        && curl -fs -m 10 -o /dev/null "http://127.0.0.1:$web/api/ladders" || return 1
    for service in "${services[@]}"; do systemctl is-active -q "$service" || return 1; done
}
up() {  # all three run, and still do a little later
    systemctl start "${services[@]}" || return 1
    for _ in $(seq 30); do
        sleep 3
        answer && sleep 3 && answer && return 0
    done
    return 1
}
step=wait
note step=wait
drain
step=restart
note step=restart
stopped=1
systemctl stop "${services[@]}"
{ put && up; } || fail "the services did not start with the new cards"
stopped=
note state=done updated=now ended=now
complete=1
echo "$version"
