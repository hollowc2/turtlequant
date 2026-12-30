import importlib.util
import json
from pathlib import Path
from unittest.mock import Mock

import pytest


spec = importlib.util.spec_from_file_location("discord_logs", Path(__file__).parents[1] / "scripts/discord_logs.py")
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


def test_failure_retries_after_restart_and_rotation(tmp_path):
    log = tmp_path / "bot.log"
    log.write_text("old history\n")
    state = tmp_path / "cursors.json"
    forwarder = module.LogForwarder({"LIVE": log}, state, tmp_path / "secret")
    forwarder.post = Mock()
    forwarder.forward_once()
    forwarder.post.assert_not_called()

    with log.open("a") as stream:
        stream.write("03:10:00 [ERROR] bot: order failed\nTraceback: details\n")
    forwarder.post.side_effect = OSError("offline")
    forwarder.forward_once()
    assert json.loads(state.read_text())["LIVE"]["offset"] == len("old history\n")
    log.rename(tmp_path / "bot.log.1")
    log.write_text("03:10:01 [WARNING] bot: retrying\n")
    restarted = module.LogForwarder({"LIVE": log}, state, tmp_path / "secret")
    restarted.post = Mock()
    restarted.forward_once()
    assert "Traceback: details" in restarted.post.call_args.args[0]
    restarted.forward_once()  # advance from drained rotated file
    restarted.forward_once()
    assert "[WARNING] bot: retrying" in restarted.post.call_args.args[0]
    assert restarted.post.call_count == 2


def test_redacts_credentials_and_bounds_unicode_messages(tmp_path):
    log = tmp_path / "bot.log"
    log.touch()
    forwarder = module.LogForwarder({"SHADOW": log}, tmp_path / "state", tmp_path / "secret")
    log.write_text("03:10:00 [ERROR] bot: api_key=hidden Authorization: Bearer hidden "
                   "https://discord.com/api/webhooks/123/hidden 0x" + "a" * 64 + " ``` " + "🐢" * 2000 + "\n")
    content, _ = forwarder.batch("SHADOW")
    assert "hidden" not in content
    assert "0x" + "a" * 64 not in content
    assert len(content.encode("utf-16-le")) // 2 <= 2000
    assert content.count("```") == 2


def test_post_disables_mentions_and_honors_rate_limit(tmp_path, monkeypatch):
    secret = tmp_path / "secret"
    secret.write_text("https://discord.com/api/webhooks/123/private")
    forwarder = module.LogForwarder({}, tmp_path / "state", secret)
    import io
    import urllib.error
    error = urllib.error.HTTPError(secret.read_text(), 429, "limited", {}, io.BytesIO(b'{"retry_after": 12.5}'))
    transport = Mock(side_effect=error)
    monkeypatch.setattr(module.urllib.request, "urlopen", transport)
    monkeypatch.setattr(module.time, "sleep", Mock())
    monkeypatch.setattr(module.time, "monotonic", lambda: 100)
    with pytest.raises(RuntimeError, match="HTTP 429") as exc:
        forwarder.post("hello @everyone")
    assert "private" not in str(exc.value)
    assert forwarder.next_request == 112.5
    request = transport.call_args.args[0]
    assert json.loads(request.data)["allowed_mentions"] == {"parse": []}


def test_waits_for_complete_line_before_redacting(tmp_path):
    log = tmp_path / "bot.log"
    log.touch()
    forwarder = module.LogForwarder({"LIVE": log}, tmp_path / "state", tmp_path / "secret")
    log.write_text("03:10:00 [ERROR] bot: api_key=first")
    assert forwarder.batch("LIVE") is None
    with log.open("a") as stream:
        stream.write("second\n")
    content, _ = forwarder.batch("LIVE")
    assert "first" not in content
    assert "second" not in content
    assert "[redacted]" in content


def test_skips_info_and_saves_cursor_without_posting(tmp_path):
    log = tmp_path / "bot.log"
    log.touch()
    state = tmp_path / "state"
    forwarder = module.LogForwarder({"LIVE": log}, state, tmp_path / "secret")
    forwarder.post = Mock()
    log.write_text("03:10:00 [INFO] httpx: HTTP/2 200 OK\n" * 200)
    forwarder.forward_once()
    forwarder.post.assert_not_called()
    assert json.loads(state.read_text())["LIVE"]["offset"] == log.stat().st_size

    with log.open("a") as stream:
        stream.write("03:10:01 [ERROR] bot: order failed\nTraceback: details\n"
                     "03:10:02 [INFO] bot: next scan\nextra scan details\n")
    forwarder.forward_once()
    content = forwarder.post.call_args.args[0]
    assert "Traceback: details" in content
    assert "next scan" not in content
    assert "extra scan details" not in content


def test_skips_intermediate_urllib3_retry_warnings_only(tmp_path):
    log = tmp_path / "bot.log"
    log.touch()
    state = tmp_path / "state"
    forwarder = module.LogForwarder({"LIVE": log}, state, tmp_path / "secret")
    forwarder.post = Mock()
    log.write_text(
        "01:46:08 [WARNING] urllib3.connectionpool: Retrying "
        "(Retry(total=1, connect=1, read=1, redirect=None, status=2)) "
        "after connection broken by 'NameResolutionError(...)': /api/v3/ticker/price?symbol=ETHUSDT\n"
    )
    forwarder.forward_once()
    forwarder.post.assert_not_called()
    assert json.loads(state.read_text())["LIVE"]["offset"] == log.stat().st_size

    with log.open("a") as stream:
        stream.write(
            "01:46:09 [WARNING] urllib3.connectionpool: Retrying "
            "(Retry(total=0, connect=0, read=1, redirect=None, status=2)) "
            "after connection broken by 'NameResolutionError(...)': /api/v3/ticker/price?symbol=ETHUSDT\n"
        )
    forwarder.forward_once()
    forwarder.post.assert_called_once()
    assert "Retry(total=0," in forwarder.post.call_args.args[0]
