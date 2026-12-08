#!/bin/bash
# Remove sendmail-discord. Keeps the config and any queued mail unless --purge is given.
set -euo pipefail
[ "$(id -u)" -eq 0 ] || { echo "uninstall.sh: run as root" >&2; exit 1; }

BIN=/usr/sbin/sendmail.discord
SPOOL=/var/spool/sendmail-discord
CONF=/etc/sendmail-discord.conf
# SELinux file contexts must name the real path (Fedora 42+ merged /usr/sbin into /usr/bin)
FC_BIN="$(realpath -m "$(dirname "$BIN")")/sendmail\.discord"

systemctl disable --now sendmail-discord-flush.path sendmail-discord-flush.timer 2>/dev/null || true
rm -f /etc/systemd/system/sendmail-discord-flush.{service,path,timer}
systemctl daemon-reload

if command -v alternatives >/dev/null; then
  alternatives --remove mta "$BIN" 2>/dev/null || true
elif [ "$(readlink -f /usr/sbin/sendmail 2>/dev/null)" = "$(realpath -m "$BIN")" ]; then
  rm -f /usr/sbin/sendmail
fi

if command -v selinuxenabled >/dev/null && selinuxenabled; then
  semanage fcontext -d "$FC_BIN" 2>/dev/null || true
  semanage fcontext -d "$SPOOL(/.*)?" 2>/dev/null || true
fi
rm -f "$BIN"

if [ "${1:-}" = "--purge" ]; then
  rm -rf "$SPOOL" "$CONF"
  echo "sendmail-discord removed, including config and queue."
else
  echo "sendmail-discord removed. Kept $CONF and $SPOOL (use --purge to delete them)."
fi
