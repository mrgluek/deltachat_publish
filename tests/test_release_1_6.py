"""1.6.0: bot behaviour, driven through on_new_message."""
import base64
import contextlib
import io
import os
import sys
import tempfile
import tracemalloc
import unittest
import zlib
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

# imported first: it installs the library stand-ins and the temporary database
from test_audit_fixes import ADMIN_FP, OTHER_FP, Base, event, info, make_bot, sent

import attachments
import bot
import database
import set_admin

try:
    from deltachat2 import events
    from deltachat2.types import NewMsgEvent
    REAL_LIBRARY = isinstance(NewMsgEvent, type)
except ImportError:
    REAL_LIBRARY = False


def deleted(b):
    return [c[0][1][0] for c in b.rpc.delete_messages.call_args_list]


def flagged(text, *, is_bot=False, is_info=False, msg_id=1, from_id=10, file=None):
    e = event(text, msg_id=msg_id, from_id=from_id, is_info=is_info, file=file)
    e.msg.is_bot = is_bot
    return e


class TestStrangerCleanup(Base):
    def test_public_commands_are_deleted(self):
        self.make_admin()
        b = make_bot(peer_fp=OTHER_FP)
        for i, cmd in enumerate(("/help", "/start", "/donate", "/help with a caption")):
            bot.on_new_message(b, 1, event(cmd, msg_id=50 + i))
        self.assertEqual(deleted(b), [50, 51, 52, 53])

    def test_bot_and_info_messages_from_strangers_are_deleted_without_a_reply(self):
        self.make_admin()
        b = make_bot(peer_fp=OTHER_FP)
        bot.on_new_message(b, 1, flagged("hi", is_bot=True, msg_id=60))
        bot.on_new_message(b, 1, flagged("/help", is_bot=True, msg_id=61))
        bot.on_new_message(b, 1, flagged("group image changed", is_info=True, msg_id=62))
        self.assertEqual(deleted(b), [60, 61, 62])
        b.rpc.send_msg.assert_not_called()

    def test_admins_system_message_is_kept_and_never_published(self):
        self.make_admin()
        b = make_bot()
        bot.on_new_message(b, 1, flagged("Timer changed", is_info=True))
        bot.on_new_message(b, 1, flagged("Title\nbody", is_bot=True))
        b.rpc.delete_messages.assert_not_called()
        b.rpc.send_msg.assert_not_called()
        self.commit_mock.assert_not_called()

    @unittest.skipUnless(REAL_LIBRARY, "needs deltachat2")
    def test_the_registered_filter_lets_bot_and_info_messages_through(self):
        filters = [f for hook, f in bot.dc_cli._hooks if isinstance(f, events.NewMessage)]
        self.assertEqual(len(filters), 1)
        for is_bot, is_info in ((False, False), (True, False), (False, True), (True, True)):
            msg = SimpleNamespace(is_bot=is_bot, is_info=is_info, from_id=10, text="x")
            self.assertTrue(filters[0].filter(NewMsgEvent(command="", payload="", msg=msg)), (is_bot, is_info))
        own = SimpleNamespace(is_bot=True, is_info=False, from_id=1, text="x")
        self.assertFalse(filters[0].filter(NewMsgEvent(command="", payload="", msg=own)))

    def test_automated_flood_costs_a_delete_and_no_reply(self):
        self.make_admin()
        b = make_bot(peer_fp=OTHER_FP)
        for i in range(1000):
            bot.on_new_message(b, 1, flagged("x", is_bot=True, msg_id=i + 1))
        self.assertEqual(b.rpc.delete_messages.call_count, 1000)
        self.assertLessEqual(b.rpc.get_contact_encryption_info.call_count, 1)
        self.assertLessEqual(len(b.rpc.method_calls), 2 * 1000 + 10)


class TestAccountsAreSeparate(Base):
    """Contact and chat ids are only unique within one account."""

    def two_accounts(self):
        b = make_bot()
        b.rpc.get_contact_encryption_info.side_effect = lambda accid, cid: info(ADMIN_FP if accid == 1 else OTHER_FP)
        return b

    def test_admin_status_does_not_carry_over_to_another_account(self):
        self.make_admin()
        b = self.two_accounts()
        bot.on_new_message(b, 1, event("/list"))
        bot.on_new_message(b, 2, event("Title\nbody"))
        bot.on_new_message(b, 2, event("/publish"))
        self.commit_mock.assert_not_called()
        self.assertIn("Access Denied", sent(b)[1])

    def test_drafts_are_per_account(self):
        self.make_admin()
        b = make_bot()
        bot.on_new_message(b, 1, event("One\nbody"))
        bot.on_new_message(b, 2, event("/cancel"))
        bot.on_new_message(b, 2, event("/publish"))
        self.commit_mock.assert_not_called()
        bot.on_new_message(b, 1, event("/publish"))
        self.commit_mock.assert_called_once()

    def test_reply_limits_are_per_account(self):
        b = make_bot()
        bot.on_new_message(b, 1, event("/help"))
        bot.on_new_message(b, 2, event("/help"))
        self.assertEqual(len(sent(b)), 2)

    def test_on_init_limits_every_account(self):
        b = MagicMock()
        b.rpc.get_all_account_ids.return_value = [1, 2]
        with patch.object(bot, "ensure_configured_account"):
            bot.on_init(b, SimpleNamespace())
        limited = {c[0][0] for c in b.rpc.set_config.call_args_list if c[0][1] == "download_limit"}
        self.assertEqual(limited, {1, 2})
        self.assertEqual({c[0][0] for c in b.rpc.set_config.call_args_list if c[0][1] == "delete_device_after"},
                         {1, 2})


class TestSharedReplyAllowance(Base):
    def test_default_limit(self):
        self.assertEqual((bot.STRANGER_REPLY_LIMIT, bot.STRANGER_REPLY_WINDOW), (20, 3600.0))

    def test_many_identities_share_one_allowance(self):
        self.make_admin()
        b = make_bot(peer_fp=OTHER_FP)
        now = bot.time.monotonic()
        with patch.object(bot.time, "monotonic", return_value=now):
            for i in range(300):
                bot.on_new_message(b, 1, event("spam", from_id=100 + i, chat_id=100 + i))
                bot.on_new_message(b, 1, event("/help", from_id=1000 + i, chat_id=1000 + i))
        self.assertEqual(len(sent(b)), 20)
        self.assertEqual(b.rpc.delete_messages.call_count, 600)
        # a third of the window later, a third of the allowance is back
        with patch.object(bot.time, "monotonic", return_value=now + 1200.5):
            for i in range(50):
                bot.on_new_message(b, 1, event("spam", from_id=5000 + i, chat_id=5000 + i))
        self.assertEqual(len(sent(b)), 26)

    def test_admin_is_answered_when_the_allowance_is_used_up(self):
        self.make_admin()
        b = make_bot()
        b.rpc.get_contact_encryption_info.side_effect = lambda accid, cid: info(ADMIN_FP if cid == 10 else OTHER_FP)
        for i in range(100):
            bot.on_new_message(b, 1, event("spam", from_id=100 + i, chat_id=100 + i))
        before = len(sent(b))
        bot.on_new_message(b, 1, event("/help"))
        bot.on_new_message(b, 1, event("/list", msg_id=2))
        self.assertEqual(len(sent(b)), before + 2)
        self.assertIn("Available Commands", sent(b)[-2])


class TestUnknownChatType(Base):
    def test_message_is_kept_when_the_core_cannot_say(self):
        self.make_admin()
        b = make_bot()
        b.rpc.get_basic_chat_info.side_effect = RuntimeError("busy")
        b.rpc.get_full_chat_by_id.side_effect = RuntimeError("busy")
        bot.on_new_message(b, 1, event("My post\nbody", msg_id=9))
        b.rpc.delete_messages.assert_not_called()
        b.rpc.send_msg.assert_not_called()
        self.commit_mock.assert_not_called()

    def test_an_older_draft_is_not_left_to_be_published(self):
        self.make_admin()
        b = make_bot()
        bot.on_new_message(b, 1, event("Old\nbody"))
        bot._chat_private.clear()
        b.rpc.get_basic_chat_info.side_effect = [RuntimeError("busy"), {"chatType": "Single"}]
        b.rpc.get_full_chat_by_id.side_effect = RuntimeError("busy")
        bot.on_new_message(b, 1, event("New\nbody"))
        bot.on_new_message(b, 1, event("/publish"))
        self.commit_mock.assert_not_called()


def jpeg_segment(marker, payload):
    return bytes((0xFF, marker)) + (len(payload) + 2).to_bytes(2, "big") + payload


def exif(orientation):
    """A little-endian EXIF block: orientation, plus text that stands for the GPS position."""
    tiff = (b"II*\x00\x08\x00\x00\x00\x01\x00\x12\x01\x03\x00\x01\x00\x00\x00"
            + orientation.to_bytes(2, "little") + b"\x00\x00\x00\x00\x00\x00GPS-SECRET")
    return b"Exif\x00\x00" + tiff


def jpeg_with_metadata():
    return (b"\xff\xd8" + jpeg_segment(0xE0, b"JFIF\x00rest") + jpeg_segment(0xE1, exif(6))
            + jpeg_segment(0xE1, b"http://ns.adobe.com/xap/1.0/\x00XMP-SECRET")
            + jpeg_segment(0xE2, b"ICC_PROFILE\x00profile") + jpeg_segment(0xE2, b"MPF\x00MPF-SECRET")
            + jpeg_segment(0xED, b"IPTC-SECRET") + jpeg_segment(0xFE, b"COMMENT-SECRET")
            + jpeg_segment(0xDB, b"\x00tables") + jpeg_segment(0xDA, b"\x01scan")
            + b"data\xff\x00more\xff\xd0rest" + jpeg_segment(0xC4, b"huffman")
            + jpeg_segment(0xDA, b"\x01scan2") + b"tail\xff\xd9" + b"TRAILING-SECRET")


def png_chunk(kind, payload):
    return len(payload).to_bytes(4, "big") + kind + payload + zlib.crc32(kind + payload).to_bytes(4, "big")


def webp(*chunks):
    body = b"WEBP" + b"".join(k + len(v).to_bytes(4, "little") + v + b"\x00" * (len(v) & 1) for k, v in chunks)
    return b"RIFF" + len(body).to_bytes(4, "little") + body


class Attachments(Base):
    def post(self, name, content):
        """Sends the admin's post with a file called `name`, then /publish. Returns the bot."""
        self.make_admin()
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        path = os.path.join(folder.name, name)
        with open(path, "wb") as f:
            f.write(content)
        b = make_bot()
        bot.on_new_message(b, 1, event("Title\nbody", file=path))
        bot.on_new_message(b, 1, event("/publish"))
        return b

    def committed(self):
        files = self.commit_mock.call_args[0][0]
        return (files[1]["path"], base64.b64decode(files[1]["content"]),
                base64.b64decode(files[0]["content"]).decode("utf-8"))


class TestAttachments(Attachments):
    def test_active_content_is_refused(self):
        for name in ("page.html", "drawing.svg", "extra.md", "extra.mdx", "script.js", "noextension"):
            b = self.post(name, b"<script>x</script>")
            self.assertIn("cannot be published", sent(b)[0], name)
            self.assertIn("Nothing to publish", sent(b)[-1], name)
        self.commit_mock.assert_not_called()

    def test_content_must_match_the_extension(self):
        b = self.post("photo.jpg", b"<html>not a photo</html>")
        self.assertIn("does not match", sent(b)[0])
        self.commit_mock.assert_not_called()

    def test_name_comes_from_the_content_not_from_the_sender(self):
        self.post("a](x) <b>.PDF", b"%PDF-1.7 text")
        path, content, markdown = self.committed()
        self.assertRegex(path, r"^public/images/title/[0-9a-f]{16}\.pdf$")
        self.assertEqual(content, b"%PDF-1.7 text")
        self.assertNotIn("a](x)", markdown)

    def test_jpeg_metadata_is_removed_and_orientation_kept(self):
        self.post("photo.jpeg", jpeg_with_metadata())
        path, content, _ = self.committed()
        self.assertTrue(path.endswith(".jpg"))
        self.assertNotIn(b"SECRET", content)
        for kept in (b"JFIF", b"ICC_PROFILE\x00profile", b"tables", b"data\xff\x00more\xff\xd0rest", b"huffman",
                     b"scan2", b"tail\xff\xd9"):
            self.assertIn(kept, content)
        self.assertTrue(content.startswith(b"\xff\xd8\xff\xe0"))
        self.assertTrue(content.endswith(b"\xff\xd9"))
        at = content.index(b"Exif\x00\x00")
        self.assertIn(b"\x01\x12\x00\x03\x00\x00\x00\x01\x00\x06", content[at:at + 40])

    def test_png_metadata_is_removed(self):
        sig = b"\x89PNG\r\n\x1a\n"
        keep = png_chunk(b"IHDR", b"\x00" * 13) + png_chunk(b"IDAT", b"pixels") + png_chunk(b"IEND", b"")
        data = (sig + png_chunk(b"IHDR", b"\x00" * 13) + png_chunk(b"tEXt", b"k\x00TEXT-SECRET")
                + png_chunk(b"eXIf", exif(1)[6:]) + png_chunk(b"IDAT", b"pixels") + png_chunk(b"IEND", b"")
                + b"TRAILING-SECRET")
        self.post("shot.png", data)
        self.assertEqual(self.committed()[1], sig + keep)

    def test_webp_metadata_is_removed(self):
        data = webp((b"VP8X", b"\x2c" + b"\x00" * 9), (b"VP8 ", b"pixels!"), (b"EXIF", b"EXIF-SECRET"),
                    (b"XMP ", b"XMP-SECRET"))
        self.post("shot.webp", data)
        self.assertEqual(self.committed()[1], webp((b"VP8X", b"\x20" + b"\x00" * 9), (b"VP8 ", b"pixels!")))

    def test_webp_orientation_is_kept(self):
        self.post("shot.webp", webp((b"VP8X", b"\x08" + b"\x00" * 9), (b"VP8 ", b"pixels"), (b"EXIF", exif(6)[6:])))
        content = self.committed()[1]
        self.assertNotIn(b"SECRET", content)
        self.assertEqual(content[20] & 0x08, 0x08)
        self.assertIn(b"EXIF\x1a\x00\x00\x00MM\x00*", content)
        self.assertIn(b"\x01\x12\x00\x03\x00\x00\x00\x01\x00\x06", content)
        self.assertEqual(int.from_bytes(content[4:8], "little"), len(content) - 8)

    def test_damaged_image_is_not_published(self):
        b = self.post("photo.jpg", b"\xff\xd8\xff\xe1\xff\xff short")
        self.assertIn("damaged", sent(b)[-1])
        self.commit_mock.assert_not_called()


class TestAllowedMedia(Attachments):
    def test_audio_and_video_types_are_committed_unchanged(self):
        samples = {
            "clip.webm": b"\x1a\x45\xdf\xa3 webm data",
            "clip.mp4": b"\x00\x00\x00\x18ftypisom data",
            "voice.m4a": b"\x00\x00\x00\x18ftypM4A  data",
            "clip.MOV": b"\x00\x00\x00\x14ftypqt   data",
            "still.avif": b"\x00\x00\x00\x1cftypavif data",
        }
        for name, content in samples.items():
            self.post(name, content)
            path, committed, _ = self.committed()
            self.assertRegex(path, r"/[0-9a-f]{16}\." + name.rsplit(".", 1)[1].lower() + "$", name)
            self.assertEqual(committed, content, name)
        self.assertEqual(self.commit_mock.call_count, len(samples))


class TestImageBlockLimits(unittest.TestCase):
    """A file made of very many tiny blocks is refused before it costs memory."""

    SIZE = 4 * 1024 * 1024

    def assert_refused_cheaply(self, data, ext):
        tracemalloc.start()
        try:
            with self.assertRaises(attachments.AttachmentError):
                attachments.prepare(data, ext)
            peak = tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()
        self.assertLess(peak, 2 * self.SIZE)

    def test_default_limit(self):
        self.assertEqual(attachments.MAX_BLOCKS, 10_000)

    def test_jpeg_markers_outside_compressed_data(self):
        for marker in (b"\xff\xd0", b"\xff\xd7", b"\xff\x01"):
            self.assert_refused_cheaply(b"\xff\xd8" + marker * (self.SIZE // 2) + b"\xff\xd9", "jpg")
            with self.assertRaises(attachments.AttachmentError):
                attachments.prepare(b"\xff\xd8" + marker + b"\xff\xd9", "jpg")

    def test_too_many_jpeg_segments(self):
        self.assert_refused_cheaply(b"\xff\xd8" + b"\xff\xdb\x00\x02" * (self.SIZE // 4) + b"\xff\xd9", "jpg")

    def test_too_many_png_chunks(self):
        self.assert_refused_cheaply(b"\x89PNG\r\n\x1a\n" + png_chunk(b"IDAT", b"") * (self.SIZE // 12), "png")

    def test_too_many_webp_chunks(self):
        self.assert_refused_cheaply(webp(*[(b"VP8 ", b"")] * (self.SIZE // 8)), "webp")

    def test_many_blocks_within_the_limit_are_fine(self):
        data = b"\xff\xd8" + jpeg_segment(0xDB, b"t") * attachments.MAX_BLOCKS + b"\xff\xd9"
        self.assertEqual(attachments.prepare(data, "jpg")[1], data)


class TestRevoke(Base):
    def reset(self, **env):
        out = io.StringIO()
        with patch.dict(os.environ, env), patch.object(sys, "argv", ["set_admin.py", "--reset"]), \
                contextlib.redirect_stdout(out):
            set_admin.main()
        return out.getvalue()

    def test_reset_also_revokes_the_admin_from_the_environment(self):
        with patch.dict(os.environ, {"ADMIN_DC_FINGERPRINT": ADMIN_FP}):
            self.make_admin()
            printed = self.reset()
            self.assertIsNone(database.get_admin_fingerprint())
            self.assertFalse(database.is_authorized_sender("", ADMIN_FP))
            self.assertIn("ADMIN_DC_FINGERPRINT is still set", printed)
            database.set_admin_fingerprint(OTHER_FP)
            self.assertEqual(database.get_admin_fingerprint(), OTHER_FP)

    def test_reset_asks_for_a_restart(self):
        printed = self.reset()
        self.assertIn("Restart the container now", printed)
        self.assertIn("2 minutes", printed)

    def test_reset_warns_about_a_claim_code_without_printing_it(self):
        printed = self.reset(ADMIN_CLAIM_CODE="c0de-c0de")
        self.assertIn("ADMIN_CLAIM_CODE is still set", printed)
        self.assertNotIn("c0de-c0de", printed)


if __name__ == "__main__":
    unittest.main()
