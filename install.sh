#!/bin/bash
# Install sendmail-discord as this machine's sendmail. Run as root from the repository directory.
# Safe to re-run: it updates the program and units and leaves an existing config untouched.
set -euo pipefail
[ "$(id -u)" -eq 0 ] || { echo "install.sh: run as root" >&2; exit 1; }
cd "$(dirname "$0")"

BIN=/usr/sbin/sendmail.discord
SPOOL=/var/spool/sendmail-discord
CONF=/etc/sendmail-discord.conf
# SELinux file contexts must name the real path (Fedora 42+ merged /usr/sbin into /usr/bin)
FC_BIN="$(realpath -m "$(dirname "$BIN")")/sendmail\.discord"
UNITS=(sendmail-discord-flush.service sendmail-discord-flush.path sendmail-discord-flush.timer)

python3 -c 'import sys; sys.exit(sys.version_info < (3, 8))' || { echo "install.sh: needs python 3.8+" >&2; exit 1; }

install -m 0755 sendmail_discord.py "$BIN"
install -d -m 0755 "$SPOOL"
install -d -m 1733 "$SPOOL/tmp" "$SPOOL/new"    # anyone may queue, nobody may list or read others' mail
install -d -m 0700 "$SPOOL/failed"
[ -e "$CONF" ] || install -m 0600 sendmail-discord.conf.example "$CONF"
for u in "${UNITS[@]}"; do install -m 0644 "systemd/$u" /etc/systemd/system/; done

# SELinux: callers that run sendmail move into the system mail domain, which may write the mail queue.
if command -v selinuxenabled >/dev/null && selinuxenabled; then
  semanage fcontext -a -t sendmail_exec_t "$FC_BIN" 2>/dev/null \
    || semanage fcontext -m -t sendmail_exec_t "$FC_BIN"
  semanage fcontext -a -t mqueue_spool_t "$SPOOL(/.*)?" 2>/dev/null \
    || semanage fcontext -m -t mqueue_spool_t "$SPOOL(/.*)?"
  restorecon -R "$BIN" "$SPOOL" /etc/systemd/system/sendmail-discord-flush.*
fi

# Become the system's sendmail.
if command -v alternatives >/dev/null; then          # Fedora / RHEL
  alternatives --install /usr/sbin/sendmail mta "$BIN" 30 \
    --slave /usr/lib/sendmail mta-sendmail "$BIN" \
    --slave /usr/bin/mailq mta-mailq "$BIN"
  alternatives --set mta "$BIN"
elif [ ! -e /usr/sbin/sendmail ]; then
  ln -s "$BIN" /usr/sbin/sendmail
elif [ "$(readlink -f /usr/sbin/sendmail)" != "$(realpath -m "$BIN")" ]; then
  echo "install.sh: /usr/sbin/sendmail belongs to another MTA; remove it or link it to $BIN yourself" >&2
fi

systemctl daemon-reload
systemctl enable --now sendmail-discord-flush.path sendmail-discord-flush.timer
echo "sendmail-discord installed. Set the webhook in $CONF, then test:  printf 'Subject: test\n\nhello\n' | sendmail root"
