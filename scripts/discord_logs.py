#!/usr/bin/env python3
"""Forward rotating bot logs to Discord without running inside a trading bot.

First start begins at EOF. Routine logs are skipped. Delivery cursors survive
restarts and advance past forwarded lines only after Discord accepts them.
"""

from __future__ import annotations

import json
import os
import re
import time
import urllib.error
import urllib.request
from pathlib import Path


LOG_LEVEL = re.compile(rb"^\d{2}:\d{2}:\d{2} \[([A-Z]+)\] ")
ALERT_LEVELS = {b"WARNING", b"ERROR", b"CRITICAL"}
FAILURE_MESSAGE = re.compile(rb"\b(?:errors?|fail(?:ed|ure|ures|ing)?|exception|rejected|unreconciled|order_ambiguous|order_rejected|entry_rejected)\b", re.IGNORECASE)
# Suppress single intermediate urllib3 retries; final retry (total=0) and
# subsequent ERROR logs from callers are still forwarded.
TRANSIENT_RETRY_WARNING = re.compile(
    rb"^\d{2}:\d{2}:\d{2} \[WARNING\] urllib3\.connectionpool: Retrying \(Retry\(total=[1-9]\d*,"
)


def redact(text: str) -> str:
    text = re.sub(r"https://(?:\w+\.)?discord(?:app)?\.com/api/webhooks/\S+", "[webhook redacted]", text)
    text = re.sub(r"\b0x[0-9a-fA-F]{64}\b", "[hex secret/hash redacted]", text)
    text = re.sub(
        r"(?i)((?:[\w-]*(?:secret|password|private_key|api_key|passphrase|token)[\w-]*)"
        r"[\"']?\s*[:=]\s*[\"']?)[^\s,\"'}]+", r"\1[redacted]", text,
    )
    text = re.sub(r"(?i)(authorization[\"']?\s*[:=]\s*[\"']?(?:bearer\s+)?)[^\s,\"'}]+", r"\1[redacted]", text)
    return text.replace("```", "'''")


class LogForwarder:
    def __init__(self, sources: dict[str, Path], state_file: Path, webhook_file: Path,
                 warnings_webhook_file: Path | None = None):
        self.sources = sources
        self.state_file = state_file
        self.webhook_file = webhook_file
        self.warnings_webhook_file = warnings_webhook_file
        self.next_request = 0.0
        self.state = json.loads(state_file.read_text()) if state_file.exists() else {}
        for label, path in sources.items():
            if label not in self.state and path.exists():
                stat = path.stat()
                self.state[label] = {"inode": stat.st_ino, "offset": stat.st_size}
        self.save()

    def save(self):
        self.state_file.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.state_file.with_suffix(".tmp")
        temporary.write_text(json.dumps(self.state))
        temporary.replace(self.state_file)

    def batch(self, label: str) -> tuple[str, dict, str] | None:
        path = self.sources[label]
        if not path.exists():
            return None
        cursor = self.state.get(label, {"inode": path.stat().st_ino, "offset": 0})
        # Finish the renamed file before consuming the new active file.
        candidates = [path, *sorted(path.parent.glob(path.name + ".*"))]
        source = next((p for p in candidates if p.stat().st_ino == cursor["inode"]), path)
        with source.open("rb") as stream:
            stat = os.fstat(stream.fileno())
            offset = cursor["offset"] if stat.st_ino == cursor["inode"] else 0
            start = offset if offset <= stat.st_size else 0
            stream.seek(start)
            destination = cursor.get("destination", "errors") if start and cursor.get("forwarding") else None
            batch_destination = None
            lines = []
            size = 0
            while size < 1200:
                before = stream.tell()
                raw = stream.readline(65536)
                if not raw:
                    break
                level = LOG_LEVEL.match(raw)
                line_destination = destination
                if level:
                    line_destination = None
                    if level[1] in ALERT_LEVELS and not (
                        level[1] == b"WARNING" and TRANSIENT_RETRY_WARNING.match(raw)
                    ):
                        line_destination = "errors"
                        if level[1] == b"WARNING" and not FAILURE_MESSAGE.search(raw):
                            line_destination = "warnings"
                if lines and line_destination and line_destination != batch_destination:
                    stream.seek(before)
                    break
                oversized = not raw.endswith(b"\n")
                if oversized:
                    if len(raw) < 65536:
                        stream.seek(before)  # wait for the writer to finish
                        break
                    while raw and not raw.endswith(b"\n"):
                        raw = stream.readline(65536)
                    if not raw and source == path:
                        stream.seek(before)  # wait for the oversized line to finish
                        break
                if not line_destination:
                    destination = None
                    continue
                if oversized:
                    line = "[oversized log line omitted]\n"
                else:
                    # Redact complete lines before clipping; credentials must
                    # never leak across transport chunk boundaries.
                    line = redact(raw.decode(errors="replace"))
                    if len(line.encode("utf-16-le")) // 2 > 1200:
                        line = line[:500] + " [long line truncated]\n"
                units = len(line.encode("utf-16-le")) // 2
                if lines and size + units > 1600:
                    stream.seek(before)
                    break
                lines.append(line)
                size += units
                destination = line_destination
                batch_destination = line_destination
            updated = {"inode": stat.st_ino, "offset": stream.tell(), "forwarding": bool(destination),
                       "destination": destination}
        if lines:
            return f"**TurtleQuant · {label}**\n```text\n{''.join(lines)}\n```", updated, batch_destination
        if source != path:
            self.state[label] = {"inode": path.stat().st_ino, "offset": 0}
            self.save()
        elif updated != cursor:
            self.state[label] = updated
            self.save()
        return None

    def post(self, content: str, destination: str = "errors") -> None:
        time.sleep(max(0, self.next_request - time.monotonic()))
        webhook_file = self.webhook_file
        if destination == "warnings" and self.warnings_webhook_file is not None:
            webhook_file = self.warnings_webhook_file
        webhook = webhook_file.read_text().strip()
        separator = "&" if "?" in webhook else "?"
        request = urllib.request.Request(
            webhook + separator + "wait=true",
            json.dumps({"content": content, "allowed_mentions": {"parse": []}}).encode(),
            {"Content-Type": "application/json", "User-Agent": "TurtleQuant-Logs/1.0"},
        )
        try:
            with urllib.request.urlopen(request, timeout=15) as response:
                # wait=true requires a saved Discord message, not a fire-and-forget 204.
                message = json.load(response)
                if not message.get("id"):
                    raise ValueError("Discord returned no message ID")
                delay = 1.0
                if response.headers.get("X-RateLimit-Remaining") == "0":
                    delay = max(delay, float(response.headers.get("X-RateLimit-Reset-After", "1")))
                self.next_request = time.monotonic() + delay
                print(f"Delivered Discord message {message['id']}", flush=True)
        except urllib.error.HTTPError as exc:
            delay = 30.0
            if exc.code == 429:
                try:
                    delay = max(1, float(json.load(exc).get("retry_after", 30)))
                except (ValueError, TypeError):
                    pass
            self.next_request = time.monotonic() + delay
            # HTTPError includes the credential-bearing URL; never print it.
            raise RuntimeError(f"Discord HTTP {exc.code}; retry after {delay}s") from None

    def forward_once(self):
        for label in self.sources:
            batch = self.batch(label)
            if batch is None:
                continue
            content, cursor, destination = batch
            try:
                self.post(content, destination)
            except Exception as exc:
                print(f"Delivery pending for {label} ({type(exc).__name__})", flush=True)
                self.next_request = max(self.next_request, time.monotonic() + 5)
                continue
            self.state[label] = cursor
            self.save()


def main():
    forwarder = LogForwarder(
        {"LIVE": Path("/logs/live-state/turtlequant-bot.log"),
         "SHADOW": Path("/logs/turtlequant-bot.log")},
        Path(os.getenv("CURSOR_FILE", "/state/cursors.json")),
        Path(os.getenv("DISCORD_LOG_WEBHOOK_FILE", "/run/secrets/discord-msg-webhook")),
        Path(os.getenv("DISCORD_WARNINGS_WEBHOOK_FILE", "/run/secrets/discord-warnings-webhook")),
    )
    print("Forwarding LIVE and SHADOW warnings and errors", flush=True)
    while True:
        forwarder.forward_once()
        time.sleep(5)


if __name__ == "__main__":
    main()
