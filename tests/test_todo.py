"""`!todo`: parsing the memo, checking local summaries, and the command end to end (model faked)."""

from __future__ import annotations

from datetime import datetime

from cc_slack import todo
from cc_slack.slack_app import Bridge
from cc_slack.store import SessionRegistry, ThreadStore

from test_bridge_offline import FakeSlack, ScriptedRunner, make_settings

MEMO = """# 備忘錄
> 最後整理：2026-10-01 08:00

## 一、要你執行（3 項）

- [ ] **安裝 `foo.timer`（每天跑）**：已寫好 unit。執行：`systemctl --user enable --now foo.timer`。
- [ ] （低優先）`sudo rm -r /etc/old`：舊設定檔，刪了比較乾淨。
- [x] 已經做完的不列

## 二、要你決定（1 項）

- [ ] **要不要 push `abc1234`**（2026-09-30）：已 commit。要你決定：(a) 推、(b) 先不推。

## 三、未 commit 的變更（1 處）

| repo | 內容 | 誰的 | 建議 |
|---|---|---|---|
| `~/w/notes` | **規則**、本檔 | 本次 | 不進 git |

## 四、已完成

- [x] 早就做完了

<!-- auto:start -->
## 自動快照（2026-10-01 09:00，`todo-refresh` 產生）

### 服務（svc status / svc audit）
```
SERVICE        KIND          STATE          HEALTH    PROCESSES
bot            user-systemd  active         -         pid 1
api            compose       running*       ok        pid 2
web            user-systemd  failed         -         -

==> ports open to the network that no service registered (PORTS=)
  (none)
```

### Git

| repo | branch | 修改 | 未追蹤 | 未 push | 最後commit |
|---|---|---|---|---|---|
| `notes` | main | 0 | 2 | 1 | 1 hour ago |
<!-- auto:end -->
"""


def write_memo(tmp_path, text=MEMO):
    path = tmp_path / "TODO.md"
    path.write_text(text, encoding="utf-8")
    return path


def test_parse_sections_items_and_snapshot(tmp_path):
    memo = todo.parse(write_memo(tmp_path))
    assert memo.updated == "2026-10-01 08:00"
    assert [s.name for s in memo.sections] == ["一、要你執行", "二、要你決定", "三、未 commit 的變更（1 處）"]
    run, decide, uncommitted = memo.sections
    assert (run.declared, len(run.items)) == (3, 2)  # the checked item is not open
    assert [i.title for i in run.items] == ["安裝 `foo.timer`（每天跑）", "（低優先）`sudo rm -r /etc/old`"]
    assert decide.items[0].title == "要不要 push `abc1234`"
    assert uncommitted.rows == [["`~/w/notes`", "**規則**、本檔", "本次", "不進 git"]]
    assert memo.snapshot_at == "2026-10-01 09:00"
    assert [r[0] for r in memo.services] == ["bot", "api", "web"]
    assert memo.git == [["`notes`", "main", "0", "2", "1", "1 hour ago"]]


def test_title_falls_back_to_first_clause():
    assert todo.item_title("在 Slack 測一次 `x`：步驟很多。") == "在 Slack 測一次 `x`"
    assert todo.item_title("很" * 80).endswith("…")


def test_check_summary():
    src = "**要不要 push `abc1234`**：要你決定：(a) 推、(b) 先不推。也可以跑 `make test`。"
    ok, why = todo.check_summary("要不要推 `abc1234`。", src)
    assert (ok, why) == ("要不要推 `abc1234`", None)
    assert todo.check_summary("推 abc1234 還是先不推，建議 (b)", src) == (None, "原文沒有建議 (b)")
    assert todo.check_summary("跑 `make tests`", src)[1] == "`make tests` 不在原文"
    assert todo.check_summary("push abc1235", src)[1] == "「abc1235」不在原文"
    assert todo.check_summary("要不要推这个", src)[1].startswith("簡體字")
    assert todo.check_summary("改默認設定", src) == ("改預設設定", None)
    assert todo.check_summary("很" * 81, src)[1] == "太長（81 字）"
    assert todo.check_summary(" ", src)[1] == "空白"
    with_rec = "要你決定：(a) 推、(b) 不推。建議 (a)：已測過。"
    assert todo.check_summary("要不要推，建議 (a)", with_rec) == ("要不要推，建議 (a)", None)


def test_render_list_and_status(tmp_path):
    memo = todo.parse(write_memo(tmp_path))
    memo.items[0].summary = "照原文指令啟用 `foo.timer`"
    memo.items[1].problem = "太長（90 字）"
    text = todo.render(memo, ["`/w` · 2 turns"], "qwen", 1.5, now=datetime(2026, 10, 1, 21, 0))
    assert "**一、要你執行（2）** ⚠️ 標題寫 3 項" in text
    assert "    ↳ 照原文指令啟用 `foo.timer`" in text
    assert "_（沒有摘要：太長（90 字），看原文）_" in text
    assert "• `~/w/notes` — 規則、本檔" in text
    assert "• cc-slack：1 個 thread 正在跑" in text
    assert "• 服務：web failed/-" in text
    assert "• Git：`notes` 未追蹤 2、未 push 1" in text
    assert "（2026-10-01 09:00，12 小時前）" in text
    assert "`qwen` 的摘要，1.5 s" in text
    # without a model: no summary lines, no model footer
    plain = todo.render(todo.parse(tmp_path / "TODO.md"), [], None)
    assert "↳" not in plain and "沒有正在跑的 thread" in plain


async def test_summarize_retries_once_with_the_reason(tmp_path, monkeypatch):
    memo = todo.parse(write_memo(tmp_path))
    calls = []

    async def fake_chat(http, url, model, messages):
        calls.append(messages)
        item_text = messages[0]["content"]
        if "foo.timer" in item_text:
            return "很" * 90 if len(messages) == 1 else "照原文指令啟用 `foo.timer`"
        if "/etc/old" in item_text:
            return "刪掉 `/etc/older`"  # wrong both times
        return "要不要推 `abc1234`"

    monkeypatch.setattr(todo, "_chat", fake_chat)
    await todo.summarize(memo, "http://ollama", "qwen")
    a, b, c = memo.items
    assert (a.summary, a.problem) == ("照原文指令啟用 `foo.timer`", None)
    assert (b.summary, b.problem) == (None, "`/etc/older` 不在原文")
    assert (c.summary, c.problem) == ("要不要推 `abc1234`", None)
    retry = next(m for m in calls if len(m) == 3 and "foo.timer" in m[0]["content"])
    assert retry[2]["content"].startswith("這句不合格：太長（90 字）")
    assert len(calls) == 5  # a twice, b twice, c once


def make_bridge(tmp_path):
    settings = make_settings(tmp_path)
    slack = FakeSlack()
    b = Bridge(settings, slack, ScriptedRunner(), SessionRegistry(ThreadStore(settings.state_file)))
    b.gate.min_interval = 0
    return b, slack


IM = {"type": "message", "user": "UOWNER", "channel": "D1", "channel_type": "im"}


async def test_todo_command_posts_list_then_summaries(tmp_path, monkeypatch):
    write_memo(tmp_path)
    b, slack = make_bridge(tmp_path)
    await b.startup()

    async def fake_chat(http, url, model, messages):
        return "照原文指令處理"

    monkeypatch.setattr(todo, "_chat", fake_chat)
    await b.handle_message({**IM, "ts": "1.0", "text": "!todo"})
    first = slack.of("post")[-1]
    assert first["thread_ts"] is None and "摘要產生中" in first["text"]
    assert "*一、要你執行（2）*" in first["text"]  # mrkdwn bold
    final = slack.of("update")[-1]["text"]
    assert final.count("↳ 照原文指令處理") == 3 and "摘要產生中" not in final
    assert "qwen3.5:latest" in final


async def test_todo_list_skips_the_model_and_reports_missing_file(tmp_path, monkeypatch):
    b, slack = make_bridge(tmp_path)
    await b.startup()

    async def no_model(*a, **k):
        raise AssertionError("model called")

    monkeypatch.setattr(todo, "_chat", no_model)
    await b.handle_message({**IM, "ts": "1.0", "text": "!todo list"})
    assert slack.of("post")[-1]["text"].startswith(":x: can't read")
    write_memo(tmp_path)
    await b.handle_message({**IM, "ts": "2.0", "text": "!todo list"})
    text = slack.of("post")[-1]["text"]
    assert "要不要 push `abc1234`" in text and "↳" not in text and not slack.of("update")


class ShortEditSlack(FakeSlack):
    """chat.update rejects texts longer than `max_edit` the way Slack does (msg_too_long)."""

    def __init__(self, max_edit: int) -> None:
        super().__init__()
        self.max_edit = max_edit

    async def chat_update(self, **kw):
        from slack_sdk.errors import SlackApiError

        if len(kw["text"]) > self.max_edit:
            self.calls.append(("update-rejected", kw))
            raise SlackApiError("msg_too_long", {"ok": False, "error": "msg_too_long"})
        return await super().chat_update(**kw)


LONG_MEMO = "# 備忘錄\n\n## 一、要你執行（40 項）\n\n" + "".join(
    f"- [ ] **第 {n} 項：把 `svc-{n}` 的設定檔整理好**：說明文字，說明文字，說明文字。\n" for n in range(1, 41)
)


async def _run_todo(tmp_path, monkeypatch, max_edit):
    write_memo(tmp_path, LONG_MEMO)
    settings = make_settings(tmp_path)
    slack = ShortEditSlack(max_edit)
    b = Bridge(settings, slack, ScriptedRunner(), SessionRegistry(ThreadStore(settings.state_file)))
    b.gate.min_interval = 0
    await b.startup()

    async def fake_chat(http, url, model, messages):
        return "照原文指令處理"

    monkeypatch.setattr(todo, "_chat", fake_chat)
    before = len(slack.of("post"))
    await b.handle_message({**IM, "ts": "1.0", "text": "!todo"})
    return settings, slack, slack.of("post")[before + 1 :]


async def test_todo_retries_a_rejected_edit_with_smaller_chunks(tmp_path, monkeypatch):
    settings, slack, extra = await _run_todo(tmp_path, monkeypatch, max_edit=1200)
    assert slack.of("update-rejected")  # the full-size edit was refused
    edited = slack.of("update")[-1]["text"]
    assert len(edited) <= 1200 and "↳ 照原文指令處理" in edited
    shown = edited + "".join(p["text"] for p in extra)
    assert shown.count("↳ 照原文指令處理") == 40


async def test_todo_posts_summaries_when_no_edit_fits(tmp_path, monkeypatch):
    settings, slack, extra = await _run_todo(tmp_path, monkeypatch, max_edit=10)
    assert not slack.of("update")
    assert "".join(p["text"] for p in extra).count("↳ 照原文指令處理") == 40
