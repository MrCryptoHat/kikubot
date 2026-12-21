#!/usr/bin/env python3
"""Probe an agent CLI's screens against the bot's parser, after a CLI update.

Starts a throwaway agent in a private tmux server (never kikubot's session)
and walks it through the states that broke busy-detection before. Each
second, the pane is read the way the bot reads it, and that verdict is
compared with what the agent's own events say:
- Claude: kikubot's turn hooks (hook.TURN_EVENTS), written into this run's
  temp dir;
- Codex: task_started / task_complete in its rollout.

Prints one row per scenario. ``screen idle, turn open`` > 0 means the
parser missed a busy form: the distinct status lines it missed are listed,
ready to become a parser rule and a test. Exit code 1 then.

    uv run python scripts/probe-states.py            # claude
    uv run python scripts/probe-states.py codex

Claude talks to the API through a local pass-through so the probe can fake
a hung stream and 529s; nothing is logged. It runs on the installed CLI's
own sign-in and costs a few cents of usage. The agent works in a temp dir,
with KIKUBOT_DIR pointed there too (the operator's own hooks then write
nothing a running bot reads), and is killed at the end. A Codex startup
notice that Esc doesn't close stalls its scenarios: answer it once by hand.
"""

from __future__ import annotations

import asyncio
import json
import os
import shlex
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from kikubot import hook, terminal_parser  # noqa: E402
from kikubot.runtimes import get_runtime  # noqa: E402
from kikubot.turn_state import TurnTracker  # noqa: E402

SOCKET = f"kikubot-probe-{os.getpid()}"
SESSION = "probe"


# --- a pass-through to the API that can fake trouble -------------------------


class Gate:
    """Mode for the pass-through: pass | stall | status:<code>."""

    mode = "pass"


def run_proxy(port: int, upstream: str) -> None:
    """Serve http://127.0.0.1:<port> → upstream in a background thread."""
    import httpx

    hop = {
        "host",
        "connection",
        "keep-alive",
        "transfer-encoding",
        "content-length",
        "accept-encoding",
        "upgrade",
        "te",
        "trailer",
        "proxy-connection",
    }

    async def handle(reader, writer):
        client = httpx.AsyncClient(timeout=httpx.Timeout(None, connect=15))
        try:
            while True:
                head = await reader.readuntil(b"\r\n\r\n")
                lines = head.decode("latin-1").split("\r\n")
                method, path, _ = lines[0].split(" ", 2)
                headers = [
                    tuple(x.strip() for x in ln.split(":", 1))
                    for ln in lines[1:]
                    if ":" in ln
                ]
                size = int(
                    dict((k.lower(), v) for k, v in headers).get("content-length", 0)
                )
                body = await reader.readexactly(size) if size else b""
                if Gate.mode.startswith("status:"):
                    code = int(Gate.mode.split(":")[1])
                    kind = "overloaded_error" if code == 529 else "api_error"
                    payload = json.dumps(
                        {"type": "error", "error": {"type": kind, "message": "probe"}}
                    ).encode()
                    writer.write(
                        f"HTTP/1.1 {code} Error\r\ncontent-type: application/json\r\n"
                        f"content-length: {len(payload)}\r\n\r\n".encode()
                        + payload
                    )
                    await writer.drain()
                    continue
                fwd = [(k, v) for k, v in headers if k.lower() not in hop] + [
                    ("accept-encoding", "identity")
                ]
                resp = await client.send(
                    client.build_request(
                        method, upstream + path, headers=fwd, content=body
                    ),
                    stream=True,
                )
                out = [f"HTTP/1.1 {resp.status_code} {resp.reason_phrase}"]
                out += [
                    f"{k}: {v}"
                    for k, v in resp.headers.multi_items()
                    if k.lower() not in hop
                ]
                writer.write(
                    (
                        "\r\n".join(out + ["transfer-encoding: chunked"]) + "\r\n\r\n"
                    ).encode("latin-1")
                )
                async for chunk in resp.aiter_raw():
                    while Gate.mode == "stall":
                        await asyncio.sleep(0.5)
                    writer.write(f"{len(chunk):x}\r\n".encode() + chunk + b"\r\n")
                    await writer.drain()
                writer.write(b"0\r\n\r\n")
                await writer.drain()
                await resp.aclose()
        except (asyncio.IncompleteReadError, ConnectionError, ValueError):
            pass
        finally:
            await client.aclose()
            writer.close()

    async def main():
        server = await asyncio.start_server(handle, "127.0.0.1", port)
        async with server:
            await server.serve_forever()

    threading.Thread(target=lambda: asyncio.run(main()), daemon=True).start()


# --- tmux ----------------------------------------------------------------------


def tmux(*args: str) -> str:
    return subprocess.run(
        ["tmux", "-L", SOCKET, *args], capture_output=True, text=True
    ).stdout


def pane() -> str:
    return tmux("capture-pane", "-p", "-t", f"{SESSION}:0")


def send(text: str) -> None:
    tmux("send-keys", "-t", f"{SESSION}:0", "-l", text)
    time.sleep(0.3)
    tmux("send-keys", "-t", f"{SESSION}:0", "Enter")


# --- the truth: the agent's own turn events --------------------------------------


class ClaudeTruth:
    def __init__(self, events: Path) -> None:
        self.tracker = TurnTracker(events)

    def busy(self) -> bool:
        self.tracker.refresh(force=True)
        turn = self.tracker.turns.get(self.window)
        if turn is None:
            return False
        return turn.is_open or bool(turn.compacting_since)

    window = "@0"


class CodexTruth:
    def __init__(self, cwd: Path, since: float) -> None:
        self.cwd, self.since, self.open = str(cwd), since, False
        self.file: Path | None = None
        self.offset = 0

    def busy(self) -> bool:
        if self.file is None:
            root = Path.home() / ".codex" / "sessions"
            for f in sorted(
                root.glob("*/*/*/rollout-*.jsonl"),
                key=lambda p: p.stat().st_mtime,
                reverse=True,
            )[:20]:
                if f.stat().st_mtime < self.since:
                    break
                try:
                    meta = json.loads(f.open().readline())
                except ValueError:
                    continue
                if (meta.get("payload") or {}).get("cwd") == self.cwd:
                    self.file = f
                    break
        if self.file is not None:
            with self.file.open() as fh:
                fh.seek(self.offset)
                data = fh.read()
                self.offset = fh.tell()
            entries = [json.loads(x) for x in data.splitlines() if x.strip()]
            for kind, _turn in get_runtime("codex").turn_events(entries):
                self.open = kind == "open"
        return self.open


# --- scenarios -------------------------------------------------------------------


@dataclass
class Result:
    name: str
    frames: int = 0
    busy: int = 0
    missed: int = 0  # screen idle while the turn is open
    false_busy: int = 0  # screen busy while no turn is open
    activities: set[str] = field(default_factory=set)
    missed_lines: set[str] = field(default_factory=set)


def watch(
    name: str, rt_name: str, truth, seconds: float, until_idle: bool = True
) -> Result:
    rt = get_runtime(rt_name)
    res = Result(name)
    end = time.time() + seconds
    started = time.time()
    while time.time() < end:
        time.sleep(1)
        text = pane()
        if terminal_parser.is_interactive_ui(text):
            continue
        truly = truth.busy()
        screen = rt.is_working(text)
        res.frames += 1
        res.busy += truly
        act = rt.screen_activity(text) if screen else None
        if act:
            res.activities.add(act.kind)
        if truly and not screen:
            res.missed += 1
            res.missed_lines.add(
                terminal_parser.screen_sample(text, 2).replace("\n", " ⏎ ")[:140]
            )
        elif screen and not truly:
            res.false_busy += 1
        if until_idle and not truly and not screen and time.time() - started > 8:
            break
    return res


def claude_scenarios(truth: ClaudeTruth) -> list[Result]:
    out = []
    send("Run `sleep 20` with the Bash tool, then reply with the single word done.")
    out.append(watch("command (sleep 20)", "claude", truth, 90))
    send(
        "Without tools: compute 7^4321 mod 100003 in your head, verify it, reply with the number only."
    )
    out.append(watch("thinking", "claude", truth, 240))
    Gate.mode = "stall"  # the answer's headers pass, then nothing
    send("Count from 1 to 40, one number per line.")
    out.append(
        watch("server goes silent (60 s)", "claude", truth, 60, until_idle=False)
    )
    Gate.mode = "pass"
    out.append(watch("…and comes back", "claude", truth, 90))
    Gate.mode = "status:529"
    send("Reply with the single word ok.")
    out.append(watch("529 overloaded (40 s)", "claude", truth, 40, until_idle=False))
    Gate.mode = "pass"
    out.append(watch("…then answers", "claude", truth, 120))
    send("/compact")
    out.append(watch("compacting", "claude", truth, 120))
    send("Run `sleep 60` with the Bash tool, then reply with the single word done.")
    time.sleep(8)
    tmux("send-keys", "-t", f"{SESSION}:0", "Escape")
    out.append(watch("interrupted (Esc)", "claude", truth, 20))
    return out


def codex_scenarios(truth: CodexTruth) -> list[Result]:
    out = []
    send("Run the shell command `sleep 75`, then reply with the single word done.")
    out.append(watch("command past a minute (sleep 75)", "codex", truth, 150))
    send(
        "Without running commands: compute 7^4321 mod 100003, verify it, reply with the number only."
    )
    out.append(watch("thinking", "codex", truth, 240))
    return out


def main() -> int:
    which = (sys.argv[1:] or ["claude"])[0]
    if which not in ("claude", "codex"):
        print(__doc__)
        return 2
    work = Path(tempfile.mkdtemp(prefix="kikubot-probe-"))
    (work / "README.md").write_text("probe\n")
    kdir = work / "kikubot"
    kdir.mkdir()
    env = {"KIKUBOT_DIR": str(kdir), "TMUX_SESSION_NAME": SESSION}
    if which == "claude":
        port = 18000 + os.getpid() % 1000
        run_proxy(port, "https://api.anthropic.com")
        kikubot = shlex.quote(hook._find_kikubot_path())
        settings = work / "settings.json"
        settings.write_text(json.dumps({"hooks": hook.turn_hooks(f"{kikubot} hook")}))
        env["ANTHROPIC_BASE_URL"] = f"http://127.0.0.1:{port}"
        cmd = f"claude --settings {shlex.quote(str(settings))}"
    else:
        cmd = "codex"
    exports = " ".join(f"{k}={shlex.quote(v)}" for k, v in env.items())
    started = time.time()
    tmux(
        "new-session",
        "-d",
        "-s",
        SESSION,
        "-x",
        "120",
        "-y",
        "40",
        "-c",
        str(work),
        f"env {exports} bash -lc {shlex.quote(cmd)}",
    )
    try:
        time.sleep(8)
        up, exit_picked = terminal_parser.claude_trust_dialog(pane())
        if up:  # a fresh temp dir: trust it (never a blind Enter on «No, exit»)
            if exit_picked:
                tmux("send-keys", "-t", f"{SESSION}:0", "Up")
            tmux("send-keys", "-t", f"{SESSION}:0", "Enter")
            time.sleep(3)
        if which == "claude":
            truth = ClaudeTruth(kdir / hook.TURN_EVENTS_FILE)
            results = claude_scenarios(truth)
        else:
            tmux("send-keys", "-t", f"{SESSION}:0", "Escape")  # a startup notice
            results = codex_scenarios(CodexTruth(work, started))
    finally:
        tmux("kill-server")
    version = subprocess.run(
        [which, "--version"], capture_output=True, text=True
    ).stdout.strip()
    print(f"\n{which} {version}")
    print(
        f"{'scenario':34} {'frames':>6} {'busy':>5} {'missed':>6} {'false':>5}  activity"
    )
    bad = False
    for r in results:
        print(
            f"{r.name:34} {r.frames:6} {r.busy:5} {r.missed:6} {r.false_busy:5}  {','.join(sorted(r.activities)) or '-'}"
        )
        bad |= r.missed > 0
    for r in results:
        for line in sorted(r.missed_lines):
            print(f"  missed in «{r.name}»: {line}")
    if not any(r.busy for r in results):
        print("No turn was seen open: the truth signal didn't work (hooks? rollout?).")
        return 1
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
