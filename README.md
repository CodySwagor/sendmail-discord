# sendmail-discord

A drop-in `sendmail` for servers that sends local system mail to a Discord channel instead
of a mailbox nobody reads.

Linux tools report problems by mail: `smartd` when a disk starts failing, `mdadm` when a
RAID array degrades, cron when a job prints output, `dnf-automatic` after updates. On a box
without a mail setup, those warnings go nowhere. sendmail-discord takes the place of
`/usr/sbin/sendmail`, so all of them arrive in Discord with no per-tool wiring.

- No mail server, no port 25, nothing listening.
- One Python file, standard library only (Python 3.8+).
- Queued delivery: mail is spooled locally first, so nothing is lost when Discord or the
  network is down. Delivery retries every 5 minutes and honours Discord's rate limits.
- Works with SELinux enforcing: callers only write to the queue and never need network access.

## How it works

```
cron / smartd / mdadm / mailx ──► /usr/sbin/sendmail ──► /var/spool/sendmail-discord/new/
                                  (sendmail.discord)              │
                                                                  ▼
                       sendmail-discord-flush.path (on change) + .timer (every 5 min retry)
                                                                  │
                                                                  ▼
                                     sendmail.discord --flush ──► Discord webhook (one embed per mail)
```

- **Queueing:** `sendmail.discord` accepts the usual sendmail flags (`-t`, `-i`/`-oi`,
  `-f`, `-F`, recipients and so on). It reads the message from stdin and writes it atomically
  into the spool (`tmp/`, then a rename into `new/`). Recipients are ignored: everything
  goes to the one configured channel.
- **Delivery:** each message becomes an embed. The subject is the title and the body sits in
  a code block, so `smartctl` and cron output keep their alignment. The footer shows the
  sender and recipient, and the embed uses the mail's own timestamp. Bodies longer than about
  3,900 characters are truncated and the full message is attached as `message.eml`.
  `@mentions` in mail are never pinged.
- **Errors:**
  - **429 (rate limited):** waits and retries.
  - **5xx or network failure:** leaves the message queued for the next run.
  - **Other 4xx (for example a deleted webhook):** moves the message to `failed/` so one bad
    message can't block the queue.

## Install

Fedora/RHEL is tested. On other distributions the installer links `/usr/sbin/sendmail`
directly if no other MTA owns it.

```sh
git clone https://github.com/CodySwagor/sendmail-discord.git
cd sendmail-discord
sudo ./install.sh
sudoedit /etc/sendmail-discord.conf      # set webhook_url (or webhook_url_file)
printf 'Subject: hello from %s\n\nit works\n' "$(hostname)" | sendmail root
```

The installer:
- Puts the program at `/usr/sbin/sendmail.discord` and makes it the system's `sendmail`
  (and `mailq`) through `alternatives`.
- Creates the spool. `new/` and `tmp/` are mode 1733, so any local user or service can queue
  mail but nobody can list or read other users' messages.
- Installs and enables the flush units.
- Labels the program `sendmail_exec_t` and the spool `mqueue_spool_t` for SELinux.

It's safe to re-run, and it never overwrites an existing config.

Tools that call `mail` instead of `sendmail` (smartd's `-m`, for example) need a `mail`
command. On Fedora, `dnf install s-nail` provides one, and it hands off to `sendmail`.

## Configuration

`/etc/sendmail-discord.conf` (0600, root):

```ini
[discord]
webhook_url = https://discord.com/api/webhooks/...
# or keep the URL in its own file:
# webhook_url_file = /etc/stack/discord-webhook
# username = tycho        # defaults to the short hostname

[spool]
# dir = /var/spool/sendmail-discord
```

## Operating it

```sh
mailq                                         # what's queued and what failed
sudo systemctl start sendmail-discord-flush   # deliver now
journalctl -u sendmail-discord-flush          # delivery log
```

## SELinux

Programs that run a `sendmail_exec_t` binary move into the `system_mail_t` domain, which may
write the mail queue (`mqueue_spool_t`). That path never makes a network connection.
The flush service runs the script through `python3`, so it stays in the ordinary service
domain and can reach HTTPS. With SELinux enforcing, no custom policy module is required.

## Development

```sh
python3 -m unittest discover -s tests -v
```

The tests cover flag parsing, dot-terminated input, atomic queueing, message parsing
(encoded headers, multipart, HTML-only, empty), truncation with attachments, and delivery
against a fake Discord server (success, 429, 5xx and 4xx).

## Uninstall

```sh
sudo ./uninstall.sh           # keeps /etc/sendmail-discord.conf and the queue
sudo ./uninstall.sh --purge   # removes those too
```

## License

MIT
