"""Each project's list of permanent links, kept by the bot (``project_links.json``).

An agent hands the user a link worth keeping (a dashboard, a published page)
with a marker in its reply (handlers/link_markers.py); a client shows the list
as a page (the inline ``links`` query, docs/agent-status-format.md). The bot is
the only holder: the list never enters a repo, and a worktree, a ➕ sibling and
a container agent all add to their project's one list.

- ``Project``: what a topic belongs to (``SessionManager.topic_project``).
- ``clean_url``: the one gate for what may be stored — an http(s) address a
  phone can open, without a login in it.
- ``LinkStore``: add, drop and list; loaded once, written through on a change.
- ``links_messages``: the list as ``links.v1.json`` articles of Telegram's size.
"""

from __future__ import annotations

import hashlib
import json
import logging
import secrets
import time
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from urllib.parse import urlsplit

from .config import config
from .utils import kikubot_dir, schedule_async_json_write

logger = logging.getLogger(__name__)

# Backups name this file (docs/agent-status-format.md): renamed or moved, it
# would drop out of them without a word.
LINKS_FILE = "project_links.json"
MAX_LINKS = 100  # per project
MAX_URL_CHARS = 1000
MAX_TITLE_CHARS = 80
MAX_NOTE_CHARS = 200

# Telegram: 4096 UTF-16 units per article, 50 articles per answer.
_ARTICLE_UNITS = 4000
_MAX_ARTICLES = 50

_LOOPBACK = frozenset({"localhost", "127.0.0.1", "0.0.0.0", "::1"})


@dataclass(frozen=True)
class Project:
    """A project as the bot knows it: ``source`` is ``dir:<folder>`` or
    ``docker:<agent>`` (never shown to a client: a folder is a private path)."""

    source: str
    title: str

    @property
    def key(self) -> str:
        """Stable public id, the same for every topic of the project."""
        return hashlib.sha256(self.source.encode()).hexdigest()[:12]


@dataclass(frozen=True)
class SavedLink:
    id: str
    title: str
    url: str
    note: str
    added: int
    thread: int


def _one_line(text: str, limit: int) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def clean_url(raw: str) -> str | None:
    """``raw`` as a storable address, else None.

    Agents read untrusted pages, and what is stored is later opened from a
    page the user trusts: no other scheme, no ``user:password@`` (a secret, or
    a disguise for the real host), nothing that only opens on this machine.
    """
    url = raw.strip().removeprefix("<").removesuffix(">")
    if not url or len(url) > MAX_URL_CHARS or not url.isprintable() or " " in url:
        return None
    try:
        parts = urlsplit(url)
        host = parts.hostname
    except ValueError:
        return None
    if parts.scheme.lower() not in ("http", "https") or not host or "@" in parts.netloc:
        return None
    return None if host in _LOOPBACK else url


class LinkStore:
    """The lists by project source, in memory and on disk."""

    def __init__(self) -> None:
        self._projects: dict[str, list[SavedLink]] | None = None  # until first use

    @property
    def path(self) -> Path:
        return kikubot_dir() / LINKS_FILE

    def _load(self) -> dict[str, list[SavedLink]]:
        if self._projects is not None:
            return self._projects
        self._projects = {}
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            self._projects = {
                source: [SavedLink(**link) for link in links]
                for source, links in raw["projects"].items()
            }
        except FileNotFoundError:
            pass
        except (OSError, ValueError, TypeError, KeyError, AttributeError) as e:
            # Nothing else holds these links: the next save must not write
            # over a file a person could still repair.
            aside = self.path.with_name(f"{LINKS_FILE}.bad-{int(time.time())}")
            logger.error("Unreadable %s, kept as %s: %s", LINKS_FILE, aside.name, e)
            try:
                self.path.rename(aside)
            except OSError as err:
                logger.error("Could not set %s aside: %s", LINKS_FILE, err)
        return self._projects

    def _write(self) -> None:
        data = {
            "v": 1,
            "projects": {
                source: [asdict(link) for link in links]
                for source, links in self._load().items()
                if links
            },
        }
        schedule_async_json_write(self.path, data)

    def links(self, source: str) -> list[SavedLink]:
        """The project's links, newest first."""
        return sorted(
            self._load().get(source, []), key=lambda link: link.added, reverse=True
        )

    def save(
        self, source: str, url: str, title: str, note: str, thread: int
    ) -> SavedLink | None:
        """Add a link (``url`` already clean); None when the list is full.

        The same address again updates its title and note. The same title from
        the same topic is that link moved: the new address takes its place.
        From another topic it is a different link that happens to share a
        name — topics of one container can be about unrelated things.
        """
        links = self._load().setdefault(source, [])
        title = _one_line(title, MAX_TITLE_CHARS) or (urlsplit(url).hostname or url)
        note = _one_line(note, MAX_NOTE_CHARS)
        at = next((i for i, link in enumerate(links) if link.url == url), None)
        if at is None:
            at = next(
                (
                    i
                    for i, link in enumerate(links)
                    if link.thread == thread
                    and link.title.casefold() == title.casefold()
                ),
                None,
            )
        if at is not None:
            links[at] = replace(
                links[at], url=url, title=title, note=note or links[at].note
            )
            self._write()
            return links[at]
        if len(links) >= MAX_LINKS:
            return None
        link = SavedLink(
            secrets.token_hex(4), title, url, note, int(time.time()), thread
        )
        links.append(link)
        self._write()
        return link

    def drop(
        self, source: str, *, url: str = "", link_id: str = ""
    ) -> SavedLink | None:
        """Remove the link with that address or id; the removed one, or None."""
        links = self._load().get(source, [])
        for i, link in enumerate(links):
            if (url and link.url == url) or (link_id and link.id == link_id):
                del links[i]
                self._write()
                return link
        return None


store = LinkStore()


def _units(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


def _dumps(data: object) -> str:
    return json.dumps(data, ensure_ascii=False, separators=(",", ":"))


def links_messages(project: Project, links: list[SavedLink]) -> list[tuple[str, str]]:
    """``(article id, JSON)`` pairs: ``links.v1.json``, then ``links.v1.2.json``…

    Every article is valid JSON with its own ``links``; the first also says
    whose list it is and how many articles there are.
    """
    head = {
        "v": 1,
        "host": config.host_name,
        "project": project.title,
        "key": project.key,
        "parts": _MAX_ARTICLES,
        "links": [],
    }
    chunks: list[list[dict]] = [[]]
    room = _ARTICLE_UNITS - _units(_dumps(head))
    for link in links:
        item = asdict(link)
        size = _units(_dumps(item)) + 1
        if size > room and chunks[-1]:
            chunks.append([])
            room = _ARTICLE_UNITS - _units(_dumps({"v": 1, "links": []}))
        chunks[-1].append(item)
        room -= size
    if len(chunks) > _MAX_ARTICLES:
        logger.warning("links: %d articles, the oldest links are cut", len(chunks))
        del chunks[_MAX_ARTICLES:]
    head |= {"parts": len(chunks), "links": chunks[0]}
    return [("links.v1.json", _dumps(head))] + [
        (f"links.v1.{n}.json", _dumps({"v": 1, "links": chunk}))
        for n, chunk in enumerate(chunks[1:], start=2)
    ]
