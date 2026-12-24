#!/bin/bash
# Bring the card scripts and the card database to the newest versions, as root:
#   /opt/agent-ladder/ladder/deploy/update-cards.sh
# The scripts are those of MyCard's official server, which Neos plays our replays with: the library of that server, and
# over it the scripts of the repository of its new cards, as the library's README tells. They are fetched and tried
# while the ladder goes on. Then matchmaking pauses until the running matches are over, and the services restart; if
# they do not come up, the old cards are put back. Without a change nothing is stopped.
# --service, for agent-ladder-cards.service: does it when the administrator asked on the page (the file UPDATE_CARDS),
# or when a week has passed and AUTO_CARDS is there; otherwise it only looks what is new.
# What it found and did stands in cards.json, which the administrator's page shows.
set -euo pipefail
here=$(cd "$(dirname "$0")/.." && pwd)
root=${here%/ladder}
name=${root##*/}
state=/var/lib/$name
[ "$here" = "$root/ladder" ] && [ -d "$root/engine" ] && [ -d "$state/ladder" ] || { echo "run the installed copy, below /opt" >&2; exit 1; }
base=$root/engine/resources/current/ygopro/base edopro=$root/engine/resources/current/edopro/databases/cards.cdb
node=/opt/node/bin/node services=$(echo "$name"-{engine,gateway,web}.service)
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
asked=1
if [ "${1:-}" = --service ]; then
    asked=; [ ! -e "$state/ladder/UPDATE_CARDS" ] || { rm -f "$state/ladder/UPDATE_CARDS"; asked=1; }
fi
exec 9> "/run/lock/$name.lock" && flock -w 7200 9  # one at a time, and not while install.sh runs
step=fetch stopped= detail= work=$(mktemp -d) && chmod 755 "$work"
finish() {
    local code=$?
    [ -z "$stopped" ] || systemctl start $services
    resume
    rm -rf "$work" "$base.new"
    [ "$code" = 0 ] || note state=failed "step=$step" "detail=$detail" ended=now
}
trap finish EXIT
note state=running step=fetch detail= began=now
fetch() { curl -fsSL --retry 3 -m 600 "$@"; }
export GIT_TERMINAL_PROMPT=0

timeout 900 git clone -q --depth 1 "$library" "$work/library"
timeout 900 git clone -q --depth 1 --filter=blob:none --sparse "$new" "$work/new"
git -C "$work/new" sparse-checkout set --no-cone '/script/*.lua'
mkdir -p "$work/base/script"
cp "$work"/library/*.lua "$work/base/script/"
cp "$work"/new/script/*.lua "$work/base/script/"
fetch -D "$work/headers" -o "$work/base/cards.cdb" "$database"
scripts=$(git -C "$work/library" log -1 --format='%h (%cs)' --abbrev=8)
cards=$(date -d "$(grep -i '^last-modified:' "$work/headers" | tail -1 | cut -d: -f2-)" +%F)
chmod -R a+rX "$work/base"
detail="incomplete download"
[ "$(find "$work/base/script" -name 'c*.lua' | wc -l)" -gt 13000 ] && [ "$(sqlite3 "$work/base/cards.cdb" 'SELECT COUNT(*) FROM datas')" -gt 15000 ]
detail=
core=$(cd "$root/engine" && $node -p 'JSON.parse(require("fs").readFileSync("node_modules/koishipro-core.js/package.json")).version')
core_newest=$(fetch https://registry.npmjs.org/koishipro-core.js/latest | python3 -I -c 'import json, sys; print(json.load(sys.stdin)["version"])' || echo "?")
changed=$(diff -rq "$base/script" "$work/base/script" | wc -l || true)
cards_changed=0
cmp -s "$base/cards.cdb" "$work/base/cards.cdb" || cards_changed=1
note "scripts_newest=$scripts" "cards_newest=$cards" "core=$core" "core_newest=$core_newest" "changed=$changed" "cards_changed=$cards_changed" checked=now
[ "$core" = "$core_newest" ] || echo "note: core $core is installed, $core_newest is on npm; update it in a test copy of the engine first"

if [ "$changed" = 0 ] && [ "$cards_changed" = 0 ]; then
    echo "ocgcore $core, scripts $scripts, cards $cards" > "$root/ENGINE"
    note state=same ended=now
    echo "nothing new: $(cat "$root/ENGINE")"
    exit
fi
if [ -z "$asked" ]; then
    updated=$(stat -c %Y "$base/cards.cdb")
    if [ ! -e "$state/ladder/AUTO_CARDS" ] || [ $(($(date +%s) - updated)) -lt $((6 * 86400 + 43200)) ]; then
        note state=available ended=now
        echo "$changed scripts have changed; not installed now"
        exit
    fi
fi

step=try
note step=try
detail=$(cd "$work" && as_ladder nice "$node" --no-warnings "$here/tools/try_cards.cjs" "$root/engine" "$base" "$work/base" "$state/ladder" "$here"/environments/*.json | tail -1) \
    || { echo "$detail" >&2; exit 1; }
echo "$detail"
rsync -a --delete "$work/base/" "$base.new/"
chown -R root:root "$base.new"
chmod -R a+rX,go-w "$base.new"
touch "$base.new/cards.cdb"  # its time is that of the last update, or of the last that failed
rm -rf "$base/script.old" "$base/cards.cdb.old"
cp "$root/ENGINE" "$work/ENGINE"

step=wait
note step=wait
drain
step=restart
note step=restart
stopped=1
systemctl stop $services
known() {  # what else goes with the cards in place
    install -m 644 "$base/cards.cdb" "$edopro" && python3 "$here/tools/check_scripts.py" --write --cards "$base/cards.cdb" --scripts "$base/script" "$here"/environments/*.json
}
put() {
    for part in script cards.cdb; do
        mv "$base/$part" "$base/$part.old" || return 1
        mv "$base.new/$part" "$base/$part" || return 1
    done
    known && echo "ocgcore $core, scripts $scripts, cards $cards" > "$root/ENGINE"
}
back() {
    for part in script cards.cdb; do
        [ ! -e "$base/$part.old" ] || { rm -rf "${base:?}/$part"; mv "$base/$part.old" "$base/$part"; }
    done
    touch "$base/cards.cdb"  # not tried again by itself for a week
    cat "$work/ENGINE" > "$root/ENGINE"
    known
}
port=$(grep -o 'YGOPRO_PORT=[0-9]*' "/etc/systemd/system/$name-engine.service" | cut -d= -f2)
up() {
    systemctl start $services
    for _ in $(seq 30); do
        sleep 3
        (: < "/dev/tcp/127.0.0.1/$port") 2> /dev/null && systemctl is-active -q $services && return 0
    done
    return 1
}
if ! { put && up; }; then
    detail="the services did not start with the new cards; the old ones are back"
    echo "$detail" >&2
    systemctl stop $services
    back
    exit 1
fi
stopped=
rm -rf "$base/script.old" "$base/cards.cdb.old" "$base.new"
note state=done updated=now ended=now
cat "$root/ENGINE"
