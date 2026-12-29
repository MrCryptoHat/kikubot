"""Agent status — one topic's agent as a readable card and as JSON (format v1).

Answers the inline query ``status`` (handlers/inline_status.py); the format is
specified in docs/agent-status-format.md, which clients code against. Built
only from caches, so an answer never waits on tmux or a transcript read:

- the pane the 1 s status poll last captured (``note_pane``) → working / idle /
  waiting for an answer;
- what the monitor last read from the session's transcript (``note_usage``,
  via ``AgentRuntime.latest_usage``) → context fill, the model that answered,
  Codex's usage limits;
- the snapshot ``kikubot statusline`` wrote for the window (statusline.py,
  opt-in ``KIKUBOT_USAGE_LIMITS``) → Claude's selected model, exact context
  window, account usage limits, effort, session stats.

Extending it: anything that fits «label: value» is an ``ITEM_PROVIDERS``
function — it reaches every client as a row of ``items`` with no client
release. A new top-level field is for data a client draws in its own way.
"""

from __future__ import annotations

import json
import logging
import math
import os
import re
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path

from .ask_state import Ask, WidgetView, ask_pointer, current_ask
from .config import config
from .i18n import tr
from .terminal_parser import ScreenActivity
from .runtimes import (
    CODEX_RUNTIME,
    AgentRuntime,
    AgentUsage,
    ModelOption,
    UsageLimit,
    get_runtime,
    limit_id,
)

logger = logging.getLogger(__name__)

FORMAT_VERSION = 1
MAX_JSON_CHARS = 4000  # Telegram caps an inline result's message_text at 4096
# The inline result that carries the model picker's older models.
MORE_MODELS_RESULT = "status.v1.models.json"
# Over the cap, sections go in this order: the long lists first, the session
# menu last. Dropped from the end, the menu (~1.6 KB, always last) went first,
# and a client lost every action on a busy agent (2026-11-11).
DROP_ORDER = (
    "files",
    "agents",
    "now",
    "session",
    "effort",
    "limits",
    "context",
    "mode",
    "model",
    "commands",
)


def _drop_one(sections: list[dict]) -> list[dict]:
    """``sections`` without the one DROP_ORDER gives up first (else the last)."""
    ids = [s.get("id") for s in sections]
    for victim in DROP_ORDER:
        if victim in ids:
            i = ids.index(victim)
            return sections[:i] + sections[i + 1 :]
    return sections[:-1]


# A pane note older than this says nothing about the agent's state any more
# (the poll refreshes bound windows every second).
PANE_FRESH_SEC = 15.0

# Claude Code's names for its limit windows → their length. A per-model
# window carries the model after the base («seven_day_opus»).
_CLAUDE_LIMIT_MINUTES = {"five_hour": 300, "seven_day": 10080}


def _claude_limit(name: str) -> tuple[str, int | None]:
    """(id, minutes) of a Claude limit: «seven_day_opus» → ("7d_opus", 10080)."""
    for base, mins in _CLAUDE_LIMIT_MINUTES.items():
        if name == base:
            return limit_id(mins, name), mins
        if name.startswith(base + "_"):
            return f"{limit_id(mins, base)}_{name[len(base) + 1 :]}", mins
    return name, None


# Sections a client shows first (in this order, those present); the rest go
# behind a «more» step. What changes often and matters now.
SUMMARY_IDS = ("model", "effort", "mode", "context", "limits")

# Icon names of the permission modes (docs/agent-status-format.md lists them).
MODE_ICONS = {
    "manual": "hand",
    "accept_edits": "code",
    "plan": "plan",
    "auto": "bolt",
    "bypass": "warning",
}


def _mode_ids(offered: tuple[str, ...], current: str | None) -> list[str]:
    """The runtime's modes, plus the current one if it isn't among them
    (bypass exists only when the agent was launched with it)."""
    ids = list(offered)
    if current and current not in ids:
        ids.append(current)
    return ids


# Icons a session action may carry (docs/agent-status-format.md lists them).
ACTION_ICONS = frozenset(
    {"plus", "branch", "compress", "trash", "undo", "history", "background", "diff"}
    | {"restart", "stop", "model", "context", "delete", "role"}
)

_models: dict[str, tuple[ModelOption, ...]] = {}  # by runtime name
_panes: dict[str, tuple[float, str | None]] = {}
_usage: dict[str, AgentUsage] = {}
# Per session: the newest turn-ending API error's text, until a reply follows.
_api_errors: dict[str, str] = {}
# Per session, since the bot started reading it: files the edit tools touched
# (in order) and subagents running now (launch key → description).
_files: dict[str, list[str]] = {}
_agents: dict[str, dict[str, str]] = {}
MAX_FILES = 200


def note_pane(binding: str, pane_text: str | None) -> None:
    """Remember the pane the status poll just captured (None = unreadable)."""
    _panes[binding] = (time.monotonic(), pane_text)


def note_usage(session_id: str, usage: AgentUsage) -> None:
    """Merge a transcript batch's usage into the session's (newer fields win)."""
    if usage.api_error is not None:
        if usage.api_error:
            _api_errors[session_id] = usage.api_error
        else:
            _api_errors.pop(session_id, None)
    files = _files.setdefault(session_id, [])
    for path in usage.edited_files:
        if path not in files and len(files) < MAX_FILES:
            files.append(path)
    agents = _agents.setdefault(session_id, {})
    for kind, key, desc in usage.agent_events:
        if kind == "start":
            agents[key] = desc
        else:
            agents.pop(key, None)
    old = _usage.get(session_id)
    if old is None:
        _usage[session_id] = usage
        return
    _usage[session_id] = AgentUsage(
        context_tokens=usage.context_tokens
        if usage.context_tokens is not None
        else old.context_tokens,
        context_window=usage.context_window or old.context_window,
        model=usage.model or old.model,
        limits=usage.limits or old.limits,
    )


def note_models(runtime: str, models: tuple[ModelOption, ...]) -> None:
    """Keep the CLI's model menu; a failed ask (()) keeps the one before."""
    if models:
        _models[runtime] = models


def forget(binding: str) -> None:
    """Drop the pane note of a binding that went away."""
    _panes.pop(binding, None)


@dataclass(frozen=True)
class Item:
    """One «label: value» row; clients show unknown ids as they are."""

    id: str
    label: str
    value: str


@dataclass
class AgentStatus:
    """Everything known about one agent, ready for the card and the JSON."""

    name: str
    runtime: str
    ts: int
    state: str | None = None
    model: str | None = None
    model_running: str | None = None
    context_pct: int | None = None
    context_used: int | None = None
    # What context_pct counts against: where the session compacts. Claude
    # Code may compact well before the model's window (context_max).
    context_window: int | None = None
    context_max: int | None = None
    limits: list[UsageLimit] = field(default_factory=list)
    mode: str | None = None  # permission mode id, when the runtime has modes
    effort: str | None = None
    model_id: str | None = None  # the CLI's id of the selected model
    branch: str | None = None
    files: list[str] = field(default_factory=list)  # project-relative
    agents: list[tuple[str, str]] = field(default_factory=list)  # (key, description)
    # The CLI's own model menu (note_models). Without it the picker falls back
    # to the runtime's aliases and the next two fields.
    models: tuple[ModelOption, ...] = ()
    # alias → readable name with version, from models seen on this machine
    alias_names: dict[str, str] = field(default_factory=dict)
    # A newer version of the selected model's family was seen: the alias means
    # that one, and the selected model is an option of its own.
    model_outdated: bool = False
    items: list[Item] = field(default_factory=list)
    # Session actions (session_actions): dicts with id, label, cmd, group and
    # the optional confirm / terminal / icon.
    commands: list[dict] = field(default_factory=list)
    # The question the agent waits on (ask_state.current_ask), while on screen.
    ask: tuple[Ask, WidgetView] | None = None
    # Else a poll the agent wrote as text, still open: its pointer, set by
    # the caller that knows the topic (handlers/poll_buttons.poll_pointer).
    text_ask: dict | None = None
    # How a voice call from the topic would go (voice_route), "" if it can't.
    voice: str = ""
    # What a working agent does (thinking | writing | tool | subagents |
    # compacting | retrying), only when known; see _activity.
    activity: str | None = None
    retry: ScreenActivity | None = None  # the retry line's details
    tool: tuple[str, float] | None = None  # (name, unix start) of a running tool
    background: int | None = None  # background commands its footer reports
    # Why an idle agent's last turn failed: temporary | login | billing |
    # safeguards | limit (_error_kind).
    last_error: str | None = None

    def sections(self) -> list[dict]:
        """The server-driven sheet: ordered sections a client renders by type."""
        rt = get_runtime(self.runtime)
        out: list[dict] = []
        now_items = self._now_items()
        if now_items:
            out.append(
                {
                    "type": "rows",
                    "id": "now",
                    "title": tr("astatus.sec.now"),
                    "items": now_items,
                }
            )
        if self.model:
            out.append(_model_section(self, rt.model_aliases))
        if self.effort and self.effort in rt.effort_levels:
            out.append(
                {
                    "type": "choice",
                    "id": "effort",
                    "title": tr("astatus.item.effort"),
                    "subtitle": tr("astatus.effort_scope"),
                    "selected": self.effort,
                    "command": "/effort {id}",
                    "options": [
                        {"id": lvl, "label": tr(f"astatus.effort.{lvl}")}
                        for lvl in rt.effort_levels
                    ],
                }
            )
        if self.context_pct is not None or self.context_used:
            sec: dict = {
                "type": "meter",
                "id": "context",
                "title": tr("astatus.sec.context"),
            }
            if self.context_pct is not None:
                sec["pct"] = self.context_pct
            caption = _context_caption(self)
            if caption:
                sec["caption"] = caption
            out.append(sec)
        if self.limits:
            out.append(
                {
                    "type": "meters",
                    "id": "limits",
                    "title": tr("astatus.sec.limits"),
                    "items": [_limit_meter(lim) for lim in self.limits],
                }
            )
        if self.mode:
            out.append(
                {
                    "type": "choice",
                    "id": "mode",
                    "title": tr("astatus.item.mode"),
                    "selected": self.mode,
                    "command": "/mode {id}",
                    "options": [
                        {
                            "id": m,
                            "label": tr(f"astatus.mode.{m}"),
                            "subtitle": tr(f"astatus.mode_sub.{m}"),
                            "icon": MODE_ICONS.get(m, ""),
                        }
                        for m in _mode_ids(rt.permission_modes, self.mode)
                    ],
                }
            )
        if self.items:
            out.append(
                {
                    "type": "rows",
                    "id": "session",
                    "title": tr("astatus.sec.session"),
                    "items": [
                        {"id": i.id, "label": i.label, "value": i.value}
                        for i in self.items
                    ],
                }
            )
        if self.agents:
            out.append(
                {
                    "type": "rows",
                    "id": "agents",
                    "title": tr("astatus.sec.agents"),
                    "items": [
                        {
                            "id": key,
                            "label": desc or tr("astatus.agent_unnamed"),
                            "value": tr("astatus.running"),
                        }
                        for key, desc in self.agents
                    ],
                }
            )
        if self.files:
            out.append(
                {
                    "type": "rows",
                    "id": "files",
                    "title": tr("astatus.sec.files", n=len(self.files)),
                    "items": [{"id": f, "label": f, "value": ""} for f in self.files],
                }
            )
        if self.commands:
            out.append(
                {
                    "type": "actions",
                    "id": "commands",
                    "title": tr("astatus.sec.commands"),
                    "items": self.commands,
                }
            )
        return out

    def _now_items(self) -> list[dict]:
        """The «Now» rows: what the agent is busy with, or why it stopped."""
        items: list[dict] = []
        if self.tool:
            name, since = self.tool
            value = name or tr("astatus.now.tool_unnamed")
            if since:
                value += " · " + _span(self.ts - since)
            items.append(
                {"id": "tool", "label": tr("astatus.now.tool"), "value": value}
            )
        r = self.retry
        if r is not None:
            parts = []
            if r.attempt and r.of:
                parts.append(tr("astatus.now.attempt", n=r.attempt, of=r.of))
            if r.next_in_sec is not None:
                parts.append(tr("astatus.now.next_in", span=_span(r.next_in_sec)))
            items.append(
                {
                    "id": "retry",
                    "label": tr(f"astatus.retry.{r.reason or 'api'}"),
                    "value": ", ".join(parts),
                }
            )
        if self.activity == "compacting":
            items.append(
                {"id": "compacting", "label": tr("astatus.now.compacting"), "value": ""}
            )
        if self.background:
            items.append(
                {
                    "id": "background",
                    "label": tr("astatus.now.background"),
                    "value": str(self.background),
                }
            )
        if self.last_error:
            items.append(
                {
                    "id": "error",
                    "label": tr("astatus.now.error"),
                    "value": tr(f"astatus.error.{self.last_error}"),
                }
            )
        return items

    def to_json(self) -> str:
        out: dict = {"v": FORMAT_VERSION, "runtime": self.runtime, "ts": self.ts}
        if self.state:
            out["state"] = self.state
        if self.activity:
            out["activity"] = self.activity
        if self.last_error:
            out["last_error"] = {"kind": self.last_error}
        if self.model:
            out["model"] = self.model
        if self.model_running:
            out["model_running"] = self.model_running
        if self.branch:
            out["branch"] = self.branch
        # Always sent: a client takes a missing field for a bot from before
        # voice calls and falls back to guessing by runtime.
        out["voice"] = bool(self.voice)
        # This bot keeps «typing» on for a whole turn (status_polling): a
        # client may show «working» by it alone.
        out["typing"] = "turn"
        ctx = {
            k: v
            for k, v in (
                ("pct", self.context_pct),
                ("used", self.context_used),
                ("window", self.context_window),
                ("max", self.context_max),
            )
            if v is not None
        }
        if ctx:
            out["context"] = ctx
        if self.limits:
            out["limits"] = [_limit_json(lim) for lim in self.limits]
        if self.ask is not None:
            out["ask"] = ask_pointer(*self.ask)
        elif self.text_ask is not None:
            out["ask"] = self.text_ask
        sections = self.sections()
        while True:
            if sections:
                out["sections"] = sections
                ids = {s["id"] for s in sections}
                out["summary"] = [i for i in SUMMARY_IDS if i in ids]
            text = json.dumps(out, ensure_ascii=False, separators=(",", ":"))
            # message_text over Telegram's cap fails the WHOLE inline answer:
            # drop sections, least needed first, until it fits.
            if len(text) <= MAX_JSON_CHARS or not sections:
                return text
            sections = _drop_one(sections)
            out.pop("sections", None)
            out.pop("summary", None)

    def more_models_json(self) -> str | None:
        """The rest of the model menu, as a result of its own: ``to_json`` has
        no room for it. None when the picker names no such result."""
        picked = _picked_model(self)
        rest = [m for m in self.models if m.older and m != picked]
        if picked is None or not rest:
            return None
        return json.dumps(
            {"v": 1, "options": [{"id": m.id, "label": m.label} for m in rest]},
            ensure_ascii=False,
            separators=(",", ":"),
        )

    def summary(self) -> str:
        """One line for an inline result's description."""
        parts = [tr(f"astatus.state.{self.state}") if self.state else ""]
        if self.context_pct is not None:
            parts.append(tr("astatus.summary_ctx", pct=self.context_pct))
        for lim in self.limits[:2]:
            parts.append(f"{_limit_label(lim.id)} {round(lim.pct_used)}%")
        return " · ".join(p for p in parts if p)

    def card(self, now: float | None = None) -> str:
        """The readable card (plain text, no markup)."""
        now = time.time() if now is None else now
        rt = get_runtime(self.runtime)
        lines = [f"👾 {self.name} · {rt.display_name}"]
        if self.state:
            lines.append(tr(f"astatus.state.{self.state}"))
        if self.model:
            lines.append(tr("astatus.model", model=self.model))
        if self.model_running and self.model_running != self.model:
            lines.append(tr("astatus.model_running", model=self.model_running))
        ctx = _context_line(self)
        if ctx:
            lines.append(ctx)
        for lim in self.limits:
            pct = round(lim.pct_used)
            line = tr(
                "astatus.limit",
                label=_limit_label(lim.id),
                used=pct,
                left=max(0, 100 - pct),
            )
            if lim.resets_at:
                line += tr("astatus.resets", when=_in(lim.resets_at - now))
            lines.append(line)
        if self.effort:
            lines.append(f"{tr('astatus.item.effort')}: {self.effort}")
        if self.mode:
            lines.append(
                f"{tr('astatus.item.mode')}: {tr(f'astatus.mode.{self.mode}')}"
            )
        lines += [f"{i.label}: {i.value}" for i in self.items]
        if self.agents:
            lines.append(tr("astatus.card_agents", n=len(self.agents)))
        if self.files:
            lines.append(tr("astatus.card_files", n=len(self.files)))
        return "\n".join(lines)


def _picked_model(st: AgentStatus) -> ModelOption | None:
    """The session's model as a line of the CLI's menu; None without a menu."""
    if not st.models or not st.model_id:
        return None
    mine = st.model_id.lower()
    # A 1M-context id («…[1m]») may have a line of its own, or none.
    for same in (str.lower, _base_model):
        for m in st.models:
            if same(m.model) == same(mine):
                return m
    # Gone from the menu, still run by this session.
    return ModelOption(st.model_id, st.model or st.model_id, st.model_id, older=True)


def _model_section(st: AgentStatus, aliases: tuple[tuple[str, str], ...]) -> dict:
    """The model picker: the CLI's own menu, else its aliases, else just the
    current model + /model."""
    sec: dict = {"type": "choice", "id": "model", "title": tr("astatus.sec.model")}
    picked = _picked_model(st)
    if picked is not None:
        shown = [m for m in st.models if not m.older]
        if picked not in shown:  # an older one: next to its family's newest
            at = next((i for i, m in enumerate(shown) if m.id in picked.model), -1)
            shown.insert(at + 1, picked)
        sec.update(
            subtitle=tr("astatus.model_scope"),
            selected=picked.id,
            command="/model {id}",
            options=[{"id": m.id, "label": m.label} for m in shown],
        )
        if any(m.older and m != picked for m in st.models):
            sec["more"] = {
                "label": tr("astatus.more_models"),
                "result": MORE_MODELS_RESULT,
            }
        return sec
    current = (st.model_id or st.model or "").lower()
    selected = next((a for a, _ in aliases if a in current), None)
    if selected is None:
        # No alias list (or an unknown model): show it; a tap opens the CLI's
        # own picker.
        sec.update(
            selected="current",
            command="/model",
            options=[{"id": "current", "label": st.model}],
        )
        return sec
    options: list[dict] = []
    pinned = st.model_id if st.model_outdated else None
    for a, label in aliases:
        own = a == selected and not pinned
        options.append(
            {"id": a, "label": st.model if own else st.alias_names.get(a, label)}
        )
        if a == selected and pinned:
            options.append({"id": pinned, "label": st.model or pinned})
    sec.update(
        subtitle=tr("astatus.model_scope"),
        selected=pinned or selected,
        command="/model {id}",
        options=options,
    )
    return sec


def _limit_meter(lim: UsageLimit) -> dict:
    pct = round(lim.pct_used)
    item: dict = {
        "label": _limit_label(lim.id),
        "pct": pct,
        "caption": tr("astatus.left", left=max(0, 100 - pct)),
    }
    if lim.resets_at:
        item["resets_at"] = lim.resets_at
    return item


def _context_caption(st: AgentStatus) -> str | None:
    if st.context_used and st.context_window:
        key = "astatus.of_compact" if st.context_max else "astatus.of"
        return tr(key, used=_k(st.context_used), window=_k(st.context_window))
    if st.context_used:
        return tr("astatus.tokens", used=_k(st.context_used))
    return None


def _limit_json(lim: UsageLimit) -> dict:
    out: dict = {
        "id": lim.id,
        "label": _limit_label(lim.id),
        "pct_used": round(lim.pct_used),
    }
    if lim.resets_at:
        out["resets_at"] = lim.resets_at
    if lim.window_minutes:
        out["window_minutes"] = lim.window_minutes
    return out


def _limit_label(limit: str) -> str:
    """«5 h», «7 days», «7 days · Opus»; an unknown id as it is."""
    base, _, model = limit.partition("_")
    label = tr(f"astatus.limit.{base}")
    if label.startswith("astatus."):
        return limit
    return f"{label} · {model.replace('_', ' ').title()}" if model else label


def _base_model(model_id: str) -> str:
    """A model id without the context-size tag («claude-opus-5-5[1m]»)."""
    return model_id.split("[", 1)[0].lower()


def _k(tokens: int) -> str:
    return f"{tokens / 1000:.0f}k" if tokens < 1_000_000 else f"{tokens / 1e6:.1f}M"


def _context_line(st: AgentStatus) -> str | None:
    if st.context_pct is not None and st.context_used and st.context_window:
        return tr(
            "astatus.context_compact" if st.context_max else "astatus.context_full",
            pct=st.context_pct,
            used=_k(st.context_used),
            window=_k(st.context_window),
        )
    if st.context_pct is not None:
        return tr("astatus.context_pct", pct=st.context_pct)
    if st.context_used:
        return tr("astatus.context_used", used=_k(st.context_used))
    return None


def _in(seconds: float) -> str:
    """«2 h 15 min» / «40 min» / «3 d 4 h» until a moment."""
    mins = max(0, int(seconds // 60))
    days, rem = divmod(mins, 1440)
    hours, mins = divmod(rem, 60)
    if days:
        return tr("astatus.dur_dh", d=days, h=hours)
    if hours:
        return tr("astatus.dur_hm", h=hours, m=mins)
    return tr("astatus.dur_m", m=mins)


# --- statusline snapshots ---------------------------------------------------


def _read_snapshot(path: Path) -> dict | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _session_map_sid(window_id: str) -> str | None:
    """The session id the SessionStart hook reported for a window."""
    try:
        data = json.loads(config.session_map_file.read_text(encoding="utf-8"))
        entry = data.get(f"{config.tmux_session_name}:{window_id}") or {}
    except (OSError, ValueError, AttributeError):
        return None
    sid = entry.get("session_id") if isinstance(entry, dict) else None
    return sid if isinstance(sid, str) else None


def window_snapshot(window_id: str, tracked_sid: str = "") -> dict | None:
    """The statusline snapshot of a tmux window, if it is this session's.

    Window ids restart with the tmux server, so a file can be a previous
    window's: it counts only when its session is the window's — the hook's id
    (what a resumed session reports) or the tracked one.
    """
    if not window_id.startswith("@"):
        return None
    snap = _read_snapshot(config.agent_status_dir / f"{window_id}.json")
    if not snap:
        return None
    sid = snap.get("session_id")
    if not sid or sid not in {tracked_sid, _session_map_sid(window_id)}:
        return None
    return snap


def observed_models() -> dict[str, tuple[str, int | None]]:
    """Model id → (readable name, context window) from every window's report.

    What this machine's Claude actually ran, so the model picker can name
    each alias with its current version and an old window can learn its
    model's window size — without a hardcoded model table that goes stale.
    """
    seen: dict[str, tuple[str, int | None]] = {}
    try:
        paths = list(config.agent_status_dir.glob("@*.json"))
    except OSError:
        return seen
    for path in paths:
        snap = _read_snapshot(path) or {}
        model = snap.get("model") or {}
        mid = model.get("id")
        if not isinstance(mid, str):
            continue
        window = (snap.get("context_window") or {}).get("context_window_size")
        seen[_base_model(mid)] = (
            model.get("display_name") or mid,
            window if isinstance(window, int) else None,
        )
    return seen


def _model_version(mid: str) -> tuple[int, ...]:
    """«claude-opus-5-5[1m]» → (5, 5); a release date is not a version part."""
    return tuple(int(n) for n in re.findall(r"-(\d{1,2})(?=-|$)", _base_model(mid)))


def _newest_by_alias(
    aliases: tuple[tuple[str, str], ...], ids: Iterable[str]
) -> dict[str, str]:
    """alias → the id of its newest version among ``ids``."""
    out: dict[str, str] = {}
    for mid in sorted(ids):
        for alias, _ in aliases:
            if alias in mid and (
                alias not in out or _model_version(mid) >= _model_version(out[alias])
            ):
                out[alias] = mid
    return out


def _snapshot_limits(snap: dict | None, now: float) -> list[UsageLimit]:
    """Claude's limits from a snapshot, minus windows that already reset."""
    if not snap:
        return []
    out = []
    for name, block in (snap.get("rate_limits") or {}).items():
        if not isinstance(block, dict) or "used_percentage" not in block:
            continue
        resets = block.get("resets_at")
        if isinstance(resets, int | float) and resets < now:
            continue  # rolled over: the old figure is no longer true
        lid, mins = _claude_limit(name)
        out.append(
            UsageLimit(
                id=lid,
                pct_used=float(block["used_percentage"]),
                resets_at=int(resets) if isinstance(resets, int | float) else None,
                window_minutes=mins,
            )
        )
    return out


def account_limits(now: float | None = None) -> list[UsageLimit]:
    """The account's Claude limits, merged over every tapped window's report.

    Limits belong to the account, not the session, so any window's figure
    counts (also for windows launched before the tap). Per limit the newest
    window wins (latest reset time); within one window usage only grows, so
    the highest report is the current one.
    """
    now = time.time() if now is None else now
    best: dict[str, UsageLimit] = {}
    try:
        paths = list(config.agent_status_dir.glob("@*.json"))
    except OSError:
        return []
    for path in paths:
        for lim in _snapshot_limits(_read_snapshot(path), now):
            old = best.get(lim.id)
            if old is None or (lim.resets_at or 0, lim.pct_used) > (
                old.resets_at or 0,
                old.pct_used,
            ):
                best[lim.id] = lim
    return sorted(best.values(), key=lambda lim: (lim.window_minutes or 0, lim.id))


def _span(sec: float) -> str:
    """«45 s», «4 min», «1 h 5 min»."""
    sec = max(0, int(sec))
    if sec < 60:
        return tr("astatus.span.sec", n=sec)
    if sec < 3600:
        return tr("astatus.span.min", n=sec // 60)
    return tr("astatus.span.hmin", h=sec // 3600, m=sec % 3600 // 60)


# StopFailure's ``error`` → last_error kind (hooks reference; a 400 came as
# «unknown» in a live probe, so the transcript's text decides those).
_HOOK_ERROR_KINDS = {
    "rate_limit": "limit",
    "authentication_failed": "login",
    "billing_error": "billing",
    "server_error": "temporary",
}
_ERROR_TEXT_KINDS = (
    ("safeguards", ("safeguards",)),
    ("login", ("/login", "log in again", "sign in again", "authentication")),
    ("billing", ("payment", "billing", "past due", "subscription access")),
    ("limit", ("usage limit", "hit your limit", "rate limit", "limit reached")),
)


def _error_kind(hook_error: str | None, text: str | None) -> str | None:
    """What kind of failure ended the last turn: needs the user, or passes."""
    low = (text or "").lower()
    for kind, needles in _ERROR_TEXT_KINDS:
        if any(n in low for n in needles):
            return kind
    if hook_error in _HOOK_ERROR_KINDS:
        return _HOOK_ERROR_KINDS[hook_error]
    return "temporary" if (hook_error or text) else None


def _last_error(binding: str, sid: str) -> str | None:
    """The kind of error the binding's last turn ended in, if it did."""
    from . import turn_state

    turn = turn_state.tracker().turn(binding)
    failure = turn.failure if turn else None
    text = _api_errors.get(sid) if sid else None
    return _error_kind(failure[0] if failure else None, text)


def last_error_of(binding: str) -> str | None:
    """``last_error`` kind for an idle topic, for the inline ``sessions`` list."""
    from .session import session_manager

    ws = session_manager.window_states.get(binding)
    return _last_error(binding, ws.session_id if ws else "")


def _fill_activity(
    st: AgentStatus, binding: str, rt: AgentRuntime, pane: str | None, sid: str
) -> None:
    """``activity`` and the «Now» details from the screen and the turn events."""
    from . import turn_state

    turn = turn_state.tracker().turn(binding)
    if pane:
        st.background = rt.background_commands(pane)
    if st.state == "idle":
        st.last_error = _last_error(binding, sid)
        return
    if st.state != "working":
        return
    screen = rt.screen_activity(pane) if pane else None
    if turn is not None and turn.is_open and turn.tool:
        st.tool = (turn.tool[0], turn.tool[2])
    if screen is not None and screen.kind == "retrying":
        st.activity, st.retry = "retrying", screen
    elif (screen is not None and screen.kind == "compacting") or (
        turn is not None and turn.compacting_since
    ):
        st.activity = "compacting"
    elif st.tool and st.tool[0] in ("Agent", "Task"):
        st.activity = "subagents"
    elif st.tool:
        st.activity = "tool"
    elif _agents.get(sid):
        st.activity = "subagents"
    elif screen is not None:
        st.activity = screen.kind


def write_agent_settings(*, statusline: bool) -> Path | None:
    """Write the --settings file the bot launches its Claude windows with.

    It always carries the AskUserQuestion hooks that keep a pending question
    as data (ask_state.py) and the turn-event hooks (turn_state.py); with
    ``statusline`` also our status-line tap
    (usage limits), which keeps the user's own statusLine display options
    (padding) and chains to the user's command, resolved by the tap at run
    time. Rewritten on every launch, so a moved install heals itself. A
    running window keeps what it started with. None if it can't be written.
    """
    import shlex

    from .hook import _claude_settings_file, _find_kikubot_path, ask_hooks, turn_hooks

    kikubot = _find_kikubot_path()
    command = f"{shlex.quote(kikubot)} hook"
    # ask_hooks shares one list between its events: copy before extending
    hooks = {event: list(entries) for event, entries in ask_hooks(command).items()}
    for event, entries in turn_hooks(command).items():
        hooks.setdefault(event, []).extend(entries)
    settings: dict = {"hooks": hooks}
    if statusline:
        try:
            user = json.loads(_claude_settings_file().read_text(encoding="utf-8"))
            user_sl = user.get("statusLine") if isinstance(user, dict) else None
        except (OSError, ValueError):
            user_sl = None
        command = " ".join(
            shlex.quote(p)
            for p in (
                kikubot,
                "statusline",
                str(config.agent_status_dir),
                config.tmux_session_name,
            )
        )
        sl: dict = {"type": "command", "command": command}
        if isinstance(user_sl, dict) and isinstance(user_sl.get("padding"), int):
            sl["padding"] = user_sl["padding"]
        settings["statusLine"] = sl
    path = config.config_dir / "agent-settings.json"
    try:
        tmp = path.with_suffix(".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(settings, fh)
        os.replace(tmp, path)
    except OSError as e:
        logger.warning("Cannot write %s, launching without it: %s", path, e)
        return None
    return path


# --- extensible rows --------------------------------------------------------


@dataclass(frozen=True)
class Sources:
    """What an item provider may read."""

    binding: str
    runtime: str
    snapshot: dict | None
    usage: AgentUsage | None
    pane: str | None


def _effort_items(src: Sources) -> list[Item]:
    snap = src.snapshot or {}
    out = []
    if isinstance(snap.get("thinking"), bool):
        out.append(
            Item(
                "thinking",
                tr("astatus.item.thinking"),
                tr("astatus.on" if snap["thinking"] else "astatus.off"),
            )
        )
    if snap.get("fast_mode") is True:
        out.append(Item("fast_mode", tr("astatus.item.fast_mode"), tr("astatus.on")))
    return out


def _session_items(src: Sources) -> list[Item]:
    cost = (src.snapshot or {}).get("cost") or {}
    out = []
    added, removed = cost.get("total_lines_added"), cost.get("total_lines_removed")
    if added or removed:
        out.append(
            Item("lines", tr("astatus.item.lines"), f"+{added or 0} −{removed or 0}")
        )
    ms = cost.get("total_duration_ms")
    if ms:
        out.append(Item("duration", tr("astatus.item.duration"), _in(ms / 1000)))
    usd = cost.get("total_cost_usd")
    if usd:
        out.append(Item("cost", tr("astatus.item.cost"), f"${usd:.2f}"))
    return out


def _pane_items(src: Sources) -> list[Item]:
    """Permission mode and background shells, off the pane's footer."""
    if not src.pane:
        return []
    rt = get_runtime(src.runtime)
    out = []
    shells = rt.background_shells(src.pane)
    if shells:
        out.append(Item("shells", tr("astatus.item.shells"), str(shells)))
    rc = rt.remote_control(src.pane)
    if rc:
        out.append(
            Item("remote_control", tr("astatus.item.rc"), tr(f"astatus.rc.{rc}"))
        )
    return out


def _cli_items(src: Sources) -> list[Item]:
    """The CLI's version and output style, from its status-line report."""
    snap = src.snapshot or {}
    out = []
    if isinstance(snap.get("version"), str):
        out.append(Item("version", tr("astatus.item.version"), snap["version"]))
    if isinstance(snap.get("output_style"), str):
        out.append(Item("output_style", tr("astatus.item.style"), snap["output_style"]))
    return out


def _project_relative(path: str, cwd: str) -> str:
    """A file inside the project as its relative path, else its bare name —
    never an absolute path in the payload."""
    if cwd and path.startswith(cwd + "/"):
        return path[len(cwd) + 1 :]
    return Path(path).name


def git_branch(cwd: str) -> str | None:
    """The checked-out branch of ``cwd`` (short sha if detached), by reading
    .git/HEAD — no git subprocess on the inline path."""
    git = Path(cwd) / ".git"
    try:
        if git.is_file():  # a worktree: «gitdir: <path>»
            ref = git.read_text(encoding="utf-8").strip()
            if not ref.startswith("gitdir:"):
                return None
            git = (Path(cwd) / ref.split(":", 1)[1].strip()).resolve()
        head = (git / "HEAD").read_text(encoding="utf-8").strip()
    except OSError:
        return None
    if head.startswith("ref: refs/heads/"):
        return head[len("ref: refs/heads/") :]
    return head[:8] or None


def _branch_items(src: Sources) -> list[Item]:
    from .session import session_manager

    ws = session_manager.window_states.get(src.binding)
    cwd = getattr(ws, "cwd", "") if ws else ""
    if not cwd or src.binding.startswith("docker:"):
        return []  # a container's /workspace is not a host path
    branch = git_branch(cwd)
    return [Item("branch", tr("astatus.item.branch"), branch)] if branch else []


def _queue_items(src: Sources) -> list[Item]:
    from .session import session_manager

    if src.pane and session_manager.agent_has_queued_input(src.binding, src.pane):
        return [Item("queued", tr("astatus.item.queued"), tr("astatus.yes"))]
    return []


ItemProvider = Callable[[Sources], list[Item]]

# Add a function here to show one more thing; order = display order.
ITEM_PROVIDERS: list[ItemProvider] = [
    _pane_items,
    _effort_items,
    _branch_items,
    _session_items,
    _queue_items,
    _cli_items,
]


# --- assembly ---------------------------------------------------------------


def _pane_state(binding: str, pane: str | None) -> str:
    from .session import session_manager
    from .terminal_parser import is_interactive_ui

    if not pane:
        return "gone"
    if is_interactive_ui(pane):
        return "waiting"
    if session_manager.is_agent_working(binding, pane):
        return "working"
    return "idle"


def _state(binding: str, runtime: str) -> tuple[str | None, str | None]:
    """(state, pane) from the poll's last capture."""
    note = _panes.get(binding)
    if note is None or time.monotonic() - note[0] > PANE_FRESH_SEC:
        return None, None
    pane = note[1]
    return _pane_state(binding, pane), pane or None


def agent_state(binding: str) -> str:
    """A bound topic's state for the inline ``sessions`` list — never missing.

    Unlike the status, a capture of any age counts: a stalled poll (tmux
    taking 10-25 s on a loaded machine) must not read as every agent gone to a
    client that dims a topic it gets no state for. ``unknown`` until the first
    capture after the bot starts.
    """
    note = _panes.get(binding)
    return "unknown" if note is None else _pane_state(binding, note[1])


def pending_ask(binding: str) -> tuple[Ask, WidgetView] | None:
    """The question the agent waits on, judged by the poll's last capture."""
    from .session import session_manager

    state, pane = _state(binding, session_manager.window_runtime(binding))
    return current_ask(binding, pane) if state == "waiting" else None


def session_actions(binding: str, runtime: str, reserved: Iterable[str]) -> list[dict]:
    """The topic's session actions, each one a command the topic accepts.

    A client sends ``cmd`` as an ordinary message, so every action also works
    from any Telegram app. Agent commands (``/compact``…) come from the
    runtime and only when it has them; a slash the bot handles itself
    (``reserved``, e.g. Codex's /status vs the bot's /status) would never
    reach the agent, so such an agent command is left out. Bot commands
    (``/sibling``, ``/restart``…) are offered when the topic can do them.
    ``group`` sorts them (new / session / danger); ``confirm`` is the question
    to ask before sending; ``terminal`` says the result is a picker or dialog
    in the agent's terminal.
    """
    from .session import TOPIC_ROLE_MAX_CHARS, session_manager

    rt = get_runtime(runtime)
    taken = {r.lstrip("/").lower() for r in reserved}
    out: list[dict] = []

    def add(action_id: str, cmd: str, group: str, **extra: object) -> None:
        item: dict = {
            "id": action_id,
            "label": tr(f"astatus.cmd.{action_id}"),
            "cmd": cmd,
            "group": group,
        }
        item.update({k: v for k, v in extra.items() if v is not None})
        out.append(item)

    def agent(action: str, group: str, **extra: object) -> None:
        if not rt.supports_panel_action(action):
            return
        slash = rt.panel_slash(action)
        if not slash or slash.split()[0].lstrip("/").lower() in taken:
            return
        add(action, slash, group, **extra)

    if session_manager.can_offer_sibling(binding):
        add("sibling", "/sibling", "new", icon="plus")
    if session_manager.can_offer_worktree(binding):
        add("worktree", "/worktree", "new", icon="branch")
    agent("compact", "session", icon="compress", confirm=tr("astatus.confirm.compact"))
    agent("context", "session", icon="context", terminal=True)
    agent("model", "session", icon="model", terminal=True)
    agent("clear", "session", icon="trash", confirm=tr("astatus.confirm.clear"))
    agent("rewind", "session", icon="undo", terminal=True)
    resume = rt.panel_slash("resume") or "/resume"
    if resume.split()[0].lstrip("/").lower() not in taken:
        add("resume", resume, "session", icon="history", terminal=True)
    if rt.supports_panel_action("background"):
        add("background", "/bgtask", "session", icon="background")
    if rt.edit_tool_names:
        add("diff", "/diff", "session", icon="diff")
    # The topic's standing instructions (/role). Text in, so the item says how
    # to ask for it; the current text comes from the inline ``role`` query,
    # not from here (no message text in this JSON).
    add(
        "role",
        "/role",
        "session",
        icon="role",
        input={
            "prefill": "role",
            "clear": "/role off",
            "max": TOPIC_ROLE_MAX_CHARS,
            "placeholder": tr("astatus.role.placeholder"),
        },
    )
    add(
        "restart",
        "/restart",
        "danger",
        icon="restart",
        confirm=tr("astatus.confirm.restart"),
    )
    add("end", "/kill", "danger", icon="stop", confirm=tr("astatus.confirm.end"))
    # Only for extra agents, as on the panel. No client-side confirm: the bot
    # answers with its own, which says what would be lost (unmerged work).
    if session_manager.is_worktree_window(binding) or session_manager.can_delete_agent(
        binding
    ):
        add("delete", "/delete", "danger", icon="delete")
    return out


def spends_host_account(binding: str) -> bool:
    """Whether the agent behind ``binding`` draws on the host's Claude account.

    A host window does. A container is signed in on its own unless its
    operator declares it shares the host's account
    (``DOCKER_AGENT_<NAME>_HOST_ACCOUNT``); a sibling
    (``docker:<agent>/<slug>``) shares its container's login, so it resolves
    through ``resolve_docker_target`` like every docker call site.
    """
    if binding.startswith("@"):
        return True
    from .session import session_manager

    target = session_manager.resolve_docker_target(binding)
    return bool(target and target.agent.host_account)


# Where Claude Code compacts short of the model's window: its «auto»
# /autocompact stops a 1M-window model near 400k (verified on 2.1.353).
_COMPACT_POINTS = (200_000, 400_000)


def compact_window(tokens: int, pct: float, window: int | None) -> int | None:
    """The size the status line's percentage counts against: where it compacts.

    Claude Code reports ``used_percentage`` of its compact threshold while
    ``context_window_size`` stays the model's window, so «28% of 1M» was really
    112k of 400k, and pct × window showed 280k. The threshold isn't in the
    JSON, so it is derived from the tokens and the whole-number percentage:
    the window itself or a known compact point that fits that percentage,
    else the estimate rounded to two figures (a coarse one at a few percent).
    """
    if pct <= 0:
        return window
    estimate = tokens * 100 / pct
    points = {c for c in _COMPACT_POINTS if not window or c <= window}
    if window:
        points.add(window)
    fits = [c for c in points if abs(100 * tokens / c - pct) <= 1]
    if fits:
        return min(fits, key=lambda c: abs(math.log(c / estimate)))
    step = 10 ** max(len(str(int(estimate))) - 2, 0)
    return int(round(estimate / step) * step)


def voice_route(rt: AgentRuntime, binding: str) -> str:
    """How a voice call from this agent's topic goes: ``"direct"`` (its Codex
    session on the host takes it), ``"relay"`` (through a Codex relay,
    handlers/voice_relay.py) or ``""`` (no call). The one rule for both the
    status a client draws its call button from and the call itself."""
    if rt.voice_calls and binding.startswith("@"):
        return "direct" if rt.cli_binary() else ""
    if rt.voice_relay and get_runtime(CODEX_RUNTIME).cli_binary():
        return "relay"
    return ""


def build_status(
    binding: str, reserved_commands: Iterable[str] = (), now: float | None = None
) -> AgentStatus:
    """Assemble the status of the agent behind ``binding`` from the caches."""
    from .session import session_manager

    now = time.time() if now is None else now
    runtime = session_manager.window_runtime(binding)
    rt = get_runtime(runtime)
    ws = session_manager.window_states.get(binding)
    usage = _usage.get(ws.session_id) if ws and ws.session_id else None
    tapped = rt.statusline_tap and config.usage_limits_enabled
    snap = window_snapshot(binding, ws.session_id if ws else "") if tapped else None
    state, pane = _state(binding, runtime)

    st = AgentStatus(
        name=session_manager.get_display_name(binding),
        runtime=runtime,
        ts=int(now),
        state=state,
        voice=voice_route(rt, binding),
    )
    snap_model = (snap or {}).get("model") or {}
    st.model = snap_model.get("display_name") or snap_model.get("id")
    st.model_id = snap_model.get("id") or (usage.model if usage else None)
    effort = (snap or {}).get("effort")
    if isinstance(effort, str):
        st.effort = effort
    elif rt.effort_levels and binding.startswith("@"):
        # The host's Claude settings; a container has its own claude-home.
        st.effort = rt.configured_effort(st.model_id)
    if usage and usage.model:
        if st.model is None:
            st.model = rt.pretty_model(usage.model)
        elif _base_model(usage.model) != _base_model(snap_model.get("id") or ""):
            st.model_running = rt.pretty_model(usage.model)

    if spends_host_account(binding):
        # The host's menu is its account's; a container signed in on its own
        # may have other models.
        st.models = _models.get(runtime, ())
    observed = observed_models() if rt.model_aliases else {}
    if rt.model_aliases:
        ids = set(observed) | {u.model for u in _usage.values() if u.model}
        names = {mid: name for mid, (name, _) in observed.items()}
        newest = _newest_by_alias(rt.model_aliases, ids)
        st.alias_names = {
            a: names.get(m) or rt.pretty_model(m) for a, m in newest.items()
        }
        mine = st.model_id or ""
        st.model_outdated = any(
            a in mine and _model_version(mine) < _model_version(m)
            for a, m in newest.items()
        )

    ctx = (snap or {}).get("context_window") or {}
    st.context_window = ctx.get("context_window_size") or (
        usage.context_window if usage else None
    )
    st.context_used = usage.context_tokens if usage else None
    pct = ctx.get("used_percentage")
    tokens = ctx.get("total_input_tokens")
    if isinstance(pct, int | float):
        # One source for both numbers: the transcript's last usage lags behind
        # the status line after a /compact.
        st.context_pct = round(pct)
        if isinstance(tokens, int) and tokens > 0:
            full = st.context_window
            st.context_used = tokens
            st.context_window = compact_window(tokens, pct, full)
            if full and st.context_window and st.context_window < full:
                st.context_max = full
        elif st.context_window:
            st.context_used = round(pct * st.context_window / 100)
    elif st.context_used is not None:
        known = observed.get(_base_model(st.model_id or ""), ("", None))[1]
        st.context_window = (
            st.context_window or known or rt.infer_context_window(st.context_used)
        )
        if st.context_window:
            st.context_pct = round(100 * st.context_used / st.context_window)

    if tapped:
        # Limits belong to the account: the freshest report of any window
        # wins. A container has its own login unless declared otherwise.
        if spends_host_account(binding):
            st.limits = account_limits(now)
    elif usage:
        st.limits = [
            lim for lim in usage.limits if not lim.resets_at or lim.resets_at >= now
        ]

    if ws and getattr(ws, "cwd", "") and binding.startswith("@"):
        st.branch = git_branch(ws.cwd)
    sid = ws.session_id if ws else ""
    cwd = (getattr(ws, "cwd", "") or "").rstrip("/") if ws else ""
    st.files = [_project_relative(p, cwd) for p in _files.get(sid, [])]
    st.agents = list(_agents.get(sid, {}).items())

    if pane and rt.permission_modes and state != "waiting":
        st.mode = rt.permission_mode(pane)
    _fill_activity(st, binding, rt, pane, sid)
    if state == "waiting":
        st.ask = current_ask(binding, pane)  # = pending_ask, from this capture

    src = Sources(binding, runtime, snap, usage, pane)
    for provider in ITEM_PROVIDERS:
        try:
            st.items += provider(src)
        except Exception as e:  # noqa: BLE001 — one bad row must not sink the card
            logger.debug("status item provider %s failed: %s", provider.__name__, e)
    st.commands = session_actions(binding, runtime, reserved_commands)
    return st
