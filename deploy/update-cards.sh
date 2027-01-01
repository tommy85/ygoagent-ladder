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
# one step. Each set holds its name (.version), and a new one also ".trying" until the services have run with it: a run
# that is cut off, by a loss of power for one, leaves a whole set in place, and the next run sees whether it works.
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
    cp "$base/.version" "$root/ENGINE" && install -m 644 "$base/cards.cdb" "$edopro" \
        && python3 "$here/tools/check_scripts.py" --write --cards "$base/cards.cdb" --scripts "$base/script" "$here"/environments/*.json
}
back() {  # the old cards again, if the new ones are in place
    if [ -e "$base/.trying" ]; then swap || return 1; fi
    touch "$base/cards.cdb"  # not tried again by itself for a week
    known || true
}
port() { grep -oE -- "$2[ =][0-9]+" "/etc/systemd/system/$name-$1.service" | head -1 | grep -oE '[0-9]+$'; }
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
finish() {
    trap '' HUP INT TERM  # it ends what it has begun
    trap - ERR
    set +e
    if [ -n "$stopped" ]; then
        systemctl stop "${services[@]}"
        back || note stuck=1
        systemctl start "${services[@]}"
    fi
    resume
    rm -rf "$work"
    [ -e "$base/.trying" ] || rm -rf "$base.new"  # else it holds the old cards, which could not be put back
    [ -n "$complete" ] || note state=failed "step=$step" "detail=${detail:-cut off}" ended=now
}
asked=1
if [ "${1:-}" = --service ]; then
    asked=; [ ! -e "$state/ladder/UPDATE_CARDS" ] || { rm -f "$state/ladder/UPDATE_CARDS"; asked=1; }
fi
exec 9> "/run/lock/$name.lock" && flock -w 7200 9  # one at a time, and not while install.sh runs
step=fetch stopped= complete= work=$(mktemp -d) && chmod 755 "$work"
trap finish EXIT
trap 'detail=${detail:-"line $LINENO: $BASH_COMMAND"}' ERR
leftover
engine=$(port engine YGOPRO_PORT) gateway=$(port gateway --tcp-port) web=$(port web --port) || true
[ -n "$engine" ] && [ -n "$gateway" ] && [ -n "$web" ] || fail "the services do not tell their ports"
[ -s "$base/.version" ] || cp "$root/ENGINE" "$base/.version"
if [ -e "$base/.trying" ] || grep -qs '"state": "running", "step": "restart"' "$state/ladder/cards.json"; then
    step=restart stopped=1  # the last run was cut off while it changed the cards: they stay if the services run with them
    { known && up; } || fail "the services did not start after an update that was cut off"
    stopped= step=fetch
    rm -f "$base/.trying"
fi
resume && paused=
note state=running step=fetch detail= stuck= began=now

# what comes from outside is fetched without rights, and only plain files are taken over
fetched=$work/fetched && install -d -o ladder "$fetched"
active=$work/active
install -d -o ladder "$active"
as_ladder python3 -B "$here/tools/active_pools.py" export "$state/ladder/ladder.sqlite3" "$active"
shopt -s nullglob
rules=("$here"/environments/*.json "$active"/*.json)
shopt -u nullglob
outside() { (cd "$fetched" && as_ladder env HOME="$fetched" GIT_TERMINAL_PROMPT=0 timeout 900 "$@"); }
get_library() { rm -rf "$fetched/library" && outside git clone -q --depth 1 "$library" library; }
get_new() {
    rm -rf "$fetched/new" && outside git clone -q --depth 1 --filter=blob:none --sparse "$new" new \
        && outside git -C new sparse-checkout set --no-cone '/script/*.lua' '/*.cdb'
}
thrice() { "$@" || { sleep 60; "$@"; } || { sleep 60; "$@"; }; }  # a transfer breaks off now and then
thrice get_library || fail "could not fetch $library"
thrice get_new || fail "could not fetch $new"
outside curl -fsSL --retry 3 -D headers -o cards.cdb "$database" || fail "could not fetch $database"
mkdir -p "$work/base/script"
for from in library new/script; do
    find "$fetched/$from" -maxdepth 1 -type f -name '*.lua' -exec cp -t "$work/base/script/" {} + || fail "no scripts in $from"
done
cp "$fetched/cards.cdb" "$work/base/"
chmod -R a+rX "$work/base"
count=$(find "$work/base/script" -name 'c*.lua' | wc -l) rows=$(as_ladder sqlite3 -readonly "$work/base/cards.cdb" 'SELECT COUNT(*) FROM datas' || echo 0)
[ "$count" -gt 13000 ] && [ "$rows" -gt 15000 ] || fail "an incomplete download: $count scripts, $rows cards"
# A newly released card can already be in the season pool while its
# script still has a temporary number. Never add a card to the pool.
as_ladder python3 -I "$here/tools/released_scripts.py" --cards "$work/base/cards.cdb" \
    --scripts "$work/base/script" --pre "$fetched/new" "${rules[@]}" >"$work/released" \
    || fail "could not check released card scripts"
while read -r source target; do
    [[ $source =~ ^[1-9][0-9]{8}$ && $target =~ ^[1-9][0-9]{0,7}$ ]] || fail "invalid release mapping"
    [ ! -e "$work/base/script/c$target.lua" ] || fail "conflicting release mapping"
    cp -- "$work/base/script/c$source.lua" "$work/base/script/c$target.lua"
    echo "released script $source -> $target"
done <"$work/released"
last() { outside git -C "$1" log -1 --format="$2" --abbrev=8; }
scripts="$(last library %h)+$(last new %h) ($({ last library %cs; last new %cs; } | sort | tail -1))"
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
    installed=$(cat "$base/.version")  # commits that changed no script do not change its name
    case $installed in
        "ocgcore $core, scripts "*", cards "*) ;;
        *", scripts "*", cards "*) installed="ocgcore $core, scripts ${installed#*, scripts }" ;;  # the engine was replaced since
        *) installed=$version ;;
    esac
    [ "$installed" = "$(cat "$root/ENGINE")" ] || { echo "$installed" > "$base/.version" && known; }  # the pages show it after the next restart
    scripts=${installed#*, scripts } cards=${installed##*, cards }
    note state=same "scripts_newest=${scripts%, cards *}" "cards_newest=$cards" ended=now
    complete=1
    echo "nothing new: $installed"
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
result=$(cd "$work" && as_ladder timeout -k 10 1800 nice "$node" --no-warnings "$here/tools/try_cards.cjs" "$root/engine" "$base" "$work/base" "$state/ladder" "${rules[@]}" | tail -1) \
    || fail "${result:-the trial gave no result, exit code $?}"
echo "$result"
rm -rf "$base.new"
rsync -a --exclude /script --exclude /cards.cdb "$base/" "$base.new/"  # what else is there stays
rsync -a "$work/base/" "$base.new/"
chown -R root:root "$base.new"
chmod -R a+rX,go-w "$base.new"
echo "$version" > "$base.new/.version"
touch "$base.new/.trying" "$base.new/cards.cdb"  # the time of cards.cdb is that of the last update, or of the last that failed
sync -f "$base.new"  # else a loss of power could keep the exchange and lose the contents

step=wait
note step=wait
drain
install -d -o ladder "$work/recheck"
as_ladder python3 -B "$here/tools/active_pools.py" export "$state/ladder/ladder.sqlite3" "$work/recheck"
diff -qr "$active" "$work/recheck" || fail "the active pool changed during validation"
as_ladder python3 -B "$here/tools/active_pools.py" check "$base.new/cards.cdb" "$active" || fail "the current season would lose scripts"
step=restart
note step=restart
stopped=1
systemctl stop "${services[@]}"
{ swap && known; } || fail "the new cards could not be put in place"
up || fail "the services did not start with the new cards"
stopped= complete=1
rm "$base/.trying"
note state=done updated=now ended=now
echo "$version"
