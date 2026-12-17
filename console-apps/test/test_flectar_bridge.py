"""The Flectar bridge's view of the mail accounts, and calendar requests sent as POST."""
import sys
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

import support  # noqa: F401  (puts the component and the stand-in host on sys.path)
import flectar_caldav
import flectar_jmap
from test_flectar import FlectarCase, OWNER, ORIGIN

OWN = "imap://owner%40example.org@mail.example/"
SHARED = "imap://team%40example.org@mail.example/"


def folder(path, kind, account, total=0, unread=0, depth=0, name=None):
    return {"name": name or path.rsplit("/", 1)[-1], "path": path, "type": kind, "accountId": account,
            "total": total, "unread": unread, "depth": depth}


DATA = {
    "folders": [
        folder(OWN + "INBOX", "inbox", "account1", 10, 2),
        folder(OWN + "Drafts", "drafts", "account1"),
        folder(OWN + "Calendar", "folder", "account1"),
        folder("mailbox://nobody@Local%20Folders/Trash", "trash", "account2"),
        folder(SHARED + "INBOX", "inbox", "account3", 7, 3),
        folder(SHARED + "INBOX/Cases", "folder", "account3", 4, 1, depth=1),
        folder(SHARED + "Sent Items", "sent", "account3", 5, 0),
    ],
    "accounts": [
        {"id": "account1", "name": "owner@example.org", "type": "imap"},
        {"id": "account2", "name": "Local Folders", "type": "none"},
        {"id": "account3", "name": "team@example.org (Shared)", "type": "imap"},
    ],
    "identities": [
        {"id": "id1", "email": "owner@example.org", "accountId": "account1"},
        {"id": "id3", "email": "team@example.org", "accountId": "account3"},
    ],
}


class SharedMailboxTests(unittest.TestCase):
    def setUp(self):
        patcher = patch.object(flectar_jmap, "folders", MagicMock(return_value=DATA))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.boxes = {box["name"]: box for box in flectar_jmap.mailbox_objects() if box["parentId"] is None}
        self.all = flectar_jmap.mailbox_objects()

    def test_shared_account_is_one_top_level_mailbox_with_its_folders_and_no_roles(self):
        top = self.boxes["team@example.org (Shared)"]
        self.assertIsNone(top["role"])
        self.assertEqual((top["totalEmails"], top["unreadEmails"]), (16, 4))
        self.assertEqual({key for key, allowed in top["myRights"].items() if allowed}, {"mayReadItems"})
        children = [box for box in self.all if box["parentId"] == top["id"]]
        self.assertEqual(sorted(box["name"] for box in children), ["Inbox", "Sent Items"])
        inbox = next(box for box in children if box["name"] == "Inbox")
        self.assertEqual([box["name"] for box in self.all if box["parentId"] == inbox["id"]], ["Cases"])
        shared = [box for box in self.all if flectar_jmap.mailbox_path(box["id"]).startswith(SHARED)]
        self.assertEqual({box["role"] for box in shared}, {None})

    def test_owner_folders_keep_their_ids_and_roles_and_other_accounts_are_left_out(self):
        own = {box["id"]: box for box in self.all if flectar_jmap.mailbox_path(box["id"]).startswith(OWN)}
        self.assertEqual(own[flectar_jmap.mailbox_id(OWN + "INBOX")]["role"], "inbox")
        self.assertEqual(own[flectar_jmap.mailbox_id(OWN + "Drafts")]["role"], "drafts")
        self.assertNotIn(flectar_jmap.mailbox_id(OWN + "Calendar"), own)
        self.assertFalse([box for box in self.all if "Local" in flectar_jmap.mailbox_path(box["id"])])

    def test_the_account_mailbox_lists_nothing_and_asks_the_console_nothing(self):
        top = self.boxes["team@example.org (Shared)"]
        with patch.object(flectar_jmap, "jget", side_effect=AssertionError("no backend call")):
            result = flectar_jmap.m_email_query({"filter": {"inMailbox": top["id"]}, "calculateTotal": True})
        self.assertEqual((result["ids"], result["total"]), ([], 0))

    def test_a_null_id_list_goes_through_handle(self):
        out = flectar_jmap.handle({"methodCalls": [["Mailbox/get", {"accountId": flectar_jmap.ACCOUNT, "ids": None}, "0"]]})
        name, body, _ = out["methodResponses"][0]
        self.assertEqual(name, "Mailbox/get")
        self.assertEqual(len(body["list"]), len(self.all))

    def test_mail_from_the_shared_address_names_its_identity(self):
        self.assertEqual(flectar_jmap.sender_identity({"From": "Team <TEAM@example.org>"}), "id3")
        self.assertIsNone(flectar_jmap.sender_identity({"From": "owner@example.org"}))
        self.assertIsNone(flectar_jmap.sender_identity({"From": ""}))


class CalendarAsPostTests(FlectarCase):
    async def test_a_post_that_names_a_calendar_method_reaches_the_bridge_as_that_method(self):
        stub = MagicMock(return_value=(207, b"<x/>", "application/xml; charset=utf-8", {}))
        with patch.object(flectar_caldav, "handle", stub):
            response = await self.client.post("/jmap/caldav/home/a/", data=b"<q/>",
                                              headers={**OWNER, "X-Flectar-Method": "report", "Depth": "1", "Origin": ORIGIN})
        self.assertEqual(response.status, 207)
        self.assertEqual(stub.call_args.args[:2], ("REPORT", "/jmap/caldav/home/a/"))

    async def test_such_a_post_from_another_origin_is_refused(self):
        stub = MagicMock()
        with patch.object(flectar_caldav, "handle", stub):
            response = await self.client.post("/jmap/caldav/home/a/", data=b"<q/>",
                                              headers={**OWNER, "X-Flectar-Method": "PROPFIND", "Origin": "https://evil.example"})
        self.assertEqual(response.status, 403)
        stub.assert_not_called()

    async def test_a_plain_post_to_the_calendar_is_not_a_calendar_request(self):
        stub = MagicMock()
        with patch.object(flectar_caldav, "handle", stub):
            response = await self.client.post("/jmap/caldav/home/a/", data=b"<q/>", headers={**OWNER, "Origin": ORIGIN})
        self.assertEqual(response.status, 404)
        stub.assert_not_called()


del FlectarCase

if __name__ == "__main__":
    unittest.main()
