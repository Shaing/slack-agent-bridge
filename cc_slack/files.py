"""Slack file attachments: download them for Claude and describe them in the prompt.

A message with files arrives as `subtype: file_share` (DM / thread) or as an `app_mention` with a
`files` list. Each file is saved under `<files_dir>/<channel>-<thread_ts>/<file id>-<name>`; that root
is passed to the CLI as an extra directory, so Claude can `Read` it (text, images, PDFs) in any mode.
Downloading needs the bot scope `files:read`; without it Slack answers with an HTML login page.
"""

from __future__ import annotations

import logging
import os
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import aiohttp

log = logging.getLogger(__name__)

# (url, bot token, destination, max bytes) -> error text, or None on success
Fetch = Callable[[str, str, Path, int], Awaitable[str | None]]

_UNSAFE = re.compile(r"[^\w.\-+=@ ()\[\]]+", re.UNICODE)


@dataclass
class Attachment:
    name: str
    path: Path | None = None  # None = not downloaded
    mimetype: str = ""
    size: int = 0
    error: str | None = None


def safe_name(name: str, fallback: str = "file") -> str:
    """A file name that cannot leave its directory or upset a shell."""
    base = os.path.basename(name.replace("\\", "/")).strip()
    base = _UNSAFE.sub("_", base).strip(" .")
    return (base or fallback)[:120]


def human_size(n: int) -> str:
    size = float(n)
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024
    return f"{n} B"


class _TooBig(Exception):
    pass


async def http_fetch(url: str, token: str, dest: Path, max_bytes: int) -> str | None:
    """Stream a private Slack file URL to `dest`. Returns an error message or None."""
    timeout = aiohttp.ClientTimeout(total=300)
    tmp = dest.with_name(dest.name + ".part")
    try:
        async with aiohttp.ClientSession(timeout=timeout) as http:
            async with http.get(url, headers={"Authorization": f"Bearer {token}"}) as resp:
                if resp.status != 200:
                    return f"HTTP {resp.status}"
                if resp.headers.get("Content-Type", "").startswith("text/html"):
                    return "Slack returned a login page (the app needs the `files:read` scope — reinstall it)"
                total = 0
                with open(tmp, "wb") as fh:
                    async for chunk in resp.content.iter_chunked(1 << 16):
                        total += len(chunk)
                        if total > max_bytes:
                            raise _TooBig
                        fh.write(chunk)
        os.replace(tmp, dest)
        return None
    except _TooBig:
        return f"larger than {human_size(max_bytes)}"
    except (aiohttp.ClientError, TimeoutError, OSError) as exc:
        return f"download failed: {exc.__class__.__name__}"
    finally:
        tmp.unlink(missing_ok=True)


async def fetch_all(
    files: list[dict[str, Any]],
    dest_dir: Path,
    token: str,
    max_bytes: int,
    fetch: Fetch = http_fetch,
    files_info: Callable[[str], Awaitable[Any]] | None = None,
) -> list[Attachment]:
    """Download every file of a Slack message into `dest_dir`."""
    out: list[Attachment] = []
    for f in files:
        if f.get("file_access") == "check_file_info" and files_info and f.get("id"):
            try:
                f = (await files_info(f["id"])).get("file") or f
            except Exception as exc:  # noqa: BLE001
                log.warning("files.info %s failed: %s", f.get("id"), exc)
        name = f.get("name") or f.get("title") or f.get("id") or "file"
        att = Attachment(name=name, mimetype=f.get("mimetype") or "", size=int(f.get("size") or 0))
        out.append(att)
        url = f.get("url_private_download") or f.get("url_private")
        if f.get("mode") in ("tombstone", "hidden_by_limit") or not url:
            att.error = "not available to the bot (deleted, hidden by the plan limit, or external)"
            continue
        if att.size > max_bytes:
            att.error = f"larger than {human_size(max_bytes)}"
            continue
        dest_dir.mkdir(parents=True, exist_ok=True)
        path = dest_dir / f"{safe_name(f.get('id') or 'F', 'F')}-{safe_name(name)}"
        att.error = await fetch(url, token, path, max_bytes)
        if att.error is None:
            att.path = path
            att.size = path.stat().st_size
        log.info("attachment %s -> %s (%s)", name, path, att.error or "ok")
    return out


def prompt_note(attachments: list[Attachment]) -> str:
    """The block appended to the user's prompt; empty when nothing was downloaded."""
    lines = [
        f"- {a.path} ({a.name}, {a.mimetype or 'unknown type'}, {human_size(a.size)})"
        for a in attachments
        if a.path
    ]
    if not lines:
        return ""
    return "[Files attached in Slack, saved on this machine — open them with the Read tool:]\n" + "\n".join(lines)


def failure_note(attachments: list[Attachment]) -> str:
    failed = [a for a in attachments if a.error]
    return "\n".join(f":warning: Couldn't fetch `{a.name}`: {a.error}" for a in failed)
