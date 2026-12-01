"""
Tests for transport and admin commands in deltachat_publish.
Verifies private chat enforcement on /addtransport and /initadmin,
deprecated relay commands, and error sanitization.
"""
import os
import sys
import unittest
from unittest.mock import MagicMock, patch

# Ensure root is importable
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# Mock dependencies if missing
try:
    import deltachat2
except ImportError:
    mock_deltachat2 = MagicMock()
    class MsgData:
        def __init__(self, text="", file="", override_sender_name=None):
            self.text = text
            self.file = file
            self.override_sender_name = override_sender_name
    mock_deltachat2.MsgData = MsgData
    sys.modules['deltachat2'] = mock_deltachat2

try:
    import deltabot_cli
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
    mock_deltabot_cli = MagicMock()
    mock_deltabot_cli.BotCli = MockBotCli
    sys.modules['deltabot_cli'] = mock_deltabot_cli

import database
import bot

TEST_DB_PATH = "test_publish_cmds.db"
# The bot's own invite link: dc_fingerprint recognises our key block by its fingerprint
BOT_INVITE = "https://i.delta.chat/#1111222233334444555566667777888899990000&v=3&i=a&s=b"


class TestTransportCommands(unittest.TestCase):
    def setUp(self):
        self.orig_db_path = database.DB_PATH
        database.DB_PATH = TEST_DB_PATH
        with database._transport_stats_lock:
            database._transport_stats_buffer.clear()
        database.init_db()
        bot._reset_state()
        os.environ.pop("ADMIN_CLAIM_CODE", None)
        os.environ.pop("ADMIN_DC_FINGERPRINT", None)

        self.mock_bot = MagicMock()
        self.mock_bot.rpc.get_basic_chat_info.return_value = {"chatType": "Single"}
        self.mock_event = MagicMock()
        self.mock_msg = MagicMock()
        self.mock_msg.from_id = 100
        self.mock_msg.chat_id = 10
        self.mock_msg.file = None
        self.mock_event.msg = self.mock_msg
        self.accid = 1

        # Contact mock. The JSON-RPC Contact has no fingerprint; the bot reads it from
        # get_contact_encryption_info(), mocked here in the core's text format.
        self.mock_contact = {
            "address": "admin@gluek.info",
            "is_self": False,
        }
        self.mock_bot.rpc.get_contact.return_value = self.mock_contact
        self.mock_bot.rpc.get_config.return_value = "bot@chatmail.example"
        self.mock_bot.rpc.get_chat_securejoin_qr_code.return_value = BOT_INVITE
        self.mock_bot.rpc.get_contact_encryption_info.return_value = (
            "Messages are end-to-end encrypted.\nFingerprints:\n\n"
            "Me (bot@chatmail.example):\n1111 2222 3333 4444 5555\n6666 7777 8888 9999 0000\n\n"
            "Admin (admin@gluek.info):\nAABB CCDD AABB CCDD AABB\nCCDD AABB CCDD AABB CCDD"
        )

    def tearDown(self):
        database.DB_PATH = self.orig_db_path
        for f in (TEST_DB_PATH, f"{TEST_DB_PATH}-wal", f"{TEST_DB_PATH}-shm"):
            if os.path.exists(f):
                try:
                    os.remove(f)
                except OSError:
                    pass

    # ── /initadmin tests ───────────────────────────────────────────────────

    ADMIN_FP = "AABBCCDDAABBCCDDAABBCCDDAABBCCDDAABBCCDD"

    @patch("bot._is_private_chat")
    def test_initadmin_in_group_chat_is_ignored(self, mock_is_private):
        mock_is_private.return_value = False
        os.environ["ADMIN_CLAIM_CODE"] = "s3cret-code"
        self.mock_msg.text = "/initadmin s3cret-code"

        bot.on_new_message(self.mock_bot, self.accid, self.mock_event)

        self.mock_bot.rpc.send_msg.assert_not_called()
        self.assertIsNone(database.get_admin_fingerprint())

    def test_initadmin_without_claim_code_is_denied(self):
        for text in ("/initadmin", "/initadmin whatever"):
            self.mock_msg.text = text
            bot._reset_state()
            self.mock_bot.rpc.send_msg.reset_mock()
            bot.on_new_message(self.mock_bot, self.accid, self.mock_event)
            msg_text = self.mock_bot.rpc.send_msg.call_args[0][2].text
            self.assertIn("Access Denied", msg_text)
            self.assertNotIn("/initadmin", msg_text)
            self.assertIsNone(database.get_admin_fingerprint())

    def test_initadmin_with_wrong_code_is_denied(self):
        os.environ["ADMIN_CLAIM_CODE"] = "s3cret-code"
        self.mock_msg.text = "/initadmin wrong"
        bot.on_new_message(self.mock_bot, self.accid, self.mock_event)
        self.assertIn("Access Denied", self.mock_bot.rpc.send_msg.call_args[0][2].text)
        self.assertIsNone(database.get_admin_fingerprint())

    def test_initadmin_success_with_claim_code(self):
        os.environ["ADMIN_CLAIM_CODE"] = "s3cret-code"
        self.mock_msg.text = "/initadmin s3cret-code"
        self.mock_msg.id = 77

        bot.on_new_message(self.mock_bot, self.accid, self.mock_event)

        self.assertEqual(database.get_admin_email(), "admin@gluek.info")
        self.assertEqual(database.get_admin_fingerprint(), self.ADMIN_FP)
        self.assertIn("Ownership claimed", self.mock_bot.rpc.send_msg.call_args[0][2].text)
        # the message with the code is removed
        self.mock_bot.rpc.delete_messages.assert_called_once_with(self.accid, [77])

    def test_initadmin_refuses_without_key(self):
        os.environ["ADMIN_CLAIM_CODE"] = "s3cret-code"
        self.mock_bot.rpc.get_contact_encryption_info.return_value = "No encryption."
        self.mock_msg.text = "/initadmin s3cret-code"
        bot.on_new_message(self.mock_bot, self.accid, self.mock_event)
        self.assertIn("no encryption key", self.mock_bot.rpc.send_msg.call_args[0][2].text)
        self.assertIsNone(database.get_admin_fingerprint())
        self.assertIsNone(database.get_config("admin_dc_email"))

    def test_initadmin_rejected_if_already_claimed(self):
        os.environ["ADMIN_CLAIM_CODE"] = "s3cret-code"
        database.set_admin_fingerprint("1234567812345678123456781234567812345678")
        self.mock_msg.text = "/initadmin s3cret-code"

        bot.on_new_message(self.mock_bot, self.accid, self.mock_event)

        # a stranger gets the plain denial, nothing is changed
        self.assertIn("Access Denied", self.mock_bot.rpc.send_msg.call_args[0][2].text)
        self.assertEqual(database.get_admin_fingerprint(), "1234567812345678123456781234567812345678")

    def test_initadmin_by_admin_says_already_set(self):
        database.set_admin_fingerprint(self.ADMIN_FP)
        self.mock_msg.text = "/initadmin"
        bot.on_new_message(self.mock_bot, self.accid, self.mock_event)
        self.assertIn("Admin is already set", self.mock_bot.rpc.send_msg.call_args[0][2].text)

    # ── /addtransport tests ────────────────────────────────────────────────

    @patch("bot._is_private_chat")
    def test_addtransport_requires_admin(self, mock_is_private):
        mock_is_private.return_value = True
        # Admin is someone else
        database.set_admin_fingerprint("1234567812345678123456781234567812345678")
        self.mock_msg.text = "/addtransport user@example.com pass123"

        bot.on_new_message(self.mock_bot, self.accid, self.mock_event)

        self.mock_bot.rpc.send_msg.assert_called_once()
        msg_text = self.mock_bot.rpc.send_msg.call_args[0][2].text
        self.assertIn("Access Denied", msg_text)
        self.mock_bot.rpc.add_or_update_transport.assert_not_called()

    @patch("bot._is_private_chat")
    def test_addtransport_rejected_in_group_chat(self, mock_is_private):
        mock_is_private.return_value = False
        database.set_config("admin_dc_email", "admin@gluek.info")
        database.set_admin_fingerprint("AABBCCDDAABBCCDDAABBCCDDAABBCCDDAABBCCDD")
        self.mock_msg.text = "/addtransport user@example.com pass123"

        bot.on_new_message(self.mock_bot, self.accid, self.mock_event)

        self.mock_bot.rpc.send_msg.assert_not_called()
        self.mock_bot.rpc.add_or_update_transport.assert_not_called()

    @patch("bot._is_private_chat")
    def test_addtransport_success_in_private_chat(self, mock_is_private):
        mock_is_private.return_value = True
        database.set_config("admin_dc_email", "admin@gluek.info")
        database.set_admin_fingerprint("AABBCCDDAABBCCDDAABBCCDDAABBCCDDAABBCCDD")
        self.mock_msg.text = "/addtransport backup@example.com pass123"
        self.mock_msg.id = 55

        bot.on_new_message(self.mock_bot, self.accid, self.mock_event)

        self.mock_bot.rpc.add_or_update_transport.assert_called_once_with(
            self.accid, {"addr": "backup@example.com", "password": "pass123"}
        )
        self.mock_bot.rpc.send_msg.assert_called_once()
        msg_text = self.mock_bot.rpc.send_msg.call_args[0][2].text
        self.assertIn("Backup transport `backup@example.com` added", msg_text)
        # L8: the message with the password is deleted
        self.mock_bot.rpc.delete_messages.assert_called_once_with(self.accid, [55])

    @patch("bot._is_private_chat")
    def test_addtransport_error_sanitized(self, mock_is_private):
        mock_is_private.return_value = True
        database.set_config("admin_dc_email", "admin@gluek.info")
        database.set_admin_fingerprint("AABBCCDDAABBCCDDAABBCCDDAABBCCDDAABBCCDD")
        self.mock_msg.text = "/addtransport backup@example.com pass123"
        self.mock_bot.rpc.add_or_update_transport.side_effect = RuntimeError("secret server database crashed")

        bot.on_new_message(self.mock_bot, self.accid, self.mock_event)

        self.mock_bot.rpc.send_msg.assert_called_once()
        msg_text = self.mock_bot.rpc.send_msg.call_args[0][2].text
        self.assertIn("Failed to add transport. Check server logs", msg_text)
        self.assertNotIn("secret server database", msg_text)

    # ── deprecated /resilient and /setprimary ───────────────────────────────

    def test_deprecated_relay_commands(self):
        database.set_config("admin_dc_email", "admin@gluek.info")
        database.set_admin_fingerprint("AABBCCDDAABBCCDDAABBCCDDAABBCCDDAABBCCDD")

        for cmd in ("/resilient on", "/setprimary relay@example.org"):
            self.mock_bot.rpc.send_msg.reset_mock()
            self.mock_msg.text = cmd
            bot.on_new_message(self.mock_bot, self.accid, self.mock_event)
            msg_text = self.mock_bot.rpc.send_msg.call_args[0][2].text
            self.assertIn(f"{cmd.split()[0]} is deprecated and disabled", msg_text)
            self.assertIn("/rmtransport", msg_text)
        self.assertIsNone(database.get_config("resilient"))
        self.mock_bot.rpc.set_config.assert_not_called()

# Text in the format of core's Contact::get_encrinfo(): ours and the contact's key blocks.
ENCRYPTION_INFO = (
    "Messages are end-to-end encrypted.\n"
    "Fingerprints:\n\n"
    "Me (bot@chatmail.example):\n"
    "1111 2222 3333 4444 5555\n6666 7777 8888 9999 0000\n\n"
    "Admin (admin@relay-b.example):\n"
    "DFF2 CAB1 FEB7 182F 997C\n0A01 466A A64D E33D 8A39\n\n"
    "Relays:\nadmin@relay-a.example\nadmin@relay-b.example"
)
ADMIN_FP = "DFF2CAB1FEB7182F997C0A01466AA64DE33D8A39"
# Core 2.66+: no addresses in the headers, blocks sorted by fingerprint
ENCRYPTION_INFO_266 = (
    "Messages are end-to-end encrypted.\n"
    "Fingerprints:\n\n"
    "Me:\n"
    "1111 2222 3333 4444 5555\n6666 7777 8888 9999 0000\n\n"
    "Admin:\n"
    "DFF2 CAB1 FEB7 182F 997C\n0A01 466A A64D E33D 8A39\n\n"
    "Relays:\nadmin@relay-a.example\nadmin@relay-b.example"
)


class TestContactFingerprint(unittest.TestCase):
    def _bot(self, info):
        mock_bot = MagicMock()
        mock_bot.rpc.get_contact_encryption_info.return_value = info
        mock_bot.rpc.get_chat_securejoin_qr_code.return_value = BOT_INVITE
        return mock_bot

    def test_block_that_is_not_ours(self):
        # The contact's address does not matter: its block is the one without our key
        for addr in ("Admin@Relay-B.example", "unknown@relay-c.example", ""):
            fp = bot._get_contact_fingerprint(self._bot(ENCRYPTION_INFO), 1, 10, addr)
            self.assertEqual(fp, ADMIN_FP)

    def test_core_266_format(self):
        fp = bot._get_contact_fingerprint(self._bot(ENCRYPTION_INFO_266), 1, 10, "admin@relay-b.example")
        self.assertEqual(fp, ADMIN_FP)

    def test_contact_without_key(self):
        self.assertIsNone(bot._get_contact_fingerprint(self._bot("No encryption."), 1, 10, "a@b.example"))

    def test_rpc_error(self):
        mock_bot = MagicMock()
        mock_bot.rpc.get_contact_encryption_info.side_effect = Exception("boom")
        self.assertIsNone(bot._get_contact_fingerprint(mock_bot, 1, 10, "a@b.example"))


if __name__ == "__main__":
    unittest.main()
