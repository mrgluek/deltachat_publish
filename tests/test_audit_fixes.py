"""1.5.0: fixes from the security and load audit of 1.4.1."""
import base64
import json
import os
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

# Stand-ins when the Delta Chat libraries are not installed
try:
    import deltachat2  # noqa: F401
except ImportError:
    mock_dc2 = MagicMock()

    class MsgData:
        def __init__(self, text="", file="", override_sender_name=None):
            self.text = text
            self.file = file
    mock_dc2.MsgData = MsgData
    sys.modules["deltachat2"] = mock_dc2
try:
    import deltabot_cli  # noqa: F401
except ImportError:
    class MockBotCli:
        def __init__(self, *args, **kwargs):
            pass

        def on(self, *args, **kwargs):
            return lambda func: func

        def on_init(self, func):
            return func

        def on_start(self, func):
            return func

        def start(self):
            pass
    mock_dbc = MagicMock()
    mock_dbc.BotCli = MockBotCli
    sys.modules["deltabot_cli"] = mock_dbc

tmp_db = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
os.environ["DB_PATH"] = tmp_db.name

import bot
import database
import post_builder

SELF_FP = "D58B5E6C55482F94F9F5B84B6FB9FE3AD2658082"
ADMIN_FP = "0ECC037BAD768C41CA99B1F5F0B80E7D5DB13122"
OTHER_FP = "1111111111111111111111111111111111111111"


def info(fp):
    return (f"Messages are end-to-end encrypted.\nFingerprints:\n\nMe:\n{SELF_FP}\n\n"
            f"Peer:\n{fp}\n\nRelays:\npeer@example.net")


def make_bot(peer_fp=ADMIN_FP, private=True):
    b = MagicMock()
    b.rpc.get_chat_securejoin_qr_code.return_value = f"https://i.delta.chat/#{SELF_FP}&v=3&i=a&s=b"
    b.rpc.get_contact.return_value = {"address": "peer@example.net", "is_self": False}
    b.rpc.get_contact_encryption_info.return_value = info(peer_fp)
    b.rpc.get_basic_chat_info.return_value = {"chatType": "Single" if private else "Group"}
    return b


def event(text, file=None, from_id=10, chat_id=42, msg_id=1, is_info=False):
    return SimpleNamespace(msg=SimpleNamespace(
        id=msg_id, from_id=from_id, chat_id=chat_id, text=text, file=file, is_info=is_info))


def sent(b):
    return [c[0][2].text for c in b.rpc.send_msg.call_args_list]


class Base(unittest.TestCase):
    def setUp(self):
        database.init_db()
        bot._reset_state()
        database.set_admin_fingerprint("")
        os.environ.pop("ADMIN_DC_FINGERPRINT", None)
        os.environ.pop("PUBLISH_CONFIRM", None)
        self.run_inline = patch.object(bot, "_run_async", lambda fn: fn())
        self.run_inline.start()
        self.commit = patch.object(bot.forgejo_client, "commit_files", return_value={"commit": {"sha": "abcdef123"}})
        self.commit_mock = self.commit.start()
        self.addCleanup(self.run_inline.stop)
        self.addCleanup(self.commit.stop)

    def make_admin(self):
        database.set_admin_fingerprint(ADMIN_FP)


class TestH1UnknownCommand(Base):
    def test_mistyped_command_is_not_published(self):
        self.make_admin()
        b = make_bot()
        for text in ("/addtransprt bot@relay.example hunter2", "/satus", "/liste now", "/"):
            bot.on_new_message(b, 1, event(text))
        self.commit_mock.assert_not_called()
        for reply in sent(b):
            self.assertIn("Unknown command", reply)
            self.assertNotIn("hunter2", reply)
        self.assertEqual(len(sent(b)), 4)


class TestH2FingerprintOnly(Base):
    def test_help_does_not_reveal_admin_address(self):
        database.set_config("admin_dc_email", "secret-admin@example.org")
        b = make_bot()
        bot.on_new_message(b, 1, event("/help"))
        text = sent(b)[0]
        self.assertNotIn("secret-admin@example.org", text)
        self.assertNotIn("Owner", text)

    def test_no_fingerprint_denies_even_the_admin_address(self):
        database.set_config("admin_dc_email", "peer@example.net")
        b = make_bot()
        bot.on_new_message(b, 1, event("Title\nbody"))
        self.commit_mock.assert_not_called()
        self.assertIn("Access Denied", sent(b)[0])

    def test_no_fingerprint_means_no_key_lookup(self):
        b = make_bot()
        bot.on_new_message(b, 1, event("hello"))
        b.rpc.get_contact_encryption_info.assert_not_called()


class TestM1ConfirmAndScope(Base):
    def test_info_messages_are_ignored(self):
        self.make_admin()
        b = make_bot()
        bot.on_new_message(b, 1, event("Disappearing messages timer changed", is_info=True))
        b.rpc.send_msg.assert_not_called()
        self.commit_mock.assert_not_called()

    def test_admin_in_group_is_not_published_or_answered(self):
        self.make_admin()
        b = make_bot(private=False)
        bot.on_new_message(b, 1, event("Title\nbody"))
        bot.on_new_message(b, 1, event("/status"))
        b.rpc.send_msg.assert_not_called()
        self.commit_mock.assert_not_called()

    def test_plain_message_is_a_draft_until_publish(self):
        self.make_admin()
        b = make_bot()
        bot.on_new_message(b, 1, event("My Title\nbody"))
        self.commit_mock.assert_not_called()
        self.assertIn("/publish", sent(b)[0])
        bot.on_new_message(b, 1, event("/publish"))
        self.commit_mock.assert_called_once()
        self.assertIn("Successfully Published", sent(b)[-1])

    def test_cancel_drops_the_draft(self):
        self.make_admin()
        b = make_bot()
        bot.on_new_message(b, 1, event("My Title\nbody"))
        bot.on_new_message(b, 1, event("/cancel"))
        bot.on_new_message(b, 1, event("/publish"))
        self.commit_mock.assert_not_called()
        self.assertIn("Nothing to publish", sent(b)[-1])

    def test_refused_message_drops_older_draft(self):
        self.make_admin()
        b = make_bot()
        bot.on_new_message(b, 1, event("A\nx"))
        with patch.dict(os.environ, {"MAX_ATTACHMENT_MB": "0.0001"}):
            with tempfile.NamedTemporaryFile(delete=False) as f:
                f.write(b"x" * 500)
            self.addCleanup(os.unlink, f.name)
            bot.on_new_message(b, 1, event("B\nx", file=f.name))
        bot.on_new_message(b, 1, event("/publish"))
        self.commit_mock.assert_not_called()

    def test_keyless_verdict_is_short_lived(self):
        self.make_admin()
        b = make_bot()
        b.rpc.get_contact_encryption_info.return_value = "No encryption."
        bot.on_new_message(b, 1, event("hi"))
        b.rpc.get_contact_encryption_info.return_value = info(ADMIN_FP)
        with patch.object(bot.time, "monotonic", return_value=bot.time.monotonic() + 6):
            bot.on_new_message(b, 1, event("T\nb"))
        self.assertIn("Draft", sent(b)[-1])

    def test_new_message_replaces_the_draft_and_it_expires(self):
        self.make_admin()
        b = make_bot()
        bot.on_new_message(b, 1, event("First\nx"))
        bot.on_new_message(b, 1, event("Second\ny"))
        bot.on_new_message(b, 1, event("/publish"))
        files = self.commit_mock.call_args[0][0]
        self.assertTrue(files[0]["path"].endswith("second.md"))
        bot.on_new_message(b, 1, event("Third\nz"))
        with patch.object(bot.time, "monotonic", return_value=bot.time.monotonic() + bot.DRAFT_TTL + 5):
            bot.on_new_message(b, 1, event("/publish"))
        self.assertEqual(self.commit_mock.call_count, 1)

    def test_confirmation_can_be_switched_off(self):
        self.make_admin()
        os.environ["PUBLISH_CONFIRM"] = "false"
        b = make_bot()
        bot.on_new_message(b, 1, event("My Title\nbody"))
        self.commit_mock.assert_called_once()

    def test_drafts_are_bounded(self):
        self.make_admin()
        b = make_bot()
        for chat in range(100):
            bot.on_new_message(b, 1, event("T\nb", chat_id=1000 + chat))
        self.assertLessEqual(len(bot._drafts), bot.MAX_DRAFTS)


class TestM2DenialRateLimit(Base):
    def test_one_denial_per_contact_per_day(self):
        self.make_admin()
        b = make_bot(peer_fp=OTHER_FP)
        for i in range(500):
            bot.on_new_message(b, 1, event("spam", msg_id=i + 1))
        self.assertEqual(len(sent(b)), 1)
        self.assertIn("Access Denied", sent(b)[0])
        self.assertNotIn("initadmin", sent(b)[0])
        # a second contact gets its own single answer
        for i in range(10):
            bot.on_new_message(b, 1, event("spam", from_id=11))
        self.assertEqual(len(sent(b)), 2)
        with patch.object(bot.time, "monotonic", return_value=bot.time.monotonic() + bot.DENIAL_INTERVAL + 1):
            bot.on_new_message(b, 1, event("spam"))
        self.assertEqual(len(sent(b)), 3)

    def test_group_stranger_gets_no_reply(self):
        self.make_admin()
        b = make_bot(peer_fp=OTHER_FP, private=False)
        for i in range(50):
            bot.on_new_message(b, 1, event("hi", msg_id=i + 1))
        b.rpc.send_msg.assert_not_called()

    def test_state_is_bounded(self):
        self.make_admin()
        b = make_bot(peer_fp=OTHER_FP)
        for cid in range(bot.STATE_MAX_ENTRIES + 500):
            bot.on_new_message(b, 1, event("x", from_id=cid + 100, chat_id=cid + 100))
        for store in (bot._reply_times, bot._auth_cache, bot._chat_private):
            self.assertLessEqual(len(store), bot.STATE_MAX_ENTRIES)


class TestM4StorageBound(Base):
    def test_stranger_messages_are_deleted(self):
        self.make_admin()
        b = make_bot(peer_fp=OTHER_FP)
        for i in range(5):
            bot.on_new_message(b, 1, event("spam", msg_id=100 + i))
        deleted = [c[0][1][0] for c in b.rpc.delete_messages.call_args_list]
        self.assertEqual(deleted, [100, 101, 102, 103, 104])

    def test_group_messages_are_deleted(self):
        b = make_bot(private=False)
        bot.on_new_message(b, 1, event("spam", msg_id=9))
        b.rpc.delete_messages.assert_called_once_with(1, [9])

    def test_admin_messages_are_kept(self):
        self.make_admin()
        b = make_bot()
        bot.on_new_message(b, 1, event("Title\nbody", msg_id=9))
        b.rpc.delete_messages.assert_not_called()

    def test_on_init_sets_storage_limits(self):
        b = MagicMock()
        b.rpc.get_all_account_ids.return_value = [1]
        with patch.object(bot, "ensure_configured_account"):
            with patch.dict(os.environ, {}, clear=False):
                os.environ.pop("DELETE_DEVICE_AFTER", None)
                bot.on_init(b, SimpleNamespace())
        calls = {c[0][1]: c[0][2] for c in b.rpc.set_config.call_args_list}
        self.assertEqual(calls["delete_device_after"], "86400")
        self.assertEqual(int(calls["download_limit"]), 20 * 1024 * 1024 * 4 // 3 + 1024 * 1024)


class TestM5Yaml(unittest.TestCase):
    def front_matter(self, title, desc):
        files, _, md = post_builder.build_post_files_payload(title, "body", desc, post_date="2026-01-01")
        head = md.split("---\n")[1]
        return head

    def test_backslash_title_round_trips(self):
        try:
            import yaml
        except ImportError:
            yaml = None
        for title, desc in [("C:\\new\\", "ends with \\"), ('say "hi" \\(x\\)', "a\\[b\\]"), ("tab\there", "é ü 日本"),
                            ("line\u2028sep", "x\x85y"), ("del\x7f c1\x9f", "ok")]:
            head = self.front_matter(title, desc)
            lines = dict(l.split(": ", 1) for l in head.strip().splitlines())
            # a JSON string is what we wrote; it must decode to the exact input
            self.assertEqual(json.loads(lines["title"].replace("\\x85", "\\u0085")), title)
            self.assertEqual(json.loads(lines["description"].replace("\\x85", "\\u0085")), desc)
            if yaml:
                data = yaml.safe_load(head)
                self.assertEqual(data["title"], title)
                self.assertEqual(data["description"], desc)

    def test_title_cannot_add_front_matter_keys(self):
        head = self.front_matter('x"\ninjected: 1', "d")
        self.assertEqual(len(head.strip().splitlines()), 3)

    def test_slug_is_capped(self):
        slug = post_builder.slugify("word " * 200)
        self.assertLessEqual(len(slug), 80)
        self.assertFalse(slug.endswith("-"))


class TestL1AdminOnlyStatus(Base):
    def test_status_and_stats_need_admin(self):
        self.make_admin()
        b = make_bot(peer_fp=OTHER_FP)
        with patch.object(bot.forgejo_client, "check_connection_cached") as chk:
            bot.on_new_message(b, 1, event("/status"))
            bot.on_new_message(b, 1, event("/stats", from_id=11))
            chk.assert_not_called()
        for text in sent(b):
            self.assertIn("Access Denied", text)

    def test_admin_status_uses_cached_check(self):
        self.make_admin()
        b = make_bot()
        with patch.object(bot.forgejo_client, "check_connection_cached", return_value=True) as chk, \
                patch.object(bot.forgejo_client, "is_configured", return_value=True):
            bot.on_new_message(b, 1, event("/status"))
        chk.assert_called_once()
        self.assertIn("Connection Test: ✅", sent(b)[0])


class TestL2AttachmentLimit(Base):
    def test_large_attachment_refused_before_reading(self):
        self.make_admin()
        with tempfile.NamedTemporaryFile(delete=False) as f:
            f.write(b"x" * 2048)
        self.addCleanup(os.unlink, f.name)
        b = make_bot()
        with patch.dict(os.environ, {"MAX_ATTACHMENT_MB": "0.001"}):
            with patch("builtins.open", side_effect=AssertionError("file must not be read")):
                bot.on_new_message(b, 1, event("Title\nbody", file=f.name))
        self.assertIn("too large", sent(b)[0])
        self.commit_mock.assert_not_called()

    def test_attachment_within_limit_is_published(self):
        self.make_admin()
        jpeg = b"\xff\xd8\xff\xdb\x00\x04\x00\x00\xff\xda\x00\x02image\xff\xd9"
        with tempfile.NamedTemporaryFile(suffix=".jpg", delete=False) as f:
            f.write(jpeg)
        self.addCleanup(os.unlink, f.name)
        b = make_bot()
        bot.on_new_message(b, 1, event("Title\nbody", file=f.name))
        bot.on_new_message(b, 1, event("/publish"))
        files = self.commit_mock.call_args[0][0]
        self.assertEqual(len(files), 2)
        self.assertEqual(base64.b64decode(files[1]["content"]), jpeg)

    def test_publish_runs_off_the_event_thread(self):
        # without the inline patch the job goes to the pool
        self.run_inline.stop()
        try:
            self.make_admin()
            done = []
            with patch.object(bot._pool, "submit", side_effect=lambda fn: done.append(fn)):
                b = make_bot()
                bot.on_new_message(b, 1, event("Title\nbody"))
                bot.on_new_message(b, 1, event("/publish"))
                bot.on_new_message(b, 1, event("/status"))
            self.assertEqual(len(done), 2)
            self.commit_mock.assert_not_called()
        finally:
            self.run_inline.start()

    def test_forgejo_error_body_not_sent_to_chat(self):
        self.make_admin()
        self.commit_mock.side_effect = bot.ForgejoError("Forgejo API returned HTTP 500 (details in the server log)")
        b = make_bot()
        bot.on_new_message(b, 1, event("T\nb"))
        bot.on_new_message(b, 1, event("/publish"))
        self.assertIn("HTTP 500", sent(b)[-1])
        self.commit_mock.side_effect = KeyError("/srv/secret/path")
        bot.on_new_message(b, 1, event("T\nb"))
        bot.on_new_message(b, 1, event("/publish"))
        self.assertNotIn("secret", sent(b)[-1])


class TestLoadPerMessage(Base):
    """Bounds on the cost per incoming message (the load gate): fails if a per-message DB
    connection, config read, RPC or network call is added."""

    N = 1000

    def count_db_connections(self):
        opened = []
        real = database.get_connection
        database.get_connection = lambda: (opened.append(1), real())[1]
        self.addCleanup(setattr, database, "get_connection", real)
        return opened

    def test_stranger_flood(self):
        self.make_admin()
        b = make_bot(peer_fp=OTHER_FP)
        opened = self.count_db_connections()
        net = patch.object(bot.forgejo_client, "check_connection")
        chk = net.start()
        self.addCleanup(net.stop)
        for i in range(self.N):
            bot.on_new_message(b, 1, event("spam", msg_id=i + 1))
        # connections: the fingerprint read, once per cache lifetime
        self.assertLessEqual(len(opened), 2)
        self.assertLessEqual(b.rpc.get_contact_encryption_info.call_count, 1)
        self.assertLessEqual(b.rpc.get_chat_securejoin_qr_code.call_count, 1)
        self.assertLessEqual(b.rpc.get_basic_chat_info.call_count, 1)
        self.assertLessEqual(b.rpc.send_msg.call_count, 1)
        # per message: get_contact + delete_messages
        self.assertEqual(b.rpc.get_contact.call_count, self.N)
        self.assertEqual(b.rpc.delete_messages.call_count, self.N)
        total = sum(len(c) for c in [b.rpc.method_calls])
        self.assertLessEqual(total, 2 * self.N + 10)
        chk.assert_not_called()

    def test_admin_commands(self):
        self.make_admin()
        b = make_bot()
        b.rpc.get_connectivity.return_value = 4000
        opened = self.count_db_connections()
        for _ in range(self.N):
            bot.on_new_message(b, 1, event("/stats"))
        # per message: get_contact, get_connectivity, send_msg, plus one DB connection for the count
        self.assertLessEqual(b.rpc.get_contact_encryption_info.call_count, 1)
        self.assertLessEqual(b.rpc.get_basic_chat_info.call_count, 1)
        self.assertLessEqual(len(opened), self.N + 2)
        self.assertLessEqual(len(b.rpc.method_calls), 3 * self.N + 10)

    def test_public_commands_cost_no_key_lookup_or_db(self):
        self.make_admin()
        b = make_bot()
        opened = self.count_db_connections()
        for _ in range(self.N):
            bot.on_new_message(b, 1, event("/help"))
        self.assertEqual(len(opened), 0)
        b.rpc.get_contact_encryption_info.assert_not_called()
        b.rpc.get_chat_securejoin_qr_code.assert_not_called()


if __name__ == "__main__":
    unittest.main()
