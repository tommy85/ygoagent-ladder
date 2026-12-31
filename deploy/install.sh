#!/bin/bash
# Install or update the ladder on this machine, as root:
#   deploy/install.sh PUBLIC_IP GATEWAY_DIR [ENGINE_DIR]
# GATEWAY_DIR: ygo-model-duel-server with the three patches/gateway-*.patch. ENGINE_DIR: the built engine with the two
# patches/engine-*.patch, needed the first time and when one of them changes. docs/deploy.md tells how to prepare both.
# TEST=1 installs a second ladder beside the first, with its own data, keys and engine: the test server. Its names end
# in -test, its pages are on port 8443 and its duels on 6010; it uses the certificate of the first.
# WINDBOT=DIR (made by bots/build-windbot.sh; needs Mono) also installs or updates the sparring partner. Without it an
# installed one stays as it is, and one whose service was disabled stays off.
# Expects Node in /opt/node, certbot in /opt/certbot, nginx and sqlite3. Data and keys are never overwritten.
# ROOMS=N: matches at once. Without it an update keeps the number that is installed; a first install takes 6.
# An update pauses matchmaking, waits for the running matches and backs up the database first.
set -euo pipefail
host=$1 gateway=$2 engine=${3:-}
here=$(cd "$(dirname "$0")/.." && pwd)
name=agent-ladder test= units=(engine gateway web daily cert watch cards windbot)
if [ -n "${TEST:-}" ]; then
    name=agent-ladder-test test=--test units=(engine gateway web cards windbot)
fi
rooms=${ROOMS:-$(sed -n 's/^ExecStart=.*[[:space:]]--max-rooms[[:space:]=]\{1,\}\([0-9][0-9]*\).*/\1/p' "/etc/systemd/system/$name-web.service" 2>/dev/null | head -1 || true)}
rooms=${rooms:-6}
[[ $rooms =~ ^[1-9][0-9]*$ ]] || { echo "ROOMS must be a number above 0: $rooms" >&2; exit 1; }
echo "matches at once: $rooms"
root=/opt/$name state=/var/lib/$name etc=/etc/$name windbot=${WINDBOT:-}
[ -n "$windbot" ] || [ ! -d "$root/windbot" ] || windbot=installed
fill() {
    sed "s/@HOST@/$host/; s/@ROOMS@/$rooms/; s/@TEST@/$test/; s/@WINDBOT@/${windbot:+agent-ladder-windbot.service}/" "$1" | if [ -z "$test" ]; then cat; else
        sed -E '/^# port 80/,$d; s/agent-ladder/agent-ladder-test/g; s#(letsencrypt/live/agent-ladder)-test#\1#; s/ladder_(login|archive|check)/ladder_test_\1/g
            s/\b6009\b/6010/g; s/\b443\b/8443/g; s/\b7711\b/7721/g; s/\b1791([1-5])\b/1792\1/g; s/\b8790\b/8791/g; s/\b8080\b/8081/g'
    fi
}
base=$root/engine/resources/current/ygopro/base
grep -q PVP_TIME_LIMIT_SECONDS "$gateway/pvp/server.py" || {  # else a turn would keep the gateway's own time, not the unit's
    echo "GATEWAY_DIR lacks patches/gateway-turn-time.patch" >&2; exit 1; }
grep -q take_over "$gateway/pvp/server.py" || {  # else who comes again after a broken connection is sent away for up to 40 seconds
    echo "GATEWAY_DIR lacks the current patches/gateway-hold-seats.patch" >&2; exit 1; }
grep -q refreshBeforeQuestion "${engine:-$root/engine}/dist/src/ygopro/ocgcore-worker/ocgcore.js" || {  # the installed one, if none is given
    echo "the engine lacks patches/engine-fresh-figures.patch: prepare one as docs/deploy.md tells and give it as ENGINE_DIR" >&2; exit 1; }
. "$here/deploy/drain.sh"
trap resume EXIT
exec 9> "/run/lock/$name.lock" && flock -w 7200 9  # not while update-cards.sh runs
leftover

id ladder >/dev/null 2>&1 || useradd --system --home-dir "$state" --shell /usr/sbin/nologin ladder
install -d "$root" /var/www/acme
install -d -o root -g ladder -m 750 "$etc"
install -d -o ladder -g ladder -m 750 "$state" "$state"/{engine,gateway,gateway/provisioning,ladder,ladder/backups,ladder/replay-archive}
for secret in pvp admin; do
    [ -s "$etc/$secret.key" ] || openssl rand -hex 32 > "$etc/$secret.key"
done
key=$(cat "$etc/pvp.key")
printf 'PVP_INTERNAL_KEY=%s\nTOURNAMENT_INTERNAL_KEY=%s\nADMIN_API_KEY=%s\n' "$key" "$key" "$key" > "$etc/keys.env"
chown root:ladder "$etc"/* && chmod 640 "$etc"/*

[ -e /opt/node-v24.14.0 ] || ln -s node /opt/node-v24.14.0  # where the gateway's replay builder looks for Node
[ -x "$root/venv/bin/python" ] || python3 -m venv "$root/venv"
"$root/venv/bin/pip" install -q aiohttp==3.14.3 numpy pillow
drain
[ ! -s "$state/ladder/ladder.sqlite3" ] || runuser -u ladder -- sqlite3 "$state/ladder/ladder.sqlite3" ".backup '$state/ladder/backups/before-update-$(date +%F-%H%M%S).sqlite3'"
find "$state/ladder/backups" -name 'before-update-*.sqlite3' -mtime +14 -delete
if [ -n "$engine" ]; then
    rsync -a --delete "$engine/" "$root/engine/"
    version=$(cat "$engine/../ENGINE" 2>/dev/null || echo unknown)
    [ "$(readlink -f "$engine")" = "$(readlink -f "$root/engine")" ] || echo "$version" > "$root/ENGINE"
fi
rsync -a --delete --exclude .git --exclude runtime --exclude .venv "$gateway/" "$root/gateway/"
# DuelFrame publishes its verified data snapshots independently of server releases.
rsync -a --delete --exclude .git --exclude __pycache__ --exclude /web/static/duelframe/ "$here/" "$root/ladder/"
python3 "$root/ladder/tools/build_sdk.py" "$root/ladder/dist/sdk.zip"
[ -z "$windbot" ] || [ "$windbot" = installed ] || rsync -a --delete "$windbot/" "$root/windbot/"
chown -R root:root "$root" && chmod -R go-w "$root" && chmod -R a+rX "$root"
[ -s "$root/ENGINE" ] || echo unknown > "$root/ENGINE"
python3 "$root/ladder/tools/check_scripts.py" --write --cards "$base/cards.cdb" --scripts "$base/script" "$root"/ladder/environments/*.json

for unit in "${units[@]}"; do
    for kind in service timer path; do
        file=$here/deploy/agent-ladder-$unit.$kind
        [ ! -e "$file" ] || fill "$file" > "/etc/systemd/system/$name-$unit.$kind"
    done
done
systemctl daemon-reload

rm -f /etc/nginx/sites-enabled/default
if [ ! -s /etc/letsencrypt/live/agent-ladder/fullchain.pem ]; then
    printf 'server { listen 80 default_server; location /.well-known/acme-challenge/ { root /var/www/acme; } location / { return 404; } }\n' > /etc/nginx/conf.d/agent-ladder.conf
    nginx -t && systemctl reload-or-restart nginx
    /opt/certbot/bin/certbot certonly --non-interactive --agree-tos --register-unsafely-without-email --webroot -w /var/www/acme \
        --cert-name agent-ladder --preferred-profile shortlived --ip-address "$host"
fi
fill "$here/deploy/nginx.conf" > "/etc/nginx/conf.d/$name.conf"
nginx -t && systemctl reload-or-restart nginx

systemctl enable -q nginx "$name"-{engine,gateway,web}.service
systemctl restart "$name"-{engine,gateway,web}.service
systemctl enable -q --now "$name-cards.path"
[ -n "$test" ] || systemctl enable -q --now "$name"-{daily,cert,watch,cards}.timer
# an update leaves a partner alone that was turned off: it may run on another machine, and its key with it
if [ -n "$windbot" ] && { [ "$windbot" != installed ] || systemctl is-enabled -q "$name-windbot.service"; }; then
    if [ ! -s "$etc/windbot.key" ]; then
        new=$(mktemp -u "$state/ladder/key.XXXXXX")
        (cd "$root/ladder" && runuser -u ladder -- env PYTHONDONTWRITEBYTECODE=1 "$root/venv/bin/python" -m ladder_server --data "$state/ladder" sparring WindBot --key-file "$new") \
            || { rm -f "$new"; exit 1; }
        install -o root -g ladder -m 640 "$new" "$etc/windbot.key" && rm "$new"
    fi
    systemctl enable -q "$name-windbot.service" && systemctl restart "$name-windbot.service"
fi
systemctl --no-pager --plain list-units "$name-*"
