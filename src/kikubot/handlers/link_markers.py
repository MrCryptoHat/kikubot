"""The agent's link markers: ``(save link: …)`` and ``(drop link: …)``.

kikubot's own protocol, taught by ``hook._AGENT_BRIEF`` like ``(send file: …)``:

- ``(save link: <url> | <title> | <note>)`` keeps a permanent link in the
  project's list (project_links.py) and shows it in the chat as a link;
- ``(drop link: <url>)`` takes one out of the list.

A marker, not a command: a container agent has neither the bot's CLI nor a way
to its files, and the topic a reply came from already says which project it is.
A marker that can't be honoured is never silent: the chat says so in its place.
One inside backticks or a code block is quoted, and stays as written.

Key function: ``apply_link_markers(user_id, thread_id, text)`` → the text as
the chat should show it.
"""

from __future__ import annotations

import logging
import re

from ..i18n import tr
from ..project_links import MAX_LINKS, Project, clean_url, store
from ..session import session_manager
from .send_markers import code_ranges

logger = logging.getLogger(__name__)

_OPEN_RE = re.compile(r"\((save|drop) link:", re.IGNORECASE)


def _find(text: str) -> list[tuple[int, int, str, str]]:
    """``(start, end, kind, body)`` of each marker outside code.

    A marker ends at the parenthesis that closes it, on the same line: a title
    or an address may hold a pair of its own. One never closed is just text.
    """
    code = code_ranges(text)
    found: list[tuple[int, int, str, str]] = []
    for m in _OPEN_RE.finditer(text):
        if any(a <= m.start() < b for a, b in code):
            continue
        if found and m.start() < found[-1][1]:
            continue
        depth = 1
        for pos in range(m.end(), len(text)):
            char = text[pos]
            if char == "\n":
                break
            depth += (char == "(") - (char == ")")
            if depth == 0:
                body = text[m.end() : pos].strip()
                found.append((m.start(), pos + 1, m.group(1).lower(), body))
                break
    return found


def has_link_markers(text: str) -> bool:
    return bool(_find(text))


def _shown(title: str, url: str) -> str:
    """The saved link as markdown its title and address can't break."""
    label = re.sub(r"[\[\]`]", "", title).strip() or url
    return f"📌 [{label}]({url.replace('(', '%28').replace(')', '%29')})"


def _save(project: Project | None, thread_id: int, body: str) -> str:
    raw, title, note = (body.split("|", 2) + ["", ""])[:3]
    url = clean_url(raw)
    if project is None or url is None:
        logger.warning(
            "save link refused (thread=%d): %s",
            thread_id,
            "no project" if project is None else "not an address to keep",
        )
        return tr("links.not_saved", url=raw.strip())
    link = store.save(project.source, url, title, note, thread_id)
    if link is None:
        return tr("links.full", max=MAX_LINKS, url=url)
    return _shown(link.title, link.url)


def _drop(project: Project | None, body: str) -> str:
    url = clean_url(body)
    link = store.drop(project.source, url=url) if project and url else None
    if link is None:
        return tr("links.not_in_list", url=body)
    return tr("links.removed", title=link.title)


async def apply_link_markers(user_id: int, thread_id: int | None, text: str) -> str:
    """Carry out every link marker in ``text``; the text with each replaced."""
    markers = _find(text)
    if not markers or thread_id is None:
        return text
    project = await session_manager.topic_project(user_id, thread_id)
    out: list[str] = []
    pos = 0
    for start, end, kind, body in markers:
        out.append(text[pos:start])
        out.append(
            _save(project, thread_id, body) if kind == "save" else _drop(project, body)
        )
        pos = end
    out.append(text[pos:])
    return "".join(out)
