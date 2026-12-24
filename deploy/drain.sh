# Sourced by the scripts that stop the services: no new matches, and wait until the running ones are over.
# Needs $state. Only one of them runs at a time (the lock). The file of their pause says "deploy": an administrator's own
# pause stays as it was, and one that a run left behind when it was cut off is lifted by the next.
paused= detail=
leftover() { [ "$(cat "$state/ladder/PAUSE" 2> /dev/null)" != deploy ] || paused=1; }
drain() {
    local database=$state/ladder/ladder.sqlite3 pause=$state/ladder/PAUSE
    [ -s "$database" ] || return 0
    [ -e "$pause" ] || { echo deploy | runuser -u ladder -- tee "$pause" > /dev/null; paused=1; }
    for _ in $(seq 360); do
        [ "$(runuser -u ladder -- sqlite3 "$database" "SELECT COUNT(*) FROM matches WHERE status='playing'")" = 0 ] && return 0
        sleep 10
    done
    detail="matches are still being played after an hour; nothing was changed, try again later"
    echo "$detail" >&2
    exit 1
}
resume() { [ -z "$paused" ] || [ "$(cat "$state/ladder/PAUSE" 2> /dev/null)" != deploy ] || rm -f "$state/ladder/PAUSE"; }
