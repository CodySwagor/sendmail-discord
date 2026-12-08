#!/usr/bin/python3 -I
"""sendmail-discord: a sendmail-compatible drop-in that forwards local system mail to a Discord webhook.

Programs (cron, smartd, mdadm, mailx, ...) run `/usr/sbin/sendmail` as usual. This program
accepts that interface, writes the message to a spool directory and exits. It never touches
the network in that path, so confined callers (SELinux) and offline moments lose nothing.

    sendmail.discord [sendmail flags] [recipients]   queue one message read from stdin
    sendmail.discord --flush                        deliver queued messages (run by systemd)
    sendmail.discord -bp | mailq                    show the queue

Standard library only.
"""
import configparser
import email
import email.policy
import email.utils
import html
import json
import os
import re
import socket
import sys
import time
import urllib.error
import urllib.request
import uuid
from datetime import datetime, timezone

try:
    import fcntl
except ImportError:  # Windows (tests only)
    fcntl = None

VERSION = "1.0.0"
CONF = os.environ.get("SENDMAIL_DISCORD_CONF", "/etc/sendmail-discord.conf")
DEFAULT_SPOOL = "/var/spool/sendmail-discord"
USER_AGENT = f"sendmail-discord/{VERSION} (+https://github.com/CodySwagor/sendmail-discord)"
EX_OK, EX_USAGE, EX_TEMPFAIL = 0, 64, 75
BODY_LIMIT = 3900          # embed description max is 4096; leave room for the code fence and note
TITLE_LIMIT = 256
FOOTER_LIMIT = 2048
# sendmail flags whose value may be a separate argument (e.g. "-f root")
FLAGS_WITH_VALUE = set("fFOBNRVXChLpr")


# ---------------------------------------------------------------- config

def load_config(path=CONF):
    """Return dict(spool, webhook_url, username). Unreadable config is fine for queueing."""
    cp = configparser.ConfigParser()
    try:
        with open(path, encoding="utf-8") as f:
            cp.read_file(f)
    except OSError:
        pass
    url = cp.get("discord", "webhook_url", fallback="").strip()
    url_file = cp.get("discord", "webhook_url_file", fallback="").strip()
    if not url and url_file:
        try:
            with open(url_file, encoding="utf-8") as f:
                url = f.read().strip()
        except OSError:
            url = ""
    return {
        "spool": cp.get("spool", "dir", fallback=DEFAULT_SPOOL),
        "webhook_url": url,
        "username": cp.get("discord", "username", fallback="").strip()
                    or socket.gethostname().split(".")[0],
    }


# ---------------------------------------------------------------- sendmail side

def parse_args(argv):
    """Interpret the sendmail flags we care about. Returns (opts, recipients)."""
    opts = {"dot_ends": True, "mode": "queue"}
    rcpts, i = [], 0
    while i < len(argv):
        a = argv[i]
        if a == "--flush":
            opts["mode"] = "flush"
        elif a == "--help":                 # not -h: sendmail uses -h N for the hop count
            opts["mode"] = "help"
        elif a == "--version":
            opts["mode"] = "version"
        elif a == "--":
            rcpts.extend(argv[i + 1:])
            break
        elif a.startswith("-b"):
            mode = a[2:]
            if mode == "p":
                opts["mode"] = "list"
            elif mode not in ("m", ""):     # -bm = deliver mail (the default)
                opts["mode"] = "unsupported"
                opts["flag"] = a
        elif a in ("-i", "-oi"):
            opts["dot_ends"] = False
        elif a.startswith("-o") or a == "-t":
            pass                            # -oXXX options and -t: recipients are irrelevant here
        elif a.startswith("-q"):
            opts["mode"] = "flush"          # sendmail -q = process the queue
        elif a.startswith("-") and len(a) >= 2 and a[1] in FLAGS_WITH_VALUE:
            if len(a) == 2:
                i += 1                      # value is the next argument
        elif a.startswith("-"):
            pass                            # other flags are accepted and ignored
        else:
            rcpts.append(a)
        i += 1
    return opts, rcpts


def read_message(stream, dot_ends=True):
    """Read the message from stdin. Without -i, a line with a single '.' ends input."""
    if not dot_ends:
        return stream.read()
    lines = []
    for line in stream:
        if line.rstrip(b"\r\n") == b".":
            break
        lines.append(line)
    return b"".join(lines)


def queue_message(raw, spool):
    """Maildir-style atomic write: tmp/ then rename into new/."""
    name = f"{time.time_ns()}.{os.getpid()}.{uuid.uuid4().hex[:8]}.eml"
    tmp = os.path.join(spool, "tmp", name)
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(raw)
            f.flush()
            os.fsync(f.fileno())
        os.rename(tmp, os.path.join(spool, "new", name))
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return name


# ---------------------------------------------------------------- message -> Discord

def _text_of(msg):
    part = msg.get_body(preferencelist=("plain", "html"))
    if part is None:
        return ""
    try:
        text = part.get_content()
    except (LookupError, KeyError, ValueError):
        payload = part.get_payload(decode=True) or b""
        text = payload.decode("utf-8", "replace")
    if not isinstance(text, str):
        text = text.decode("utf-8", "replace") if isinstance(text, bytes) else str(text)
    if part.get_content_subtype() == "html":
        text = re.sub(r"(?is)<(script|style).*?</\1>", "", text)
        text = re.sub(r"(?i)<br\s*/?>|</p>|</div>|</tr>", "\n", text)
        text = html.unescape(re.sub(r"<[^>]+>", "", text))
    return text.replace("\r\n", "\n").strip()


def _timestamp(msg):
    try:
        dt = email.utils.parsedate_to_datetime(str(msg["date"]))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).isoformat()
    except (TypeError, ValueError, IndexError):
        return datetime.now(timezone.utc).isoformat()


def build_payload(raw, username):
    """Return (payload_dict, attachment_bytes_or_None) for one raw message."""
    msg = email.message_from_bytes(raw, policy=email.policy.default)
    subject = " ".join(str(msg["subject"] or "").split()) or "(no subject)"
    body = _text_of(msg) or "(empty message)"
    attachment = None
    if len(body) > BODY_LIMIT:
        body = body[:BODY_LIMIT].rstrip() + "\n… (truncated)"
        attachment = raw
    body = body.replace("```", "`​``")          # keep the code fence intact
    sender = str(msg["from"] or "unknown sender")
    rcpt = str(msg["to"] or "")
    footer = f"{sender} → {rcpt}" if rcpt else sender
    embed = {
        "title": subject[:TITLE_LIMIT],
        "description": f"```\n{body}\n```",
        "footer": {"text": footer[:FOOTER_LIMIT]},
        "timestamp": _timestamp(msg),
    }
    if attachment is not None:
        embed["description"] += "\nFull message attached."
    payload = {"username": username[:80], "embeds": [embed], "allowed_mentions": {"parse": []}}
    return payload, attachment


def _request(url, payload, attachment):
    if attachment is None:
        data = json.dumps(payload).encode()
        ctype = "application/json"
    else:
        boundary = uuid.uuid4().hex
        payload = dict(payload, attachments=[{"id": 0, "filename": "message.eml"}])
        data = b"".join([
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"payload_json\"\r\n"
            f"Content-Type: application/json\r\n\r\n".encode(), json.dumps(payload).encode(), b"\r\n",
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"files[0]\"; filename=\"message.eml\"\r\n"
            f"Content-Type: message/rfc822\r\n\r\n".encode(), attachment, b"\r\n",
            f"--{boundary}--\r\n".encode(),
        ])
        ctype = f"multipart/form-data; boundary={boundary}"
    return urllib.request.Request(url, data=data, method="POST",
                                  headers={"Content-Type": ctype, "User-Agent": USER_AGENT})


class Permanent(Exception):
    """Discord rejected the message for good (bad request, unknown webhook)."""


def post(url, payload, attachment, sleep=time.sleep, max_tries=5):
    """POST one message. Retries 429s. Raises Permanent on 4xx, OSError on temporary failure."""
    for _ in range(max_tries):
        try:
            with urllib.request.urlopen(_request(url, payload, attachment), timeout=20):
                return
        except urllib.error.HTTPError as e:
            if e.code == 429:
                try:
                    wait = float(json.loads(e.read() or b"{}").get("retry_after", 1))
                except (ValueError, AttributeError):
                    wait = float(e.headers.get("Retry-After", 1) or 1)
                sleep(min(max(wait, 0.5), 60))
                continue
            if 400 <= e.code < 500:
                raise Permanent(f"HTTP {e.code}: {e.read()[:300]!r}") from e
            raise OSError(f"HTTP {e.code}") from e
    raise OSError("rate limited too many times")


# ---------------------------------------------------------------- flush side

def flush(cfg, sleep=time.sleep, log=lambda m: print(m, file=sys.stderr)):
    """Deliver everything in new/. Returns an exit code (0 = queue empty or all sent)."""
    spool, url = cfg["spool"], cfg["webhook_url"]
    if not url:
        log("no webhook configured (webhook_url / webhook_url_file in %s)" % CONF)
        return EX_TEMPFAIL
    lock = None
    if fcntl is not None:
        lock = open(os.path.join(spool, ".flush.lock"), "w")
        fcntl.flock(lock, fcntl.LOCK_EX)
    new = os.path.join(spool, "new")
    try:
        # Keep re-listing until the queue is empty: systemd ignores path triggers that fire
        # while this service is already running, so mail queued mid-flush is picked up here.
        while True:
            batch = sorted(n for n in os.listdir(new) if n.endswith(".eml"))
            if not batch:
                return EX_OK
            for name in batch:
                path = os.path.join(new, name)
                try:
                    with open(path, "rb") as f:
                        raw = f.read()
                except FileNotFoundError:
                    continue
                payload, attachment = build_payload(raw, cfg["username"])
                try:
                    post(url, payload, attachment, sleep=sleep)
                except Permanent as e:
                    log(f"{name}: rejected, moved to failed/: {e}")
                    os.rename(path, os.path.join(spool, "failed", name))
                    continue
                except OSError as e:
                    log(f"{name}: temporary failure, will retry: {e}")
                    return EX_TEMPFAIL
                os.unlink(path)
                log(f"{name}: delivered")
    finally:
        if lock is not None:
            lock.close()


def list_queue(spool):
    for sub in ("new", "failed"):
        try:
            names = sorted(os.listdir(os.path.join(spool, sub)))
        except OSError as e:
            print(f"{sub}: {e}")
            continue
        print(f"{sub}: {len(names)} message(s)")
        for n in names:
            print(f"  {n}")
    return EX_OK


def main(argv=None):
    opts, _rcpts = parse_args(sys.argv[1:] if argv is None else argv)
    cfg = load_config()
    mode = opts["mode"]
    if os.path.basename(sys.argv[0]) == "mailq":
        mode = "list"
    if mode == "help":
        print(__doc__)
        return EX_OK
    if mode == "version":
        print(f"sendmail-discord {VERSION}")
        return EX_OK
    if mode == "unsupported":
        print(f"sendmail-discord: {opts['flag']} is not supported", file=sys.stderr)
        return EX_USAGE
    if mode == "list":
        return list_queue(cfg["spool"])
    if mode == "flush":
        return flush(cfg)
    raw = read_message(sys.stdin.buffer, opts["dot_ends"])
    try:
        queue_message(raw, cfg["spool"])
    except OSError as e:
        print(f"sendmail-discord: cannot queue message: {e}", file=sys.stderr)
        return EX_TEMPFAIL
    return EX_OK


if __name__ == "__main__":
    sys.exit(main())
