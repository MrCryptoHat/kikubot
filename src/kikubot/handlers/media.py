"""Media handlers — every kind of message a user can send that isn't text.

Downloads media and forwards file paths or transcribed text to Claude
Code via tmux. A document or an audio file goes over as its path. A video
is handed over as stills plus its speech as text (``video``): the agent
can't play it, and its sandbox has no ffmpeg. A shared location or place,
a contact, a poll, a checklist or a dice roll goes over as text
(``location_text``, ``contact_text``…); a sticker as its emoji plus its
picture (``shared_item_handler``).
Rejects oversized files up front (Telegram caps bot `getFile` downloads
at 20 MB) with a clear message instead of a silent failure, and flags
compressed archives so the agent knows to unpack them.
"""

from datetime import timedelta
import logging
import mimetypes
import time
import unicodedata
from pathlib import Path, PurePosixPath

from telegram import (
    Bot,
    Checklist,
    Contact,
    Dice,
    Location,
    Poll,
    Sticker,
    Update,
    Venue,
)
from telegram.constants import ChatAction
from telegram.error import TelegramError
from telegram.ext import ContextTypes

from . import (
    album,
    effective_user,
    inbound_order,
    get_thread_id,
    is_user_allowed,
    not_authorized_text,
    poll_buttons,
)
from .delivery import deliver_user_text, held_note, report_delivery_failure
from .interactive_ui import refresh_after_answer
from .siblings import cancel_pending_naming
from .message_sender import safe_reply, send_photo
from .provisioning import wait_for_topic
from .task_pin import pin_task_message, should_pin_task
from ..config import config
from ..i18n import tr
from ..runtimes import get_runtime
from ..session import session_manager
from ..terminal_parser import is_interactive_ui
from ..tmux_manager import TmuxReadError, tmux_manager
from ..transcribe import transcribe_voice
from ..utils import kikubot_dir
from .. import video

logger = logging.getLogger(__name__)


# --- Directories for incoming files ---
_IMAGES_DIR = kikubot_dir() / "images"
_IMAGES_DIR.mkdir(parents=True, exist_ok=True)

_FILES_DIR = kikubot_dir() / "files"
_FILES_DIR.mkdir(parents=True, exist_ok=True)

# Host path fragment under the agent workspace where inbound media lands.
# Claude inside a docker container sees the same files under
# ``/workspace/.inbox/``.
_DOCKER_INBOX_DIRNAME = ".inbox"

# Telegram caps bot file *downloads* (getFile) at 20 MB — there's no
# server-side workaround short of running a local Bot API server. We
# check ``Document.file_size`` up front (and catch the BadRequest as a
# backstop) so a too-big file gets a clear "split it up" reply instead
# of a silent failure the agent never even hears about.
_TG_DOWNLOAD_LIMIT_BYTES = 20 * 1024 * 1024

# Extensions we flag as "compressed archive the agent must unpack before
# it can read the contents". Deliberately excludes zip-based document
# formats (.docx / .xlsx / .pptx / .apkg / .epub) — those are handled as
# their own type, not unpacked.
_ARCHIVE_SUFFIXES = (
    ".zip",
    ".rar",
    ".7z",
    ".tar",
    ".tar.gz",
    ".tgz",
    ".tar.bz2",
    ".tbz2",
    ".tar.xz",
    ".txz",
    ".tar.zst",
    ".gz",
    ".bz2",
    ".xz",
    ".zst",
)


def _is_archive(name: str) -> bool:
    """True if ``name`` looks like a compressed archive (needs unpacking)."""
    low = name.lower()
    return any(low.endswith(suffix) for suffix in _ARCHIVE_SUFFIXES)


def _safe_filename_component(name: str) -> str:
    """Strip directory components from a Telegram-supplied file name.

    Telegram clients can set ``document.file_name`` to anything —
    ``"../../.credentials.json"``, ``"/etc/passwd"``, backslash-separated
    paths on Windows, or a leading dot that would hide the file. We take
    just the basename, reject empty / dot-only / traversal results, and
    replace any residual slashes. The caller falls back to a unique-id
    name if we return empty.
    """
    # Handle both unix and windows separators defensively; Path(...).name
    # only strips one. Replacing first guarantees basename semantics.
    cleaned = name.replace("\\", "/").split("/")[-1]
    # Reject names whose basename is empty, pure dots, or starts with a
    # dot (would make ``<ts>_.hidden`` but still flagged — too close to
    # dotfile territory for a bulk inbox dir).
    if not cleaned or cleaned in (".", "..") or cleaned.startswith("."):
        return ""
    return cleaned


def _inbound_save_path(wid: str, filename: str, default_dir: Path) -> tuple[Path, str]:
    """Pick the host path to save inbound media and the marker Claude will see.

    Tmux bindings: save to ``default_dir`` on host; marker = host path (Claude
    reads directly from kikubot's dir).

    Docker bindings: save under ``<agent.workspace_host_path>/.inbox/`` so it's
    visible inside the container as ``/workspace/.inbox/``. The marker uses
    the in-container path — the host-side kikubot dirs aren't bind-mounted
    into the container and would be dead references there.

    Returns (host_path, marker_str).
    """
    if session_manager._is_docker_binding(wid):
        target = session_manager.resolve_docker_target(wid)
        if target:
            # Sub-agents share the parent's /workspace mount, so one .inbox
            # serves every agent in the container.
            host_dir = target.agent.workspace_host_path / _DOCKER_INBOX_DIRNAME
            host_dir.mkdir(parents=True, exist_ok=True)
            host_path = host_dir / filename
            marker = f"/workspace/{_DOCKER_INBOX_DIRNAME}/{filename}"
            return host_path, marker
    host_path = default_dir / filename
    return host_path, str(host_path)


async def _validate_media_context(
    update: Update,
    user_id: int,
    thread_id: int | None,
) -> tuple[str, None] | tuple[None, str]:
    """Validate that a media message can be forwarded to Claude Code.

    Returns (window_id, None) on success, or (None, error_message) on failure.
    """
    if thread_id is None:
        if update.message:
            await safe_reply(
                update.message,
                tr("media.use_topic"),
            )
        return None, "no_topic"

    wid = session_manager.get_window_for_thread(user_id, thread_id)
    if wid is None and await wait_for_topic(user_id, thread_id):
        # Mid-provision (docker sibling still starting, worktree still being
        # checked out) — the binding is seconds away, so hold rather than
        # answer "this topic has no agent".
        wid = session_manager.get_window_for_thread(user_id, thread_id)
    if wid is None:
        if update.message:
            await safe_reply(
                update.message,
                tr("media.no_binding"),
            )
        return None, "no_binding"

    # Stale-check is tmux-specific (find_window_by_id returns None for
    # docker bindings — would spuriously unbind a healthy container). For
    # docker bindings we let send_to_window do its own container-alive
    # check inline.
    if not session_manager._is_docker_binding(wid):
        try:
            gone = await tmux_manager.find_window_by_id(wid) is None
        except TmuxReadError:
            gone = False  # unknown: deliver anyway, the send reports a failure
        if gone:
            display = session_manager.get_display_name(wid)
            session_manager.unbind_lost_window(user_id, thread_id)
            if update.message:
                await safe_reply(
                    update.message,
                    tr("media.window_gone", name=display),
                )
            return None, "window_gone"

    return wid, None


async def _deliver_media_text(
    bot: Bot,
    update: Update,
    user_id: int,
    thread_id: int | None,
    wid: str,
    text_to_send: str,
) -> tuple[str, str]:
    """Deliver a media marker through the shared text pipeline.

    Returns ("ok", ""), ("blocked", "") after telling the user what to do,
    or ("error", detail). "routed" (marker typed into an open
    AskUserQuestion's free-text option) counts as ok — answering a
    question with a photo/file is legitimate.
    """
    status, detail = await deliver_user_text(
        user_id,
        thread_id,
        wid,
        text_to_send,
        ack_chat_id=update.message.chat.id if update.message else None,
        ack_message_id=update.message.message_id if update.message else None,
        bot=bot,
    )
    if status in ("routed", "sent"):
        return "ok", ""
    if status == "held":
        # The file is saved and goes to the agent once the dialog is answered.
        note = held_note(detail)
        if note and update.message:
            await safe_reply(update.message, note)
        return "blocked", ""
    if status in ("blocked_no_text_option", "blocked_widget"):
        if update.message:
            await safe_reply(update.message, tr("media.blocked_widget"))
        return "blocked", ""
    return "error", detail


def _album_key(
    update: Update, user_id: int, thread_id: int | None
) -> album.AlbumKey | None:
    """The album this message belongs to, or None for a single photo/file."""
    group = update.message.media_group_id if update.message else None
    return (user_id, thread_id or 0, group) if group else None


def _album_deliverer(
    bot: Bot, user_id: int, thread_id: int | None, wid: str
) -> album.DeliverCallback:
    """How a gathered album goes out: one message through the same pipeline
    as a single file, one ack for the lot."""

    async def deliver(text: str, update: Update, count: int) -> None:
        status, detail = await _deliver_media_text(
            bot, update, user_id, thread_id, wid, text
        )
        if status == "blocked" or not update.message:
            return
        if status == "error":
            await report_delivery_failure(
                bot, update.message, user_id, thread_id, wid, detail
            )
            return
        await safe_reply(update.message, tr("media.album_sent", n=count))

    return deliver


@inbound_order.in_line
async def photo_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle photos sent by the user: download and forward path to Claude Code."""
    # A photo/voice message means the user moved on from a pending ➕
    # "name your agent" step: it reaches the agent directly, so leaving
    # the step armed would turn their next TYPED message into an agent.
    cancel_pending_naming(context.user_data, get_thread_id(update))
    user = effective_user(update)
    if not user or not is_user_allowed(user.id):
        if update.message:
            await safe_reply(
                update.message,
                not_authorized_text(user.id if user else None),
            )
        return

    if not update.message or not update.message.photo:
        return

    chat = update.message.chat
    thread_id = get_thread_id(update)
    if chat.type in ("group", "supergroup") and thread_id is not None:
        session_manager.set_group_chat_id(user.id, thread_id, chat.id)

    wid, err = await _validate_media_context(update, user.id, thread_id)
    if err or not wid:
        return

    runtime = get_runtime(session_manager.window_runtime(wid))
    caption = update.message.caption or ""
    message_id = update.message.message_id
    # An album item waits for the rest of the album and goes out with it.
    # Not for a native-image runtime: its composer attaches one image at a time.
    album_key = (
        None if runtime.native_image_input else _album_key(update, user.id, thread_id)
    )
    if album_key:
        album.open_item(album_key, message_id)
    attach = None
    try:
        # Download the highest-resolution photo
        photo = update.message.photo[-1]
        tg_file = await photo.get_file()

        filename = f"{int(time.time())}_{photo.file_unique_id}.jpg"
        host_path, marker_path = _inbound_save_path(wid, filename, _IMAGES_DIR)
        await tg_file.download_to_drive(host_path)
        attach = runtime.image_marker(marker_path)
    finally:
        if album_key:
            album.close_item(
                album_key,
                message_id,
                update=update,
                caption=caption,
                attach=attach,
                deliver=_album_deliverer(context.bot, user.id, thread_id, wid),
            )
    await update.message.chat.send_action(ChatAction.TYPING)
    if album_key:
        return

    if runtime.native_image_input:
        # Runtime with native multimodal input (Codex): attach via its composer
        # (a CLIENT-side file read → works even for a path outside the sandbox
        # workspace, unlike the text marker below, which codex can't open).
        # Widget guard first: typing a path into an open menu would filter/pick
        # it. The file is already saved; only delivery waits.
        await inbound_order.wait_turn()
        pane = await session_manager.capture_pane(wid)
        if pane and is_interactive_ui(pane):
            await safe_reply(update.message, tr("media.blocked_widget"))
            return
        if not await session_manager.send_composer_image(wid, marker_path, caption):
            await safe_reply(update.message, tr("media.image_send_failed"))
            return
        # Echo the image the agent is now looking at back to the chat — parity
        # with Claude Code, whose Read-tool result surfaces the image. Codex
        # attaches it as bare "[Image #N]" text (no visual), so this is the
        # user's confirmation that the right image landed. Best-effort: on any
        # send failure fall back to the plain text ack.
        try:
            await send_photo(
                context.bot,
                chat.id,
                [("photo", host_path.read_bytes())],
                caption=tr("media.image_echo", agent=runtime.display_name),
                message_thread_id=thread_id,
            )
        except Exception as e:
            logger.debug("codex image echo failed: %s", e)
            await safe_reply(update.message, tr("media.image_sent"))
        return

    # Text-marker runtimes: Claude Code reads the path from the marker itself.
    marker = runtime.image_marker(marker_path)
    text_to_send = f"{caption}\n\n{marker}" if caption else marker

    # Same pre-send pipeline as typed text: with an interactive widget on
    # screen a raw send_to_window would type the marker into the widget and
    # press Enter — i.e. activate the highlighted option (on a permission
    # prompt: grant it). The file is already saved; only delivery waits.
    status, detail = await _deliver_media_text(
        context.bot, update, user.id, thread_id, wid, text_to_send
    )
    if status == "blocked":
        return
    if status == "error":
        await report_delivery_failure(
            context.bot, update.message, user.id, thread_id, wid, detail
        )
        return

    await safe_reply(update.message, tr("media.image_sent"))


@inbound_order.in_line
async def document_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle a document or an audio file: download it, forward its path.

    An audio file (an .m4a or .mp3 Telegram shows with a player) goes over
    as a file, not transcribed: it's material for the agent, often longer
    than a voice note, and the agent decides what to do with it.
    """
    # A photo/voice message means the user moved on from a pending ➕
    # "name your agent" step: it reaches the agent directly, so leaving
    # the step armed would turn their next TYPED message into an agent.
    cancel_pending_naming(context.user_data, get_thread_id(update))
    user = effective_user(update)
    if not user or not is_user_allowed(user.id):
        if update.message:
            await safe_reply(
                update.message,
                not_authorized_text(user.id if user else None),
            )
        return

    if not update.message:
        return
    doc = update.message.document or update.message.audio
    if doc is None:
        return

    chat = update.message.chat
    thread_id = get_thread_id(update)
    if chat.type in ("group", "supergroup") and thread_id is not None:
        session_manager.set_group_chat_id(user.id, thread_id, chat.id)

    wid, err = await _validate_media_context(update, user.id, thread_id)
    if err or not wid:
        return

    if doc.file_size and doc.file_size > _TG_DOWNLOAD_LIMIT_BYTES:
        mb = round(doc.file_size / 1024 / 1024)
        await safe_reply(
            update.message,
            tr("media.file_too_big", mb=mb),
        )
        return

    # A nameless file (audio often is) keeps its type in the extension, so
    # the agent can tell an .m4a from a .pdf without opening it.
    unnamed = f"file_{doc.file_unique_id}" + (
        mimetypes.guess_extension(doc.mime_type or "") or ""
    )
    original_name = _safe_filename_component(doc.file_name or "") or unnamed
    filename = f"{int(time.time())}_{original_name}"
    host_path, marker_path = _inbound_save_path(wid, filename, _FILES_DIR)
    is_archive = _is_archive(original_name)
    caption = update.message.caption or ""
    message_id = update.message.message_id

    # An album item waits for the rest of the album and goes out with it.
    album_key = _album_key(update, user.id, thread_id)
    if album_key:
        album.open_item(album_key, message_id)
    attach_line = None
    try:
        tg_file = await doc.get_file()
        await tg_file.download_to_drive(host_path)
        if (doc.mime_type or "").startswith("video/"):
            attach_line, _ = await _video_attach(host_path, marker_path)
        elif is_archive:
            attach_line = (
                f"(archive attached: {marker_path} — it's a compressed archive: "
                "unpack it first (e.g. `unzip` / `tar -xf`), then work with the "
                "contents. Ask me if it's not clear what I want done with it.)"
            )
        else:
            attach_line = f"(file attached: {marker_path})"
    except TelegramError as e:
        logger.warning("Failed to download document %r: %s", original_name, e)
        too_big = "too big" in str(e).lower()
        await safe_reply(
            update.message,
            tr("media.download_failed")
            + (tr("media.download_failed_too_big") if too_big else f" ({e})"),
        )
        if not album_key:
            return
    finally:
        if album_key:
            album.close_item(
                album_key,
                message_id,
                update=update,
                caption=caption,
                attach=attach_line,
                deliver=_album_deliverer(context.bot, user.id, thread_id, wid),
            )
    if album_key or attach_line is None:
        return

    text_to_send = f"{caption}\n\n{attach_line}" if caption else attach_line

    await update.message.chat.send_action(ChatAction.TYPING)

    # Same widget guard as photos — see photo_handler.
    status, detail = await _deliver_media_text(
        context.bot, update, user.id, thread_id, wid, text_to_send
    )
    if status == "blocked":
        return
    if status == "error":
        await report_delivery_failure(
            context.bot, update.message, user.id, thread_id, wid, detail
        )
        return

    if is_archive:
        await safe_reply(
            update.message,
            tr("media.archive_sent", name=original_name),
        )
    else:
        await safe_reply(update.message, tr("media.file_sent", name=original_name))


MAX_VOICE_TRANSCRIBE_SEC = 15 * 60


@inbound_order.in_line
async def voice_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle voice messages: transcribe via OpenAI and forward text to Claude Code."""
    # A photo/voice message means the user moved on from a pending ➕
    # "name your agent" step: it reaches the agent directly, so leaving
    # the step armed would turn their next TYPED message into an agent.
    cancel_pending_naming(context.user_data, get_thread_id(update))
    user = effective_user(update)
    if not user or not is_user_allowed(user.id):
        if update.message:
            await safe_reply(
                update.message,
                not_authorized_text(user.id if user else None),
            )
        return

    if not update.message or not update.message.voice:
        return

    if not config.deepgram_api_key and not config.openai_api_key:
        await safe_reply(
            update.message,
            tr("media.voice_needs_key"),
        )
        return

    chat = update.message.chat
    thread_id = get_thread_id(update)
    if chat.type in ("group", "supergroup") and thread_id is not None:
        session_manager.set_group_chat_id(user.id, thread_id, chat.id)

    wid, err = await _validate_media_context(update, user.id, thread_id)
    if err or not wid:
        return

    # Transcription is billed per minute and Telegram allows hours-long
    # voice notes; a dictated message is never that long.
    duration = update.message.voice.duration  # int or timedelta (PTB ≥ 22)
    if isinstance(duration, timedelta):
        duration = duration.total_seconds()
    if duration > MAX_VOICE_TRANSCRIBE_SEC:
        await safe_reply(
            update.message,
            tr("media.voice_too_long", minutes=MAX_VOICE_TRANSCRIBE_SEC // 60),
        )
        return

    # Download voice as in-memory bytes
    voice_file = await update.message.voice.get_file()
    ogg_data = bytes(await voice_file.download_as_bytearray())

    try:
        text = await transcribe_voice(ogg_data)
    except ValueError as e:
        await safe_reply(update.message, f"⚠ {e}")
        return
    except Exception as e:
        logger.error("Voice transcription failed: %s", e)
        await safe_reply(update.message, tr("media.transcribe_failed", err=e))
        return

    # The pin decision reads the pane: let earlier messages land on it first.
    await inbound_order.wait_turn()
    await update.message.chat.send_action(ChatAction.TYPING)

    # Task-pin (/pin): decide on the PRE-send pane; the pin itself goes on
    # the transcript reply below — a text line in the pinned list reads as
    # a task, an audio bubble doesn't.
    pin_candidate = await should_pin_task(user.id, thread_id, wid, text)

    # Same pre-send pipeline as typed text: a dictated answer to an open
    # AskUserQuestion must land in its text option, not in the option
    # picker (where Enter would select the highlighted default and the
    # dictated words would be lost); other widgets block the send.
    status, detail = await deliver_user_text(
        user.id,
        thread_id,
        wid,
        text,
        ack_chat_id=update.message.chat.id if update.message else None,
        ack_message_id=update.message.message_id if update.message else None,
        bot=context.bot,
    )
    if status in ("routed", "sent"):
        await poll_buttons.close(context.bot, user.id, thread_id)
        transcript_msg = await safe_reply(update.message, f'🎤 "{text}"')
        if status == "routed":
            # Dictated into the agent's question: the photo must follow it.
            await refresh_after_answer(context.bot, user.id, wid, thread_id)
        if status == "sent" and pin_candidate:
            await pin_task_message(
                context.bot, transcript_msg.chat_id, transcript_msg.message_id
            )
        return
    if status == "held":
        # What was heard, and — once — why it waits.
        note = held_note(detail)
        await safe_reply(
            update.message, f'🎤 "{text}"' + (f"\n\n{note}" if note else "")
        )
        return
    if status == "blocked_widget":
        await safe_reply(
            update.message,
            tr("media.voice_blocked_widget", text=text),
        )
        return
    await report_delivery_failure(
        context.bot, update.message, user.id, thread_id, wid, detail
    )


async def _video_attach(host_path: Path, marker_path: str) -> tuple[str, int]:
    """The lines that hand a saved video to the agent: the file, its stills
    (cut on the bot's side) and what's said in it. Returns (text, frames)."""
    if not video.available():
        return (
            f"(video attached: {marker_path} — the bot couldn't cut it into "
            "stills here; ask me what's in it if you need to know)",
            0,
        )
    duration, has_audio = await video.probe(host_path)
    frames = await video.extract_frames(host_path, duration)
    marker_dir = PurePosixPath(marker_path).parent
    lines = [
        f"(video attached: {marker_path} — {video.fmt_time(duration)} long. "
        "You can't play video, so the bot cut it into the stills below"
        + (" and turned its speech into text" if has_audio else "")
        + ".)"
    ]
    lines += [
        f"(video frame at {video.fmt_time(t)}: {marker_dir / f.name})"
        for t, f in frames
    ]
    if not has_audio:
        lines.append("(the video has no sound)")
    elif duration > MAX_VOICE_TRANSCRIBE_SEC:
        lines.append("(the video is too long to transcribe its sound)")
    elif not config.deepgram_api_key and not config.openai_api_key:
        lines.append("(its sound wasn't transcribed: no transcription key)")
    else:
        lines.append(await _video_speech(host_path))
    return "\n".join(lines), len(frames)


async def _video_speech(host_path: Path) -> str:
    audio = await video.extract_audio(host_path)
    if not audio:
        return "(the video's sound couldn't be read)"
    try:
        text = await transcribe_voice(audio)
    except ValueError:
        return "(no speech in the video)"
    except Exception as e:
        logger.warning("Video transcription failed: %s", e)
        return "(the video's sound couldn't be transcribed)"
    return f'(said in the video: "{text}")'


@inbound_order.in_line
async def video_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle a video or a round video note: download, cut into stills plus
    speech-as-text, forward to the agent (as part of its album, if any)."""
    cancel_pending_naming(context.user_data, get_thread_id(update))
    user = effective_user(update)
    if not user or not is_user_allowed(user.id):
        if update.message:
            await safe_reply(
                update.message,
                not_authorized_text(user.id if user else None),
            )
        return

    if not update.message:
        return
    clip = update.message.video or update.message.video_note
    if clip is None:
        return

    chat = update.message.chat
    thread_id = get_thread_id(update)
    if chat.type in ("group", "supergroup") and thread_id is not None:
        session_manager.set_group_chat_id(user.id, thread_id, chat.id)

    wid, err = await _validate_media_context(update, user.id, thread_id)
    if err or not wid:
        return

    if clip.file_size and clip.file_size > _TG_DOWNLOAD_LIMIT_BYTES:
        mb = round(clip.file_size / 1024 / 1024)
        await safe_reply(update.message, tr("media.video_too_big", mb=mb))
        return

    filename = f"{int(time.time())}_{clip.file_unique_id}.mp4"
    host_path, marker_path = _inbound_save_path(wid, filename, _FILES_DIR)
    caption = update.message.caption or ""
    message_id = update.message.message_id
    await update.message.chat.send_action(ChatAction.TYPING)

    album_key = _album_key(update, user.id, thread_id)
    if album_key:
        album.open_item(album_key, message_id)
    attach: str | None = None
    frames = 0
    try:
        tg_file = await clip.get_file()
        await tg_file.download_to_drive(host_path)
        attach, frames = await _video_attach(host_path, marker_path)
    except TelegramError as e:
        logger.warning("Failed to download video: %s", e)
        await safe_reply(update.message, tr("media.download_failed") + f" ({e})")
        if not album_key:
            return
    finally:
        if album_key:
            album.close_item(
                album_key,
                message_id,
                update=update,
                caption=caption,
                attach=attach,
                deliver=_album_deliverer(context.bot, user.id, thread_id, wid),
            )
    if album_key or attach is None:
        return

    text_to_send = f"{caption}\n\n{attach}" if caption else attach
    status, detail = await _deliver_media_text(
        context.bot, update, user.id, thread_id, wid, text_to_send
    )
    if status == "blocked":
        return
    if status == "error":
        await report_delivery_failure(
            context.bot, update.message, user.id, thread_id, wid, detail
        )
        return
    await safe_reply(update.message, tr("media.video_sent", frames=frames))


# --- Things that reach the agent as text: a location, a contact, a poll… ---

# Every field below comes from the sender's client and is typed into the
# agent's prompt: one line, no control characters, a bounded length.
_FIELD_MAX = 200
# Telegram's own caps: a poll question up to 300 chars, an option up to 100.
_POLL_QUESTION_MAX = 300


def _one_line(raw: str | None, limit: int = _FIELD_MAX) -> str:
    text = "".join(
        " " if unicodedata.category(ch) in ("Cc", "Cf", "Zl", "Zp") else ch
        for ch in raw or ""
    )
    text = " ".join(text.split())
    if len(text) > limit:
        text = text[: limit - 1] + "…"
    return text


def location_text(location: Location, venue: Venue | None = None) -> str:
    """The line an agent gets for a shared location or place.

    ``(location shared: 31.230416, 121.473701 — https://maps.google.com/?q=…)``,
    led by the place's name and address for a venue, with the accuracy when
    Telegram gives one. A live location says that only its first point is
    forwarded: Telegram moves it by editing the message, and the bot doesn't
    subscribe to edits (``allowed_updates`` in ``main``).
    """
    lat = f"{location.latitude:.6f}"
    lon = f"{location.longitude:.6f}"
    where = f"{lat}, {lon}"
    if location.horizontal_accuracy:
        where += f" (±{round(location.horizontal_accuracy)} m)"
    parts: list[str] = []
    if venue is not None:
        place = ", ".join(
            f for f in (_one_line(venue.title), _one_line(venue.address)) if f
        )
        if place:
            parts.append(place)
    parts += [where, f"https://maps.google.com/?q={lat},{lon}"]
    text = "(location shared: " + " — ".join(parts)
    if location.live_period:
        text += "; a live location, only its first point is forwarded"
    return text + ")"


def contact_text(contact: Contact) -> str:
    """``(contact shared: Ann Lee — +15550100)``. The vCard stays behind:
    a name and a number are what the agent can act on."""
    name = _one_line(" ".join(p for p in (contact.first_name, contact.last_name) if p))
    parts = [p for p in (name, _one_line(contact.phone_number)) if p]
    return "(contact shared: " + " — ".join(parts) + ")"


def poll_text(poll: Poll) -> str:
    """``(poll shared: Where to eat? — options: Cafe; Home)``, a quiz named so."""
    kind = "quiz" if poll.type == Poll.QUIZ else "poll"
    options = "; ".join(_one_line(o.text) for o in poll.options)
    text = (
        f"({kind} shared: {_one_line(poll.question, _POLL_QUESTION_MAX)}"
        f" — options: {options}"
    )
    if poll.allows_multiple_answers:
        text += "; several answers allowed"
    return text + ")"


def checklist_text(checklist: Checklist) -> str:
    """The checklist's title, then one ``- [x] task`` line per task."""
    lines = [f"(checklist shared: {_one_line(checklist.title)})"]
    for task in checklist.tasks:
        # An open task carries completion_date 0, which PTB turns into the
        # epoch, not None: who completed it is the reliable sign.
        done = task.completed_by_user is not None or task.completed_by_chat is not None
        lines.append(f"- [{'x' if done else ' '}] {_one_line(task.text)}")
    return "\n".join(lines)


def dice_text(dice: Dice) -> str:
    """``(dice sent: 🎲 — it landed on 4)``."""
    return f"(dice sent: {_one_line(dice.emoji)} — it landed on {dice.value})"


def sticker_text(sticker: Sticker, image_marker: str | None) -> str:
    """``(sticker sent: 😀 — image attached: <path>)``, either part dropped
    when Telegram gives no emoji or the picture couldn't be fetched."""
    parts = [p for p in (_one_line(sticker.emoji),) if p]
    if image_marker:
        parts.append(f"image attached: {image_marker}")
    return "(sticker sent" + (": " + " — ".join(parts) if parts else "") + ")"


_STICKER_IMAGE_SUFFIXES = (".webp", ".png", ".jpg", ".jpeg")


async def _sticker_image(sticker: Sticker, wid: str) -> str | None:
    """Save the sticker's picture where the agent reads it; its marker path.

    A still sticker is a .webp the agent can look at. An animated or video
    one isn't, so its preview frame stands in for it. None when there's no
    picture or the download fails: the emoji still goes over.
    """
    source = sticker.thumbnail if sticker.is_animated or sticker.is_video else sticker
    if source is None:
        return None
    try:
        tg_file = await source.get_file()
        suffix = PurePosixPath(tg_file.file_path or "").suffix.lower()
        if suffix not in _STICKER_IMAGE_SUFFIXES:
            suffix = ".webp"
        filename = f"{int(time.time())}_sticker_{source.file_unique_id}{suffix}"
        host_path, marker = _inbound_save_path(wid, filename, _IMAGES_DIR)
        await tg_file.download_to_drive(host_path)
    except TelegramError as e:
        logger.warning("Failed to download a sticker's picture: %s", e)
        return None
    return marker


async def _deliver_item(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    user_id: int,
    thread_id: int | None,
    wid: str,
    text: str,
    *,
    sent_note: str,
    blocked_note: str,
) -> None:
    """Deliver an item's text and answer the user per outcome."""
    message = update.message
    assert message is not None
    # Same pre-send pipeline as typed text: an open AskUserQuestion takes it
    # in its text option, any other widget blocks it.
    status, detail = await deliver_user_text(
        user_id,
        thread_id,
        wid,
        text,
        ack_chat_id=message.chat.id,
        ack_message_id=message.message_id,
        bot=context.bot,
    )
    if status in ("routed", "sent"):
        if status == "routed":
            await refresh_after_answer(context.bot, user_id, wid, thread_id)
        await safe_reply(message, sent_note)
        return
    if status == "held":
        note = held_note(detail)
        if note:
            await safe_reply(message, note)
        return
    if status in ("blocked_no_text_option", "blocked_widget"):
        await safe_reply(message, blocked_note)
        return
    await report_delivery_failure(context.bot, message, user_id, thread_id, wid, detail)


async def _item_context(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> tuple[int, int | None, str] | None:
    """The checks every item handler runs first: (user id, thread, binding),
    or None once the user has been told why it can't go through."""
    cancel_pending_naming(context.user_data, get_thread_id(update))
    user = effective_user(update)
    if not user or not is_user_allowed(user.id):
        if update.message:
            await safe_reply(
                update.message,
                not_authorized_text(user.id if user else None),
            )
        return None
    message = update.message
    if not message:
        return None
    chat = message.chat
    thread_id = get_thread_id(update)
    if chat.type in ("group", "supergroup") and thread_id is not None:
        session_manager.set_group_chat_id(user.id, thread_id, chat.id)
    wid, err = await _validate_media_context(update, user.id, thread_id)
    if err or not wid:
        return None
    return user.id, thread_id, wid


@inbound_order.in_line
async def location_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle a shared location or place: forward its coordinates as text."""
    message = update.message
    if not message or not message.location:
        return
    ctx = await _item_context(update, context)
    if ctx is None:
        return
    user_id, thread_id, wid = ctx
    await _deliver_item(
        update,
        context,
        user_id,
        thread_id,
        wid,
        location_text(message.location, message.venue),
        sent_note=tr("media.location_sent"),
        blocked_note=tr("media.location_blocked"),
    )


@inbound_order.in_line
async def shared_item_handler(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """Handle a sticker, a contact, a poll, a checklist or a dice roll:
    forward it as text (a sticker with its picture)."""
    message = update.message
    if not message:
        return
    ctx = await _item_context(update, context)
    if ctx is None:
        return
    user_id, thread_id, wid = ctx
    if message.sticker:
        image = await _sticker_image(message.sticker, wid)
        text, note = sticker_text(message.sticker, image), tr("media.sticker_sent")
    elif message.contact:
        text, note = contact_text(message.contact), tr("media.contact_sent")
    elif message.poll:
        text, note = poll_text(message.poll), tr("media.poll_sent")
    elif message.checklist:
        text, note = checklist_text(message.checklist), tr("media.checklist_sent")
    elif message.dice:
        text, note = dice_text(message.dice), tr("media.dice_sent")
    else:
        return
    await _deliver_item(
        update,
        context,
        user_id,
        thread_id,
        wid,
        text,
        sent_note=note,
        blocked_note=tr("media.item_blocked"),
    )
