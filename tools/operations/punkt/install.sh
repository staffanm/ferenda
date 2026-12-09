#!/bin/bash
# Install the restricted Punkt access on the production host. Run as root.
# See docs/operating/agent-access.md for the design and for revocation.
#
# The script reads its input files from its own directory:
#   punkt-shell  punkt-ops  restartguard.py (a copy of ferenda/lib/restartguard.py)
#   sshd.conf.proposed  sudoers.proposed  authorized_keys.proposed
#
# A second run is safe. It never replaces or empties an existing admission.lock.
# The key goes in last. Keep your own SSH session open until the end.
set -euo pipefail

SRC="$(cd "$(dirname "$0")" && pwd)"
FINGERPRINT="SHA256:nJUItEowobKHNm3p4hHTC/14RF8RsGTkv8/2lVWN6y8"
CONTROL=/var/lib/ferenda-control
APP_UID=1001    # the application user in the container, staffan on the host
APP_GID=3362    # lagen-nfs

fail() { echo "install: $*" >&2; exit 1; }
step() { echo "== $*"; }
# owner:group:mode:type of a path, without following a link
facts() { stat -c '%u:%g:%a:%F' "$1"; }
expect() { [ "$(facts "$1")" = "$2" ] || fail "$1 is $(facts "$1"), expected $2"; }

step "Check the host before any change"
[ "$(id -u)" = 0 ] || fail "run this as root"
for file in punkt-shell punkt-ops restartguard.py sshd.conf.proposed \
            sudoers.proposed authorized_keys.proposed; do
    [ -f "$SRC/$file" ] && [ ! -L "$SRC/$file" ] || fail "$SRC/$file is missing"
done
for program in /usr/bin/python3 /usr/bin/docker /usr/bin/findmnt /usr/bin/sudo \
               /usr/sbin/sshd /usr/sbin/visudo /usr/sbin/useradd; do
    [ -x "$program" ] || fail "$program is missing"
done
getent passwd "$APP_UID" >/dev/null || fail "no account has UID $APP_UID"
getent group "$APP_GID" >/dev/null || fail "no group has GID $APP_GID"
ssh-keygen -lf "$SRC/authorized_keys.proposed" | grep -qF "$FINGERPRINT" \
    || fail "the key does not have the fingerprint $FINGERPRINT"
[ "$(grep -c '^[^#]' "$SRC/authorized_keys.proposed")" = 1 ] \
    || fail "authorized_keys.proposed must hold exactly one key"
visudo -cf "$SRC/sudoers.proposed" >/dev/null || fail "sudoers.proposed has a syntax error"
python3 -I -c 'import sys; [compile(open(p).read(), p, "exec") for p in sys.argv[1:]]' \
    "$SRC/punkt-shell" "$SRC/punkt-ops" "$SRC/restartguard.py" \
    || fail "a program does not compile"
# punkt-ops refuses a control directory that is not on local ext4
[ -L "$CONTROL" ] && fail "$CONTROL is a link"
probe="$CONTROL"; [ -e "$probe" ] || probe=/var/lib
[ "$(findmnt -rn -o FSTYPE -T "$probe")" = ext4 ] || fail "$probe is not on ext4"
# every parent that punkt-ops checks must be a root-owned, non-writable directory
for dir in / /var /var/lib /usr /usr/local /etc /etc/ssh; do
    [ -d "$dir" ] && [ ! -L "$dir" ] || fail "$dir is not a directory"
    [ "$(stat -c %u "$dir")" = 0 ] || fail "$dir is not owned by root"
    [ $(( 0$(stat -c %a "$dir") & 022 )) = 0 ] || fail "$dir is writable by group or other"
done

step "Install the programs"
install -d -o root -g root -m 0755 /usr/local/libexec
install -o root -g root -m 0755 "$SRC/punkt-shell" /usr/local/libexec/punkt-shell
install -o root -g root -m 0755 "$SRC/punkt-ops" /usr/local/libexec/punkt-ops
install -o root -g root -m 0755 "$SRC/restartguard.py" /usr/local/libexec/punkt-guard
install -d -o root -g root -m 0755 /etc/punkt /etc/punkt/docker
[ -e /etc/punkt/docker/config.json ] || echo '{}' > /etc/punkt/docker/config.json
chown root:root /etc/punkt/docker/config.json
chmod 0644 /etc/punkt/docker/config.json

step "Prepare the control directory"
[ -e "$CONTROL" ] || install -d -o root -g root -m 0755 "$CONTROL"
[ -e "$CONTROL/writers" ] \
    || install -d -o "$APP_UID" -g "$APP_GID" -m 0770 "$CONTROL/writers"
# Never replace or empty an existing lock: its content can be a live barrier.
[ -e "$CONTROL/admission.lock" ] \
    || install -o root -g "$APP_GID" -m 0660 /dev/null "$CONTROL/admission.lock"
expect "$CONTROL" "0:0:755:directory"
expect "$CONTROL/writers" "$APP_UID:$APP_GID:770:directory"
case "$(facts "$CONTROL/admission.lock")" in
    "0:$APP_GID:660:regular file"|"0:$APP_GID:660:regular empty file") ;;
    *) fail "$CONTROL/admission.lock is $(facts "$CONTROL/admission.lock")" ;;
esac
[ -s "$CONTROL/admission.lock" ] \
    && echo "   note: admission.lock is not empty; a restart barrier is active"
[ -n "$(ls -A "$CONTROL/writers")" ] \
    && echo "   note: writers/ holds registrations; a writer runs or was interrupted"

step "Create the account"
install -d -o root -g root -m 0755 /var/empty
install -d -o root -g root -m 0555 /var/empty/punkt
if ! getent passwd punkt >/dev/null; then
    useradd --system --user-group --no-create-home --home-dir /var/empty/punkt \
            --shell /usr/local/libexec/punkt-shell punkt
fi
passwd --lock punkt >/dev/null
[ "$(getent passwd punkt | cut -d: -f6,7)" = "/var/empty/punkt:/usr/local/libexec/punkt-shell" ] \
    || fail "the punkt account has a different home directory or shell"
[ "$(id -Gn punkt)" = punkt ] || fail "the punkt account has extra groups: $(id -Gn punkt)"

step "Install the SSH policy"
install -o root -g root -m 0644 "$SRC/sshd.conf.proposed" /etc/ssh/sshd_config.d/00-punkt.conf
if ! sshd -t; then
    rm -f /etc/ssh/sshd_config.d/00-punkt.conf
    fail "sshd refuses the configuration; I removed 00-punkt.conf again"
fi
policy="$(sshd -T -C user=punkt,host=lagen.nu,addr=127.0.0.1)"
for line in "forcecommand /usr/local/libexec/punkt-shell" \
            "authorizedkeysfile /etc/ssh/authorized_keys/punkt" \
            "authenticationmethods publickey" "passwordauthentication no" \
            "disableforwarding yes" "permittty no" "permituserrc no" \
            "permituserenvironment no"; do
    if ! grep -qixF "$line" <<<"$policy"; then
        rm -f /etc/ssh/sshd_config.d/00-punkt.conf
        fail "the effective SSH policy for punkt lacks '$line'; I removed 00-punkt.conf again"
    fi
done
# python -I does not stop loader variables such as LD_PRELOAD
if grep -i '^acceptenv ' <<<"$policy" | grep -qivE '^acceptenv (LANG|LC_\*)$'; then
    rm -f /etc/ssh/sshd_config.d/00-punkt.conf
    fail "sshd accepts more than LANG and LC_* from the client; I removed 00-punkt.conf again"
fi

step "Install the sudo policy"
install -o root -g root -m 0440 "$SRC/sudoers.proposed" /etc/sudoers.d/punkt
if ! visudo -c >/dev/null; then
    rm -f /etc/sudoers.d/punkt
    fail "visudo refuses the full policy; I removed /etc/sudoers.d/punkt again"
fi

step "Check the root helper with a read-only status call"
/usr/local/libexec/punkt-ops status >/dev/null \
    || fail "punkt-ops status fails; see 'journalctl -t punkt-ops'. The key is not installed."

step "Install the key and reload sshd"
install -d -o root -g root -m 0755 /etc/ssh/authorized_keys
install -o root -g root -m 0644 "$SRC/authorized_keys.proposed" /etc/ssh/authorized_keys/punkt
# With socket activation the service can be inactive; it then reads the new
# configuration when it starts.
if command -v systemctl >/dev/null && systemctl is-active --quiet ssh.service; then
    systemctl reload ssh.service
fi

step "Done"
sudo -l -U punkt
cat <<'EOF'

Punkt can now use: status, restart nginx, restart matomo, and any other
command, which runs in a shell in the ferenda container as the app user.
'restart ferenda' stays refused until the new image runs with the control mount.
After that deploy, check the mount with:

  python3 -I -c 'import runpy; o = runpy.run_path("/usr/local/libexec/punkt-ops"); o["validate_guard"](o["containers"]()["ferenda"])'
EOF
