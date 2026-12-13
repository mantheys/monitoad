#!/bin/sh
# Development helper: copy this checkout to a display over SSH and restart it there.
#   contrib/push.sh root@display /path/to/config.toml
# It runs from the display's /tmp, so a reboot removes it. Ctrl+C or a lost connection stops it.
# SSH holds the ssh command to use, for example SSH="ssh -i key".
set -eu
[ $# -eq 2 ] || { sed -n '2,5s/^# //p' "$0"; exit 2; }
ssh=${SSH:-ssh} host=$1 dir=/tmp/monitoad
root=$(cd "$(dirname "$0")/.." && pwd)

$ssh "$host" "mkdir -p $dir && cat > $dir/config.toml" < "$2"
tar cf - --exclude=__pycache__ -C "$root/src" monitoad |
    $ssh "$host" "rm -rf $dir/new && mkdir $dir/new && tar xf - -C $dir/new &&
        cd $dir/new && python3 -c 'import monitoad.__main__, monitoad.ui.pages'"
exec $ssh "$host" "cd $dir
    [ -f pid ] && grep -q monitoad /proc/\$(cat pid)/cmdline 2>/dev/null && kill \$(cat pid) && sleep 1
    rm -rf app && mv new app && echo \$\$ > pid && cd app && exec python3 -u -m monitoad -v -c ../config.toml run"
