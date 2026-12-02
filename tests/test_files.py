"""Slack attachments: download, prompt note, and the Bridge flow."""

from __future__ import annotations

from pathlib import Path

from aiohttp import web

from cc_slack import files as slack_files
from cc_slack.slack_app import Bridge
from cc_slack.store import SessionRegistry, ThreadStore
from test_bridge_offline import FakeSlack, make_settings


class OneTurnRunner:
    def __init__(self) -> None:
        import asyncio

        self.semaphore = asyncio.Semaphore(3)
        self.requests = []

    async def run_turn(self, req, sink, prompter, handle=None):
        from cc_slack.runner import TurnResult

        self.requests.append(req)
        result = TurnResult("sess-f", "success", False, "ok", 0.0, 10, 1)
        await sink.on_text(0, "ok")
        await sink.on_result(result)
        return result


def make_bridge(tmp_path, **overrides):
    settings = make_settings(tmp_path)
    settings.files_dir = tmp_path / "files"
    for k, v in overrides.items():
        setattr(settings, k, v)
    slack = FakeSlack()
    runner = OneTurnRunner()
    b = Bridge(settings, slack, runner, SessionRegistry(ThreadStore(settings.state_file)))
    b.gate.min_interval = 0
    fetched: list[tuple[str, str]] = []

    async def fake_fetch(url, token, dest, max_bytes):
        fetched.append((url, token))
        if "broken" in url:
            return "HTTP 404"
        Path(dest).write_text("hello from slack")
        return None

    b.fetch_file = fake_fetch
    return b, slack, runner, fetched


FILE = {"id": "F1", "name": "../../etc/notes.txt", "mimetype": "text/plain", "size": 16,
        "url_private_download": "https://files.slack.com/F1/notes.txt"}


def test_safe_name_and_size():
    assert slack_files.safe_name("../../etc/passwd") == "passwd"
    assert slack_files.safe_name("a b;rm -rf $(x).png") == "a b_rm -rf _(x).png"
    assert slack_files.safe_name("..") == "file"
    assert slack_files.human_size(1536) == "1.5 KB"


async def test_file_share_message_reaches_claude_with_path(tmp_path):
    b, slack, runner, fetched = make_bridge(tmp_path)
    await b.startup()
    event = {"type": "message", "subtype": "file_share", "user": "UOWNER", "channel": "D1", "ts": "5.000",
             "text": "what is in this?", "channel_type": "im", "files": [FILE]}
    await b.handle_message(event)

    assert fetched == [(FILE["url_private_download"], "xoxb")]
    path = tmp_path / "files" / "D1-5.000" / "F1-notes.txt"
    assert path.read_text() == "hello from slack"
    prompt = runner.requests[0].prompt
    assert prompt.startswith("what is in this?\n\n[Files attached in Slack")
    assert f"- {path} (../../etc/notes.txt, text/plain, 16 B)" in prompt


async def test_files_only_new_thread_starts_a_turn(tmp_path):
    b, slack, runner, _ = make_bridge(tmp_path, router="on", router_url="http://127.0.0.1:9")
    await b.startup()
    event = {"type": "message", "subtype": "file_share", "user": "UOWNER", "channel": "D1", "ts": "6.000",
             "text": "", "channel_type": "im", "files": [FILE]}
    await b.handle_message(event)
    assert runner.requests and runner.requests[0].prompt.startswith("(No message, only files.)")
    assert b.sessions.records["D1:6.000"].lane is None  # the lane router was skipped


async def test_failed_download_warns_and_skips_empty_turn(tmp_path):
    b, slack, runner, _ = make_bridge(tmp_path)
    await b.startup()
    broken = {**FILE, "url_private_download": "https://files.slack.com/broken"}
    event = {"type": "message", "subtype": "file_share", "user": "UOWNER", "channel": "D1", "ts": "7.000",
             "text": "", "channel_type": "im", "files": [broken]}
    await b.handle_message(event)
    assert not runner.requests
    assert any("Couldn't fetch `../../etc/notes.txt`: HTTP 404" in p["text"] for p in slack.of("post"))

    event2 = {**event, "ts": "7.500", "thread_ts": "7.000", "text": "and now?"}
    await b.handle_message(event2)
    assert runner.requests[0].prompt == "and now?"


async def test_other_subtypes_still_ignored(tmp_path):
    b, slack, runner, _ = make_bridge(tmp_path)
    await b.startup()
    await b.handle_message({"type": "message", "subtype": "message_changed", "user": "UOWNER", "channel": "D1",
                            "ts": "8.000", "text": "x", "channel_type": "im"})
    assert not runner.requests and not slack.calls


async def test_hidden_and_oversized_files_are_reported(tmp_path):
    async def never(*a):
        raise AssertionError("should not download")

    out = await slack_files.fetch_all(
        [{"name": "old.png", "mode": "hidden_by_limit"}, {**FILE, "name": "big.bin", "size": 10_000}],
        tmp_path, "xoxb", 1000, fetch=never,
    )
    assert [a.path for a in out] == [None, None]
    assert "plan limit" in out[0].error and "larger than" in out[1].error
    assert slack_files.prompt_note(out) == ""


async def test_http_fetch(tmp_path):
    seen = {}

    async def ok(request):
        seen["auth"] = request.headers.get("Authorization")
        return web.Response(body=b"x" * 2000, content_type="application/octet-stream")

    async def login(request):
        return web.Response(text="<html>sign in</html>", content_type="text/html")

    app = web.Application()
    app.router.add_get("/ok", ok)
    app.router.add_get("/login", login)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]  # type: ignore[union-attr]
    base = f"http://127.0.0.1:{port}"
    try:
        dest = tmp_path / "a.bin"
        assert await slack_files.http_fetch(f"{base}/ok", "xoxb-t", dest, 10_000) is None
        assert dest.stat().st_size == 2000 and seen["auth"] == "Bearer xoxb-t"

        small = tmp_path / "b.bin"
        assert "larger than" in await slack_files.http_fetch(f"{base}/ok", "t", small, 1000)
        assert not small.exists() and not list(tmp_path.glob("*.part"))

        err = await slack_files.http_fetch(f"{base}/login", "t", tmp_path / "c.bin", 10_000)
        assert "files:read" in err
        assert "HTTP 404" == await slack_files.http_fetch(f"{base}/nope", "t", tmp_path / "d.bin", 10_000)
    finally:
        await runner.cleanup()
