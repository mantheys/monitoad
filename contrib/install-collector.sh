#!/bin/sh
# Set up monitoad-collect on the server. Run as root, from a folder that holds:
#   monitoad-collect   built with contrib/build-collector.sh
#   display.pub        public SSH key of the display
#   *.key              one API key per file: immich.key, paperless.key, syncthing.key (optional)
# Usage: install-collector.sh NETWORK UID [folders]    for example: install-collector.sh 192.0.2.0/24 5900
# NETWORK is where the display may connect from. UID must be free, also inside containers.
# With "folders", root also measures the folders on every drive once a day, three levels deep.
# It creates one account that can only run monitoad-collect. Running it again updates it.
set -eu
[ "$(id -u)" = 0 ] && { [ $# -eq 2 ] || [ "$*" = "$1 $2 folders" ]; } || { sed -n '2,10s/^# \{0,1\}//p' "$0"; exit 2; }
from=$1 uid=$2 user=monitoad home=/var/lib/monitoad etc=/etc/monitoad
cd "$(dirname "$0")"
case "$from" in *[!0-9a-fA-F.:/,]*) echo "odd network: $from"; exit 2;; esac
[ -s monitoad-collect ] && [ "$(grep -c . display.pub)" = 1 ] || { echo "files missing"; exit 2; }
grep -qE '^ssh-ed25519 [A-Za-z0-9+/=]+( |$)' display.pub || { echo "display.pub is not an ed25519 key"; exit 2; }

python3 -c 'import tomllib' 2>/dev/null || { echo "needs Python 3.11 or newer"; exit 1; }
command -v curl >/dev/null || { echo "needs curl"; exit 1; }

if ! getent passwd "$user" >/dev/null; then
    if getent passwd "$uid" || getent group "$uid" || ps -eo uid= | grep -qx " *$uid"; then
        echo "uid $uid is already in use, nothing changed"; exit 1
    fi
    useradd --uid "$uid" --user-group --no-create-home --home-dir "$home" --shell /bin/sh "$user"
fi

# The account owns only its state folder, so it cannot change its own login rules or keys.
install -d -o root -g root -m 755 "$home" "$home/.ssh"
install -d -o "$user" -g "$user" -m 700 "$home/state"
install -d -o root -g "$user" -m 750 "$etc" "$etc/keys"
install -o root -g root -m 755 monitoad-collect /usr/local/bin/monitoad-collect
printf 'restrict,from="%s",command="/usr/local/bin/monitoad-collect" %s\n' "$from" "$(cat display.pub)" > "$home/.ssh/authorized_keys"
chmod 644 "$home/.ssh/authorized_keys"

for key in immich paperless syncthing; do
    [ -s "$key.key" ] || continue
    install -o root -g "$user" -m 640 "$key.key" "$etc/keys/$key.key"
    rm -f "$key.key"
done
# An update keeps backup_timers and the [groups.*] tables, and rewrites the rest.
keep=$(grep '^backup_timers *= *\[.*\]$' "$etc/collector.toml" 2>/dev/null || true)
groups=$(awk '/^\[/ { g = ($0 ~ /^\[groups\.[a-z0-9-]+\][ \t]*$/) } g' "$etc/collector.toml" 2>/dev/null || true)
{
    printf '[server]\nstate_file = "%s/state/services.json"\n' "$home"
    [ -z "$keep" ] || printf '%s\n' "$keep"
    for key in immich paperless syncthing; do
        [ ! -s "$etc/keys/$key.key" ] || printf '\n[services.%s]\napi_key_file = "%s/keys/%s.key"\n' "$key" "$etc" "$key"
    done
    [ -z "$groups" ] || printf '\n%s\n' "$groups"
} > "$etc/collector.toml"
chown root:"$user" "$etc/collector.toml"
chmod 640 "$etc/collector.toml"

units=/etc/systemd/system
if [ "${3:-}" = folders ]; then
    cat > "$units/monitoad-folders.service" <<EOF
[Unit]
Description=Measure folder sizes for monitoad

[Service]
Type=oneshot
Group=$user
ExecStart=/usr/local/bin/monitoad-collect folders
Nice=19
IOSchedulingClass=idle
# Root, but only to read every folder: no network and no right to change files of others.
CapabilityBoundingSet=CAP_DAC_READ_SEARCH
NoNewPrivileges=yes
PrivateNetwork=yes
EOF
    cat > "$units/monitoad-folders.timer" <<EOF
[Unit]
Description=Measure folder sizes for monitoad every day

[Timer]
OnCalendar=*-*-* 07:00
Persistent=yes

[Install]
WantedBy=timers.target
EOF
    systemctl daemon-reload
    systemctl enable -q --now monitoad-folders.timer
    systemctl start --no-block monitoad-folders.service
    echo "Measuring folder sizes now, in the background"
fi

runuser -u "$user" -- /usr/local/bin/monitoad-collect | python3 -c '
import json, sys
d = json.load(sys.stdin)
for s in d["services"]:
    print(s["name"], s["state"], s["summary"])
print("Backup timers:", ", ".join(b["name"] for b in d["host"]["backups"] or []) or "none found")'
[ ! -e "$units/monitoad-folders.timer" ] ||
    echo "To stop measuring folders: systemctl disable --now monitoad-folders.timer; rm $units/monitoad-folders.*"
echo "Done. To remove it all: userdel $user; rm -r $home $etc /usr/local/bin/monitoad-collect"
