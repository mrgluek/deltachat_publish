#!/usr/bin/env python3
import asyncio
import hmac
import logging
import json
import os
import time
import threading
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from typing import Optional

from deltachat2 import events, MsgData
from deltabot_cli import BotCli

import attachments
import database
import dc_fingerprint
import transports_view
from forgejo_client import ForgejoClient, ForgejoError
from post_builder import parse_message_text, build_post_files_payload, slugify

VERSION = "1.6.0"

logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(name)s - %(levelname)s - %(message)s")
logger = logging.getLogger("deltachat_publish")

dc_cli = BotCli("publishbot")
forgejo_client = ForgejoClient()

RELAY_SELECTION_NOTE = (
    "Since core 2.61 the core picks the sending relay itself: it tries the newest relay first "
    "and falls back to the next one if a relay is unreachable. "
    "Use /addtransport and /rmtransport to control relays."
)


def _parse_chat_info_is_private(chat_info) -> bool:
    if isinstance(chat_info, dict):
        chat_type = chat_info.get("chatType") or chat_info.get("chat_type")
        if isinstance(chat_type, str) and chat_type.lower() == "single":
            return True
        type_val = chat_info.get("type")
        if type_val in (1, "1"):
            return True
    else:
        chat_type = getattr(chat_info, "chat_type", None) or getattr(chat_info, "chatType", None)
        if isinstance(chat_type, str) and chat_type.lower() == "single":
            return True
        type_val = getattr(chat_info, "type", None)
        if type_val in (1, "1"):
            return True
    return False


def _is_private_chat(bot, accid: int, chat_id: int) -> bool:
    """True for a 1:1 chat. Raises RuntimeError when the core cannot say (the caller must then
    treat the chat as not private, and not remember the answer)."""
    for name in ("get_basic_chat_info", "get_full_chat_by_id"):
        try:
            chat_info = getattr(bot.rpc, name)(accid, chat_id)
            if chat_info:
                return _parse_chat_info_is_private(chat_info)
        except Exception as e:
            logger.debug(f"{name} failed: {e}")
    raise RuntimeError("chat type unknown")


def _get_contact_fingerprint(bot, accid: int, contact_id: int, contact_addr: str = "") -> Optional[str]:
    """The contact's key fingerprint, or None if it has no key; see dc_fingerprint.

    `contact_addr` is unused: core 2.66 no longer prints addresses in the encryption info."""
    return dc_fingerprint.get_contact_fingerprint(bot.rpc, accid, contact_id)


# --- small in-memory state, all bounded -------------------------------------------------------

STATE_MAX_ENTRIES = 1000
AUTH_CACHE_TTL = 60.0       # seconds an authorization verdict per contact is reused
DENIAL_INTERVAL = 86400.0   # at most one "Access Denied" reply per contact per day
PUBLIC_REPLY_INTERVAL = 5.0  # at most one /help or /donate reply per contact per 5 s
DRAFT_TTL = 600.0           # seconds a draft waits for /publish
MAX_DRAFTS = 20
# All replies to people who are not the admin share one allowance: a burst of STRANGER_REPLY_LIMIT,
# refilled evenly over STRANGER_REPLY_WINDOW seconds. The admin is never held back by it.
STRANGER_REPLY_LIMIT = 20
STRANGER_REPLY_WINDOW = 3600.0
PUBLIC_COMMANDS = ("/help", "/start", "/donate")

_state_lock = threading.Lock()
_reply_times: "OrderedDict[tuple, float]" = OrderedDict()
_auth_cache: "OrderedDict[tuple, tuple]" = OrderedDict()
_chat_private: "OrderedDict[tuple, bool]" = OrderedDict()
_drafts: "OrderedDict[tuple, dict]" = OrderedDict()
_stranger_bucket = {"tokens": float(STRANGER_REPLY_LIMIT), "updated": 0.0}
_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="publish")


def _reset_state() -> None:
    with _state_lock:
        _reply_times.clear()
        _auth_cache.clear()
        _chat_private.clear()
        _drafts.clear()
        _stranger_bucket.update(tokens=float(STRANGER_REPLY_LIMIT), updated=0.0)
    database.clear_cache()


def _remember(store: OrderedDict, key, value, limit: int = STATE_MAX_ENTRIES) -> None:
    """Caller holds _state_lock."""
    store[key] = value
    store.move_to_end(key)
    while len(store) > limit:
        store.popitem(last=False)


def _allow_reply(kind: str, accid: int, contact_id, interval: float) -> bool:
    now = time.monotonic()
    key = (kind, accid, contact_id)
    with _state_lock:
        last = _reply_times.get(key)
        if last is not None and now - last < interval:
            return False
        _remember(_reply_times, key, now)
        return True


def _take_stranger_reply() -> bool:
    """Takes one reply from the shared allowance for non-admins; False when it is used up."""
    now = time.monotonic()
    with _state_lock:
        refill = (now - _stranger_bucket["updated"]) * STRANGER_REPLY_LIMIT / STRANGER_REPLY_WINDOW
        tokens = min(float(STRANGER_REPLY_LIMIT), _stranger_bucket["tokens"] + max(refill, 0.0))
        allowed = tokens >= 1.0
        _stranger_bucket.update(tokens=tokens - 1.0 if allowed else tokens, updated=now)
        return allowed


def _run_async(fn) -> None:
    """Runs slow work (Forgejo calls, file reads) off the event thread, one job at a time."""
    def _job():
        try:
            fn()
        except Exception:
            logger.exception("Background job failed")
    _pool.submit(_job)


def _chat_is_private(bot, accid: int, chat_id: int) -> Optional[bool]:
    """_is_private_chat, remembered per chat: a chat never changes between 1:1 and group.
    None when the core cannot say right now (not remembered)."""
    key = (accid, chat_id)
    with _state_lock:
        if key in _chat_private:
            return _chat_private[key]
    try:
        result = bool(_is_private_chat(bot, accid, chat_id))
    except Exception:
        return None
    with _state_lock:
        _remember(_chat_private, key, result)
    return result


def _is_admin(bot, accid: int, contact_id: int, contact_addr: str = "") -> bool:
    """Key-based admin check, reused for AUTH_CACHE_TTL per contact. Costs no RPC when no admin
    fingerprint is configured, and one RPC per contact per TTL otherwise."""
    now = time.monotonic()
    key = (accid, contact_id)
    with _state_lock:
        cached = _auth_cache.get(key)
        if cached and now < cached[0]:
            return cached[1]
    if not database.get_admin_fingerprint():
        verdict = False
    else:
        fp = _get_contact_fingerprint(bot, accid, contact_id, contact_addr)
        verdict = database.is_authorized_sender("", fp)
        if not fp:
            # no key, or the lookup failed: ask again soon instead of locking the admin out for a minute
            with _state_lock:
                _remember(_auth_cache, key, (now + 5.0, verdict))
            return verdict
    with _state_lock:
        _remember(_auth_cache, key, (now + AUTH_CACHE_TTL, verdict))
    return verdict


def _discard(bot, accid: int, msg) -> None:
    """Deletes a message we will not act on, so strangers cannot fill the core's storage."""
    msg_id = getattr(msg, "id", None)
    if isinstance(msg_id, int):
        try:
            bot.rpc.delete_messages(accid, [msg_id])
        except Exception as e:
            logger.debug(f"delete_messages failed: {e}")


def _send(bot, accid: int, chat_id: int, text: str):
    return bot.rpc.send_msg(accid, chat_id, MsgData(text=text))


def _deny(bot, accid: int, chat_id: int, msg, contact_id, sender_email: str) -> None:
    _discard(bot, accid, msg)
    if _allow_reply("deny", accid, contact_id, DENIAL_INTERVAL) and _take_stranger_reply():
        logger.warning(f"Unauthorized message from {sender_email}; answered once, now silent for a day")
        _send(bot, accid, chat_id, "⛔ Access Denied: You are not authorized to use this bot.")
    else:
        logger.debug("Unauthorized message ignored (already answered, or the reply allowance is used up)")


def get_help_message() -> str:
    return (
        f"📝 Delta Chat Publish Bot v{VERSION}\n\n"
        f"Publishing to blog: {forgejo_client.repo_owner}/{forgejo_client.repo_name} ({forgejo_client.branch})\n\n"
        f"📌 How to publish a post:\n"
        f"Send a message in the private chat with the bot where:\n"
        f"• Line 1 = Post Title\n"
        f"• Line 2+ = Post Body (Markdown)\n"
        f"• Attachments = Photos, audio, video or PDF, embedded automatically\n"
        f"The bot shows a draft; send /publish to publish it or /cancel to drop it.\n\n"
        f"⚙️ Available Commands:\n"
        f"• /help - Show this documentation\n"
        f"• /publish - Publish the current draft (admin)\n"
        f"• /cancel - Drop the current draft (admin)\n"
        f"• /status - Check Forgejo Git API connection (admin)\n"
        f"• /list - Show recently published posts (admin)\n"
        f"• /stats - Show bot statistics (admin)\n"
        f"• /transports - Show configured mail relays (admin)\n"
        f"• /addtransport <addr> <pass> [host] [port] - Add mail transport (admin)\n"
        f"• /rmtransport <addr> - Remove mail transport (admin)\n"
        f"• /donate - Support bot development\n"
    )


def _max_attachment_bytes() -> int:
    try:
        return int(float(os.getenv("MAX_ATTACHMENT_MB", "20")) * 1024 * 1024)
    except ValueError:
        return 20 * 1024 * 1024


def _confirm_enabled() -> bool:
    return os.getenv("PUBLISH_CONFIRM", "true").strip().lower() not in ("0", "false", "no", "off")


def _safe_error(e: Exception) -> str:
    """Error text for a chat: only our own short messages, never library or server output."""
    if isinstance(e, (ForgejoError, ValueError)):
        return str(e)
    return "internal error, see the server log"


def _handle_initadmin(bot, accid, chat_id, msg, text, contact_id, sender_email) -> None:
    """Claim ownership. Only possible while no admin key is configured, and only with the claim
    code from ADMIN_CLAIM_CODE (.env); anyone else gets the ordinary access-denied answer."""
    if database.get_admin_fingerprint():
        if _is_admin(bot, accid, contact_id, sender_email):
            _send(bot, accid, chat_id, "❌ Admin is already set. Use `set_admin.py` on the server to change.")
        else:
            _deny(bot, accid, chat_id, msg, contact_id, sender_email)
        return

    code = (os.getenv("ADMIN_CLAIM_CODE") or "").strip()
    parts = text.split()
    given = parts[1] if len(parts) > 1 else ""
    if not code or not hmac.compare_digest(given.encode("utf-8"), code.encode("utf-8")):
        _deny(bot, accid, chat_id, msg, contact_id, sender_email)
        return

    # the message holds the code: remove it whatever happens next
    _discard(bot, accid, msg)
    fingerprint = database.normalize_fingerprint(_get_contact_fingerprint(bot, accid, contact_id, sender_email))
    if not fingerprint:
        _send(bot, accid, chat_id, "❌ Cannot claim ownership: no encryption key of yours is known to the bot yet. "
                                   "Make sure you chat with the bot in an encrypted chat and try again.")
        return
    database.set_config("admin_dc_email", sender_email.lower())
    database.set_admin_fingerprint(fingerprint)
    with _state_lock:
        _auth_cache.clear()
    _send(bot, accid, chat_id, "✅ Ownership claimed. Remove ADMIN_CLAIM_CODE from .env.")


def _handle_status(bot, accid, chat_id) -> None:
    configured = forgejo_client.is_configured()
    conn_ok = forgejo_client.check_connection_cached() if configured else False
    status_text = (
        f"⚙️ Bot Diagnostics:\n"
        f"• Version: v{VERSION}\n"
        f"• Forgejo Instance: {forgejo_client.base_url}\n"
        f"• Repository: {forgejo_client.repo_owner}/{forgejo_client.repo_name}\n"
        f"• Target Branch: {forgejo_client.branch}\n"
        f"• Layout Format: {os.getenv('BLOG_POST_FORMAT', 'single_file')}\n"
        f"• API Token Configured: {'✅ Yes' if configured else '❌ No (FORGEJO_TOKEN missing)'}\n"
        f"• Connection Test: {'✅ OK' if conn_ok else '❌ Failed / Unreachable'}\n"
    )
    _send(bot, accid, chat_id, status_text)


def _publish(bot, accid: int, chat_id: int, text: str, file_path: Optional[str]) -> None:
    """Builds the post and commits it. Runs on the worker thread."""
    try:
        title, body, description = parse_message_text(text)

        files = []
        if file_path:
            if not os.path.isfile(file_path):
                raise ValueError("the attached file is no longer available")
            if os.path.getsize(file_path) > _max_attachment_bytes():
                raise ValueError("attachment is too large")
            ext = attachments.check_file(file_path)
            with open(file_path, "rb") as f:
                data = f.read()
            filename, data = attachments.prepare(data, ext)
            files.append({"filename": filename, "bytes": data})

        _send(bot, accid, chat_id, f"⏳ Packaging and committing post: **{title}**...")

        files_payload, slug, _ = build_post_files_payload(
            title=title,
            body=body,
            description=description,
            attachments=files
        )
        del files

        commit_msg = f"Publish post: {title}"
        result = forgejo_client.commit_files(files_payload, commit_msg)

        commit_sha = ""
        commit_url = ""
        if isinstance(result, dict):
            commit_obj = result.get("commit", {})
            commit_sha = commit_obj.get("sha", "") if isinstance(commit_obj, dict) else ""
            commit_url = result.get("html_url", "") or result.get("url", "")

        database.log_published_post(slug=slug, title=title, commit_sha=commit_sha)

        sha_display = f" (`{commit_sha[:7]}`)" if commit_sha else ""
        commit_display = f"\n🔗 Commit: {commit_url}" if commit_url else ""

        blog_public_prefix = os.getenv("BLOG_PUBLIC_URL_PREFIX", "https://gluek.info/blog").rstrip("/")
        post_url_display = f"\n🌐 Post: {blog_public_prefix}/{slug}/" if blog_public_prefix else ""

        success_response = (
            f"🚀 **Post Successfully Published!**\n\n"
            f"• **Title**: {title}\n"
            f"• **Slug**: `{slug}`{sha_display}\n"
            f"• **Files**: {len(files_payload)} file(s) committed via Forgejo API"
            f"{post_url_display}{commit_display}\n\n"
            f"Site build pipeline will automatically trigger."
        )
        _send(bot, accid, chat_id, success_response)

    except Exception as e:
        logger.exception("Failed to publish post via Forgejo API")
        _send(bot, accid, chat_id, f"❌ **Publishing Failed**: {_safe_error(e)}")


def _handle_post(bot, accid, chat_id, msg, text) -> None:
    """A plain message from the admin in the private chat: a draft, published after /publish."""
    with _state_lock:
        _drafts.pop((accid, chat_id), None)  # a refused message must not leave an older draft to be published
    file_path = msg.file if isinstance(getattr(msg, "file", None), str) and msg.file else None
    if file_path:
        try:
            size = os.path.getsize(file_path)
        except OSError:
            size = 0
        if size > _max_attachment_bytes():
            _send(bot, accid, chat_id,
                  f"❌ Attachment is too large ({size // (1024 * 1024)} MB, limit {_max_attachment_bytes() // (1024 * 1024)} MB). Nothing was published.")
            return
        try:
            attachments.check_file(file_path)
        except attachments.AttachmentError as e:
            _send(bot, accid, chat_id, f"❌ {e}. Nothing was published.")
            return

    title, body, _ = parse_message_text(text)
    if not text and not file_path:
        _send(bot, accid, chat_id, "⚠️ Cannot publish empty message. Send a title, text, or image.")
        return

    if not _confirm_enabled():
        _run_async(lambda: _publish(bot, accid, chat_id, text, file_path))
        return

    with _state_lock:
        _remember(_drafts, (accid, chat_id), {"text": text, "file": file_path, "expires": time.monotonic() + DRAFT_TTL}, MAX_DRAFTS)
    attach = " + 1 attachment" if file_path else ""
    _send(bot, accid, chat_id,
          f"📝 Draft: **{title}** → `{slugify(title)}`{attach}\n"
          f"Send /publish to publish it (a public commit), or /cancel. A new message replaces this draft; "
          f"it expires in {int(DRAFT_TTL // 60)} minutes.")


def _handle_admin_command(bot, accid, chat_id, msg, text, cmd) -> None:
    if cmd == "/status":
        _run_async(lambda: _handle_status(bot, accid, chat_id))

    elif cmd == "/publish":
        with _state_lock:
            draft = _drafts.pop((accid, chat_id), None)
        if not draft or time.monotonic() > draft["expires"]:
            _send(bot, accid, chat_id, "Nothing to publish. Send the post text first.")
            return
        _run_async(lambda: _publish(bot, accid, chat_id, draft["text"], draft["file"]))

    elif cmd == "/cancel":
        with _state_lock:
            had = _drafts.pop((accid, chat_id), None) is not None
        _send(bot, accid, chat_id, "🗑 Draft dropped." if had else "No draft to drop.")

    elif cmd == "/list":
        recent = database.get_recent_posts(limit=5)
        if not recent:
            _send(bot, accid, chat_id, "📭 No published posts logged yet.")
            return

        lines = ["📚 Recently Published Posts:\n"]
        for p in recent:
            t_str = time.strftime('%Y-%m-%d %H:%M', time.localtime(p['created_at']))
            sha_str = f" (`{p['commit_sha'][:7]}`)" if p['commit_sha'] else ""
            lines.append(f"• **{p['title']}**\n  Slug: `{p['slug']}` | {t_str}{sha_str}")

        _send(bot, accid, chat_id, "\n".join(lines))

    elif cmd == "/stats":
        posts_count = database.get_posts_count()
        connectivity_label = "❓ Unknown"
        try:
            connectivity = bot.rpc.get_connectivity(accid)
            if connectivity >= 4000:
                connectivity_label = "🟢 Connected"
            elif connectivity >= 3000:
                connectivity_label = "🔄 Working"
            elif connectivity >= 2000:
                connectivity_label = "🟡 Connecting"
            else:
                connectivity_label = "🔴 Not connected"
        except Exception:
            pass

        reply = (
            f"📊 **Delta Chat Publish Bot Statistics**\n\n"
            f"• Posts published (last 30 days): {posts_count}\n"
            f"• Network: {connectivity_label}\n"
            f"• Mail relays: see /transports\n"
        )
        _send(bot, accid, chat_id, reply)

    elif cmd == "/transports":
        try:
            transports = bot.rpc.list_transports(accid)
        except Exception as e:
            bot.logger.error(f"Failed to list transports: {e}")
            _send(bot, accid, chat_id, "❌ Failed to list transports. Check server logs.")
            return

        if not transports:
            _send(bot, accid, chat_id, "No transports configured.")
            return

        # Which relay the core really sends through, its send queue, and per-relay
        # incoming status and storage (see transports_view.py).
        reply = transports_view.build_transports_report(bot.rpc, accid, transports)
        _send(bot, accid, chat_id, reply)

    elif cmd == "/addtransport":
        try:
            payload = text[len("/addtransport"):].strip()
            if not payload:
                _send(bot, accid, chat_id,
                      "Usage:\n/addtransport DCACCOUNT:server.example\n/addtransport user@example.com password123")
                return

            try:
                if payload.startswith("DCACCOUNT:") or payload.startswith("http"):
                    bot.rpc.add_transport_from_qr(accid, payload)
                    _send(bot, accid, chat_id, "✅ Backup transport added via chatmail URI.")
                else:
                    parts = payload.split(None, 1)
                    if len(parts) < 2:
                        _send(bot, accid, chat_id,
                              "❌ Provide both address and password:\n/addtransport user@example.com password123")
                        return
                    t_addr, t_pw = parts[0], parts[1]
                    bot.rpc.add_or_update_transport(accid, {"addr": t_addr, "password": t_pw})
                    _send(bot, accid, chat_id, f"✅ Backup transport `{t_addr}` added.")
            except Exception as e:
                bot.logger.error(f"Failed to add transport: {e}")
                _send(bot, accid, chat_id, "❌ Failed to add transport. Check server logs.")
        finally:
            # the message holds the relay password: do not keep it in the chat
            _discard(bot, accid, msg)

    elif cmd == "/rmtransport":
        t_addr = text[len("/rmtransport"):].strip()
        if not t_addr:
            _send(bot, accid, chat_id, "Usage: /rmtransport user@example.com")
            return

        try:
            transports = bot.rpc.list_transports(accid)
            transport_addrs = [
                (t.get('addr', '') if isinstance(t, dict) else getattr(t, 'addr', ''))
                for t in transports
            ]
            if len(transport_addrs) <= 1:
                _send(bot, accid, chat_id, "❌ Cannot remove the last transport. Add another one first.")
                return
            if t_addr not in transport_addrs:
                _send(bot, accid, chat_id, f"❌ Transport `{t_addr}` not found. Use /transports to see configured relays.")
                return
            bot.rpc.delete_transport(accid, t_addr)
            _send(bot, accid, chat_id, f"✅ Transport `{t_addr}` removed.")
        except Exception as e:
            bot.logger.error(f"Failed to remove transport: {e}")
            _send(bot, accid, chat_id, "❌ Failed to remove transport. Check server logs.")

    elif cmd in ("/setprimary", "/resilient"):
        _send(bot, accid, chat_id, f"⚠️ {cmd} is deprecated and disabled. {RELAY_SELECTION_NOTE}")

    else:
        # Never publish text that starts with "/": a mistyped command can hold a password
        _send(bot, accid, chat_id, f"❓ Unknown command {cmd[:40]}. See /help. Nothing was published.")


# None = no filter. The library's default is_bot=False would never hand us messages from bot
# accounts, and they have to be deleted like any other message we do not act on.
@dc_cli.on(events.NewMessage(is_bot=None, is_info=None))
def on_new_message(bot, accid: int, event):
    msg = event.msg
    # from a bot account, or a system message: never answered, never published
    automated = getattr(msg, "is_info", False) is True or getattr(msg, "is_bot", False) is True
    contact_id = msg.from_id
    if not contact_id:
        return

    # Don't process bot's own messages
    contact = bot.rpc.get_contact(accid, contact_id)
    if contact.get("is_self"):
        return

    sender_email = contact.get("address", "")
    chat_id = msg.chat_id
    text = (msg.text or "").strip()

    # The bot works in 1:1 chats only. In a group it stays silent (nobody can use it to reach the
    # relay's send quota or the blog) and drops the message.
    private = _chat_is_private(bot, accid, chat_id)
    if private is None:
        # The core cannot say right now: do nothing, and keep the message (it may be the admin's
        # post). An older draft must not stay behind for /publish to pick up instead.
        if not automated:
            with _state_lock:
                _drafts.pop((accid, chat_id), None)
        logger.warning("Chat type unknown: message left unhandled, send it again")
        return
    if not private:
        _discard(bot, accid, msg)
        return

    if automated:
        if not _is_admin(bot, accid, contact_id, sender_email):
            _discard(bot, accid, msg)
        return

    cmd = text.split()[0].lower() if text.startswith("/") else None

    # Open to everyone, and cheap: the key is looked up only once the shared reply allowance is used
    # up, so that the admin still gets an answer then
    if cmd in PUBLIC_COMMANDS:
        _discard(bot, accid, msg)
        if _allow_reply("public", accid, contact_id, PUBLIC_REPLY_INTERVAL) and (
                _take_stranger_reply() or _is_admin(bot, accid, contact_id, sender_email)):
            if cmd == "/donate":
                _send(bot, accid, chat_id,
                      "☕ Support Delta Chat Publish Bot development!\n\n"
                      "Donate link: https://gluek.info/donate\n"
                      "Thank you for your support!")
            else:
                _send(bot, accid, chat_id, get_help_message())
        return

    if cmd == "/initadmin":
        _handle_initadmin(bot, accid, chat_id, msg, text, contact_id, sender_email)
        return

    if not _is_admin(bot, accid, contact_id, sender_email):
        _deny(bot, accid, chat_id, msg, contact_id, sender_email)
        return

    if cmd:
        _handle_admin_command(bot, accid, chat_id, msg, text, cmd)
    else:
        _handle_post(bot, accid, chat_id, msg, text)


def ensure_configured_account(bot, args) -> None:
    """On `serve` without a configured account, create one so a new bot needs no `init` step.

    ADDR/MAIL_PW (an existing email account) or RELAY (a chatmail relay) from the environment are
    used when set. Otherwise init_transports (core 2.62+) with no QR code probes the core's built-in
    chatmail relay list, configures the fastest one and later adds further relays in the background.
    An explicit `bot.py init <addr> <password>` or `bot.py init DCACCOUNT:...` still works and takes
    precedence."""
    if getattr(getattr(args, "cmd", None), "__name__", "") != "_serve_cmd":
        return
    accids = [args.account] if getattr(args, "account", None) else bot.rpc.get_all_account_ids()
    if any(bot.rpc.is_configured(a) for a in accids):
        return
    accid = accids[0] if accids else bot.rpc.add_account()
    try:
        bot.rpc.set_config(accid, "bot", "1")
        addr = (os.getenv("ADDR") or "").strip()
        mail_pw = os.getenv("MAIL_PW")
        relay = (os.getenv("RELAY") or "").strip()
        if addr and mail_pw:
            bot.logger.info(f"No configured account: configuring {addr} from ADDR/MAIL_PW...")
            params = {"addr": addr, "password": mail_pw}
            mail_server = os.getenv("MAIL_SERVER")
            mail_port = os.getenv("MAIL_PORT")
            if mail_server:
                params["mail_server"] = mail_server
            if mail_port:
                params["mail_port"] = mail_port
            bot.rpc.add_or_update_transport(accid, params)
        elif relay:
            bot.logger.info(f"No configured account: creating one on relay '{relay}' (RELAY)...")
            qr_uri = relay if (relay.startswith("DCACCOUNT:") or relay.startswith("http")) else f"DCACCOUNT:{relay}"
            bot.rpc.add_transport_from_qr(accid, qr_uri)
        else:
            bot.logger.info("No configured account: creating one on a chatmail relay chosen by the core...")
            bot.rpc.init_transports(accid, None)
        bot.logger.info(f"Account created: {dc_fingerprint.get_self_addr(bot.rpc, accid)}")
    except Exception as e:
        # serve then exits with "no configured accounts" and the container restart retries
        bot.logger.error(f"Automatic account creation failed: {e}")


@dc_cli.on_init
def on_init(bot, args):
    ensure_configured_account(bot, args)

    accounts = bot.rpc.get_all_account_ids()
    if not accounts:
        accid = bot.rpc.add_account()
    else:
        accid = accounts[0]

    # Configure bot profile metadata from environment variables
    bot_name = os.environ.get("DISPLAY_NAME")
    if not bot_name and os.path.exists("/data/options.json"):
        try:
            with open("/data/options.json", "r", encoding="utf-8") as f:
                opts = json.load(f)
                bot_name = opts.get("display_name", "").strip()
        except Exception:
            pass
    if not bot_name:
        bot_name = "Delta Chat Publish Bot"
    bot.rpc.set_config(accid, "displayname", bot_name)

    status_text = os.environ.get("STATUS_TEXT")
    if not status_text and os.path.exists("/data/options.json"):
        try:
            with open("/data/options.json", "r", encoding="utf-8") as f:
                opts = json.load(f)
                status_text = opts.get("status_text", "").strip()
        except Exception:
            pass
    if not status_text:
        status_text = "Publishes blog posts directly to Git/Astro via Delta Chat"
    bot.rpc.set_config(accid, "selfstatus", status_text)

    # Bound the core's storage: strangers can send messages and attachments that the core keeps
    # for ever. Delete everything on this device after DELETE_DEVICE_AFTER seconds (default one
    # day, 0 = keep), and do not auto-download messages larger than the attachment limit (plus base64 overhead).
    try:
        delete_after = int(os.environ.get("DELETE_DEVICE_AFTER", "86400"))
    except ValueError:
        delete_after = 86400
    # Every account in the profile is served, so every one gets the limits (once, at start)
    for limited in accounts or [accid]:
        try:
            bot.rpc.set_config(limited, "delete_device_after", str(max(delete_after, 0)))
            bot.rpc.set_config(limited, "download_limit", str(_max_attachment_bytes() * 4 // 3 + 1024 * 1024))
        except Exception as e:
            bot.logger.error(f"Could not set the storage limits of account {limited}: {e}")

    avatar_env = os.environ.get("AVATAR_PATH")
    avatar_paths = []
    base_dir = os.path.dirname(os.path.abspath(__file__))
    if avatar_env:
        if os.path.isabs(avatar_env):
            avatar_paths.append(avatar_env)
        else:
            avatar_paths.append(os.path.join(base_dir, avatar_env))
            avatar_paths.append(os.path.abspath(avatar_env))

    avatar_paths.extend([
        os.path.join(base_dir, "avatar.png"),
        os.path.join(base_dir, "avatar.jpg"),
        os.path.join(base_dir, "icon.png"),
        os.path.join(base_dir, "icon.jpg")
    ])

    for path in avatar_paths:
        if os.path.exists(path):
            bot.rpc.set_config(accid, "selfavatar", path)
            break


@dc_cli.on_start
def on_start(bot, _args):
    bot.logger.info(f"🚀 Delta Chat Publish Bot v{VERSION} is running. Waiting for events...")
    if not database.get_admin_fingerprint():
        bot.logger.warning(
            "No valid admin key fingerprint is configured: every message is refused. Set "
            "ADMIN_DC_FINGERPRINT in .env, run set_admin.py --fingerprint, or set ADMIN_CLAIM_CODE "
            "and send /initadmin <code> in a private chat."
        )

    # Periodic cleanup of old database records and flushing transport stats
    def _bg_cleanup_worker():
        while True:
            try:
                time.sleep(3600)
                database.cleanup_old_records()
            except Exception as e:
                bot.logger.error(f"Error in background cleanup: {e}")
    threading.Thread(target=_bg_cleanup_worker, daemon=True).start()

    try:
        import io
        try:
            import qrcode
        except ImportError:
            qrcode = None

        accounts = bot.rpc.get_all_account_ids()
        if accounts:
            accid = accounts[0]
            qrdata = None
            for _ in range(10):
                try:
                    if bot.rpc.is_configured(accid):
                        qrdata = bot.rpc.get_chat_securejoin_qr_code(accid, None)
                        if qrdata:
                            break
                except Exception:
                    pass
                time.sleep(0.5)

            if qrdata:
                print("\n" + "=" * 50)
                print("To add this bot, scan the QR code or copy the link:\n")
                if qrcode:
                    qr = qrcode.QRCode(version=1, box_size=1, border=2)
                    qr.add_data(qrdata)
                    qr.make(fit=True)
                    f = io.StringIO()
                    qr.print_ascii(out=f)
                    print(f.getvalue(), flush=True)
                print(qrdata, flush=True)
                print("=" * 50 + "\n", flush=True)
    except Exception as e:
        bot.logger.error(f"Failed to generate QR code: {e}")


def main():
    database.init_db()
    logger.info(f"Starting Delta Chat Publish Bot v{VERSION}...")
    
    # Parse CLI arguments and start bot
    dc_cli.start()


if __name__ == "__main__":
    main()
