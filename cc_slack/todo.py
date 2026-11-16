"""`!todo`: the open items of a TODO.md memo as a list, each with a one-line local-model summary.

The list itself is parsed, not generated: sections (`## …`), their unchecked `- [ ]` items, the
tables of sections without checkboxes, and the `todo-refresh` snapshot between
`<!-- auto:start -->` / `<!-- auto:end -->`. The local model only condenses one item at a time
(a narrow task it does well), and every summary is checked against that item's own text:
commands, paths, ids and numbers it mentions must appear there verbatim, or the summary is dropped.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

import aiohttp

log = logging.getLogger(__name__)

SUMMARY_SYSTEM = """你是待辦事項摘要器，只做一件事：把「一則」待辦事項原文濃縮成一句話，讓使用者在手機上一眼看懂現在要做什麼。

輸入有兩行：
類別：「要你執行」或「要你決定」（或其他區塊名稱）
原文：一則 Markdown 待辦，可能很長，含背景、原因、數據、指令。

只輸出 JSON：{"summary": "<一句話>"}

規則，每一條都要遵守：
1. 只用原文寫到的資訊。不推測、不補背景、不加原文沒有的建議或結論。
2. 類別是「要你執行」：寫使用者要做的動作，以動詞開頭（例如「安裝…」「在終端機跑…」「測試…」）。
3. 類別是「要你決定」：用問句寫要決定的事（「要不要…」「選 A、B 還是 C」）。原文明寫「建議 X」才在後面加「，建議 X」；原文只列選項、沒寫建議時，絕對不要寫建議，也不要替使用者選。原文寫「討論中」「不動工」時照實說還在討論。
4. 一句話，不超過 45 個字（中英文字元都算）。不換行、不條列、句尾不加句號。有好幾件事時只寫最主要的一件。
5. 指令、路徑、檔名、commit 編號、版本號、日期一律照抄原文，一個字元都不能改；記不清楚就整段省略，絕對不要寫錯或自己組合。指令很長或有好幾段時不要抄，用白話寫要做什麼（例如「照原文指令安裝並啟用 timer」）。
6. 不寫已經完成的部分、不寫原因、不寫數據。
7. 用台灣繁體中文，不用簡體字。用「預設」不用「默認」、「程式碼」不用「代碼」、「執行」不用「運行」、「伺服器」不用「服務器」、「訊息」不用「信息」、「使用者」不用「用戶」。
8. 原文開頭的（低優先）、（2026-09-30）這類標記不要寫進摘要，清單會另外顯示。

範例一
類別：要你執行
原文：- [ ] **重開 nginx 套用新憑證**：CC 已把憑證放到 `/etc/ssl/site.pem`（9/20），但 reload 要 sudo。執行：`sudo systemctl reload nginx`。驗證：`curl -I https://localhost` 回 200。不想換的話刪掉 `site.pem` 即可。
輸出：{"summary": "用 sudo 跑 `sudo systemctl reload nginx` 套用新憑證，再用 curl 確認回 200"}

範例二
類別：要你決定
原文：- [ ] **備份要不要改成每天**（2026-09-12）：目前每週一次，上次還原花 2 小時。(a) 維持每週；(b) 改每天，多用 20 GB。建議 (a)：資料變動少。選 (b) 的話改 `backup.timer` 再重新載入。
輸出：{"summary": "備份要維持每週還是改每天，建議 (a) 維持每週"}

範例三
類別：要你決定
原文：- [ ] **日誌要不要搬到 NAS**：本機剩 30 GB，建議做法是先掛載 `/mnt/nas`。要你決定：(a) 搬、(b) 先壓縮舊檔、(c) 不動。
輸出：{"summary": "日誌要搬到 NAS、先壓縮舊檔還是不動"}"""

SUMMARY_SCHEMA = {
    "type": "object",
    "properties": {"summary": {"type": "string"}},
    "required": ["summary"],
}

MAX_SUMMARY_CHARS = 80  # the prompt asks for 45; past this the summary is not a summary any more

# Mainland wording in traditional characters: replaced, not rejected.
TW_TERMS = {
    "默認": "預設", "代碼": "程式碼", "運行": "執行", "服務器": "伺服器", "信息": "訊息", "用戶": "使用者",
    "數據庫": "資料庫", "軟件": "軟體", "硬件": "硬體", "網絡": "網路", "視頻": "影片", "創建": "建立",
    "文件夾": "資料夾", "質量": "品質", "鏈接": "連結",
}
# Simplified-only characters common in this kind of text: any of them rejects the summary.
SIMPLIFIED = set("这个们说时会对发开关与设务运处网软码据认试话请没为过还问题员见视频执动门长让从将选项决装删录测环现实状态传档类")

ITEM_RE = re.compile(r"^- \[ \] (.*)$")
SECTION_RE = re.compile(r"^## (.+?)\s*$")
COUNT_RE = re.compile(r"[（(](\d+) ?項[）)]")
TAG_RE = re.compile(r"^(?:[（(][^）)]{1,20}[）)])+")
SNAPSHOT_RE = re.compile(r"(\d{4}-\d{2}-\d{2} \d{2}:\d{2})")
# ASCII runs that name something exact (a path, id, version, command): these must be copied, not invented.
EXACT_RE = re.compile(r"[A-Za-z0-9_./:~\-\[\]=]+")


@dataclass
class Item:
    section: str
    number: int
    text: str  # the item's markdown, without the `- [ ] ` marker
    summary: str | None = None
    problem: str | None = None  # why there is no summary

    @property
    def title(self) -> str:
        return item_title(self.text)


@dataclass
class Section:
    name: str
    declared: int | None  # the "（4 項）" in the heading
    items: list[Item] = field(default_factory=list)
    rows: list[list[str]] = field(default_factory=list)  # table rows, for sections without checkboxes


@dataclass
class Memo:
    path: Path
    updated: str | None
    sections: list[Section]
    snapshot_at: str | None
    services: list[list[str]]
    git: list[list[str]]

    @property
    def items(self) -> list[Item]:
        return [i for s in self.sections for i in s.items]


def _table_rows(lines: list[str]) -> list[list[str]]:
    rows = []
    for line in lines:
        if not line.startswith("|"):
            continue
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if all(re.fullmatch(r":?-+:?", c) for c in cells):
            continue
        rows.append(cells)
    return rows[1:]  # drop the header row


def parse(path: Path) -> Memo:
    text = path.read_text(encoding="utf-8")
    manual, _, auto = text.partition("<!-- auto:start -->")
    auto = auto.partition("<!-- auto:end -->")[0]

    updated = None
    if m := re.search(r"最後整理：\s*(\S+ \S+)", manual):
        updated = m.group(1)

    sections: list[Section] = []
    body: list[str] = []

    def close() -> None:
        if sections and not sections[-1].items:
            sections[-1].rows = _table_rows(body)

    for line in manual.splitlines():
        if m := SECTION_RE.match(line):
            close()
            name = m.group(1)
            count = COUNT_RE.search(name)
            sections.append(Section(COUNT_RE.sub("", name).strip(), int(count.group(1)) if count else None))
            body = []
        elif sections:
            body.append(line)
            if m := ITEM_RE.match(line):
                s = sections[-1]
                s.items.append(Item(s.name, len(s.items) + 1, m.group(1).strip()))
    close()

    snapshot_at = None
    if m := SNAPSHOT_RE.search(auto):
        snapshot_at = m.group(1)
    services: list[list[str]] = []
    if m := re.search(r"```\n(SERVICE.*?)\n```", auto, re.S):
        for line in m.group(1).splitlines()[1:]:
            if not line.strip() or line.startswith("==>"):
                break
            services.append(line.split(None, 4))
    git = _table_rows(auto.partition("### Git")[2].splitlines())
    return Memo(path, updated, [s for s in sections if s.items or s.rows], snapshot_at, services, git)


def _plain(md: str) -> str:
    return md.replace("**", "").strip()


def item_title(text: str) -> str:
    """The bold lead of an item, else its first clause; leading `（…）` tags are kept."""
    tags = ""
    if m := TAG_RE.match(text):
        tags, text = m.group(0), text[m.end():]
    if m := re.match(r"\*\*(.+?)\*\*", text):
        title = m.group(1)
    else:
        title = re.split(r"[：。]|（(?!`)", text, maxsplit=1)[0]
    title = _plain(title)
    if len(title) > 60:
        title = title[:59] + "…"
    return (tags + title).strip()


# -- summaries ------------------------------------------------------------- #
def user_prompt(item: Item) -> str:
    return f"類別：{item.section.split('、')[-1]}\n原文：- [ ] {item.text}"


def check_summary(summary: str, source: str) -> tuple[str | None, str | None]:
    """(cleaned summary, None) if it passes, else (None, reason)."""
    s = " ".join(summary.split()).rstrip("。．.")
    for wrong, right in TW_TERMS.items():
        s = s.replace(wrong, right)
    if not s:
        return None, "空白"
    if len(s) > MAX_SUMMARY_CHARS:
        return None, f"太長（{len(s)} 字）"
    if bad := sorted(set(s) & SIMPLIFIED):
        return None, f"簡體字 {''.join(bad)}"
    for letter in re.findall(r"建議\s*[（(]([a-z])[）)]", s):
        if not re.search(rf"建議\s*[（(]{letter}[）)]", source):
            return None, f"原文沒有建議 ({letter})"
    for span in re.findall(r"`([^`]+)`", s):
        if span not in source:
            return None, f"`{span}` 不在原文"
    for token in EXACT_RE.findall(s.replace("`", " ")):
        token = token.strip(".:-=")
        if len(token) >= 2 and re.search(r"[\d/_.~]", token) and token not in source:
            return None, f"「{token}」不在原文"
    return s, None


async def _chat(http: aiohttp.ClientSession, ollama_url: str, model: str, messages: list[dict[str, str]]) -> str:
    body = {
        "model": model,
        "messages": [{"role": "system", "content": SUMMARY_SYSTEM}, *messages],
        "stream": False,
        "think": False,
        "format": SUMMARY_SCHEMA,
        "keep_alive": "30m",
        # Same num_ctx as ollama-agent and jev-local, so Ollama does not reload the model.
        "options": {"num_ctx": 32768, "temperature": 0, "num_predict": 256},
    }
    async with http.post(ollama_url.rstrip("/") + "/api/chat", json=body) as resp:
        if resp.status != 200:
            raise RuntimeError(f"ollama HTTP {resp.status}")
        data = await resp.json()
    content = (data.get("message") or {}).get("content") or "{}"
    return str(json.loads(content).get("summary", ""))


async def _summarize_one(http: aiohttp.ClientSession, ollama_url: str, model: str, item: Item) -> None:
    """One attempt, and one retry told what was wrong with the first."""
    messages = [{"role": "user", "content": user_prompt(item)}]
    for attempt in range(2):
        try:
            raw = await _chat(http, ollama_url, model, messages)
        except (aiohttp.ClientError, asyncio.TimeoutError, RuntimeError, ValueError, AttributeError) as exc:
            item.problem = str(exc) if isinstance(exc, RuntimeError) else type(exc).__name__
            return
        item.summary, item.problem = check_summary(raw, item.text)
        if not item.problem:
            return
        log.info("todo summary rejected (attempt %d, %s): %r", attempt + 1, item.problem, raw)
        messages += [
            {"role": "assistant", "content": json.dumps({"summary": raw}, ensure_ascii=False)},
            {"role": "user", "content": f"這句不合格：{item.problem}。依規則重寫，只輸出 JSON。"},
        ]


async def summarize(memo: Memo, ollama_url: str, model: str, timeout_s: float = 90) -> float:
    """Fill in `summary` / `problem` for every open item. Returns the seconds it took."""
    started = time.monotonic()
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=timeout_s)) as http:
            await asyncio.gather(*(_summarize_one(http, ollama_url, model, i) for i in memo.items))
    except asyncio.TimeoutError:
        for i in memo.items:
            if i.summary is None and i.problem is None:
                i.problem = "逾時"
    return time.monotonic() - started


# -- rendering ------------------------------------------------------------- #
def _age(stamp: str | None, now: datetime) -> str:
    if not stamp:
        return ""
    try:
        hours = (now - datetime.strptime(stamp, "%Y-%m-%d %H:%M")).total_seconds() / 3600
    except ValueError:
        return ""
    return f"{int(hours)} 小時前" if hours < 48 else f"{int(hours // 24)} 天前"


def render(
    memo: Memo,
    running: list[str],
    model: str | None,
    seconds: float | None = None,
    now: datetime | None = None,
) -> str:
    """Markdown (converted to mrkdwn by the caller). `running`: one line per busy thread."""
    now = now or datetime.now()
    out = [f"**TODO** · `{memo.path.name}` 最後整理 {memo.updated or '?'}"]
    for s in memo.sections:
        if s.items:
            mismatch = f" ⚠️ 標題寫 {s.declared} 項" if s.declared is not None and s.declared != len(s.items) else ""
            out.append(f"\n**{s.name}（{len(s.items)}）**{mismatch}")
            for i in s.items:
                out.append(f"{i.number}. **{i.title}**")
                if i.summary:
                    out.append(f"    ↳ {i.summary}")
                elif model and i.problem:
                    out.append(f"    ↳ _（沒有摘要：{i.problem}，看原文）_")
        else:
            out.append(f"\n**{s.name}**")
            for row in s.rows:
                out.append(f"• {row[0]} — {_plain(row[1]) if len(row) > 1 else ''}")

    out.append("\n**進行中**")
    if running:
        out.append(f"• cc-slack：{len(running)} 個 thread 正在跑")
        out.extend(f"    ◦ {line}" for line in running)
    else:
        out.append("• cc-slack：沒有正在跑的 thread")
    if memo.snapshot_at:
        bad = [r for r in memo.services if len(r) >= 4 and (r[2] not in ("active", "running", "running*", "on-demand") or r[3] not in ("ok", "-"))]
        state = "、".join(f"{r[0]} {r[2]}/{r[3]}" for r in bad) if bad else f"{len(memo.services)} 個服務都正常"
        out.append(f"• 服務：{state}")
        dirty = []
        for r in memo.git:
            if len(r) >= 5:
                parts = [f"{label} {n}" for label, n in zip(("修改", "未追蹤", "未 push"), r[2:5]) if n.strip() not in ("0", "")]
                if parts:
                    dirty.append(f"{r[0]} {'、'.join(parts)}")
        out.append(f"• Git：{'；'.join(dirty) if dirty else '都乾淨且已同步'}")
        out.append(f"_服務與 Git 取自 `todo-refresh` 快照（{memo.snapshot_at}，{_age(memo.snapshot_at, now)}），不是即時狀態_")
    if model:
        took = f"，{seconds:.1f} s" if seconds is not None else ""
        out.append(f"_↳ 是本機 `{model}` 的摘要{took}；指令、路徑、編號已核對出自原文，細節以原文為準_")
    return "\n".join(out)
