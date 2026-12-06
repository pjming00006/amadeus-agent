"""Reply mappings for mail correspondents (host/rootlib/ra_common/delegations.py): what ra-email records after
an approved send to a peer, ra-mail's read-back of the Message-ID Gmail kept, and the match of a verified peer
reply by its In-Reply-To only. A temp dir stands in for root's secrets dir.
"""

import json
import os
import pathlib
import tempfile
import unittest

import support  # noqa: F401  (ra_common from host/rootlib)
from ra_common import delegations as dl

NOW = 1795000000
SET_ID = "<175.1.abc@ra-email.local>"
KEPT_ID = "<CAF+kept123@mail.gmail.com>"
ORIGIN = {"chat": "42", "conv": "0a1b2c3d", "account": "main", "agent": "claude"}


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = tmp.name

    def record(self, draft="a" * 12, peer="muse", address="desk@muse.example", origin=ORIGIN, now=NOW,
               confirm=KEPT_ID):
        rec = dl.record(self.dir, draft=draft, peer=peer, address=address, gmail_id="18c0sent", gmail_thread="18c0t",
                        set_id=SET_ID, origin=origin, thread="RA-123", now=now)
        if rec and confirm is not None:
            dl.confirm(self.dir, draft, confirm, now + 60)
        return rec

    def match(self, irt, peer="muse", address="desk@muse.example", now=NOW + 120):
        return dl.match(dl.load(self.dir, now), peer, address, irt, now)


class MatchTest(Base):
    def test_exact_in_reply_to_of_the_same_peer_matches(self):
        self.record()
        rec, why = self.match(KEPT_ID)
        self.assertEqual((rec["id"], why), ("a" * 12, "matched"))
        self.assertEqual(rec["origin"], ORIGIN)
        self.assertEqual(rec["gmail_thread"], "18c0t")
        stored = json.loads(pathlib.Path(self.dir, dl.DELEGATIONS_FILE).read_text())
        self.assertEqual(oct(os.stat(os.path.join(self.dir, dl.DELEGATIONS_FILE)).st_mode & 0o777), "0o600")
        self.assertNotIn("subject", json.dumps(stored))

    def test_another_peer_or_address_never_matches(self):
        self.record()
        self.assertEqual(self.match(KEPT_ID, peer="other"), (None, "no_match"))
        self.assertEqual(self.match(KEPT_ID, address="someone@muse.example"), (None, "no_match"))

    def test_references_subject_or_body_ids_alone_never_match(self):
        """ra-mail passes only the In-Reply-To header's one msg-id: a reply that carries the id only in
        References, the subject or the body comes in with no In-Reply-To."""
        self.record()
        self.assertEqual(self.match(None), (None, "no_in_reply_to"))
        self.assertEqual(self.match(""), (None, "no_in_reply_to"))
        self.assertEqual(self.match("<other@mail.gmail.com>"), (None, "no_match"))

    def test_the_id_ra_email_set_matches_only_when_gmail_kept_it(self):
        self.record()  # Gmail rewrote it: KEPT_ID is what the recipient sees
        self.assertEqual(self.match(SET_ID), (None, "no_match"))
        self.record(draft="b" * 12, confirm=None)  # not read back yet: nothing to match
        dl.confirm(self.dir, "b" * 12, None, NOW + 60)  # the read-back found no Message-ID
        rec = dl.get(self.dir, "b" * 12, NOW + 120)
        self.assertIsNone(rec["rfc_id"])
        self.assertEqual(rec["checks"], 1)
        self.assertEqual(self.match(SET_ID), (None, "no_match"))

    def test_expired_closed_and_ambiguous(self):
        self.record()
        self.assertEqual(self.match(KEPT_ID, now=NOW + dl.TTL + 1), (None, "expired"))
        self.record(draft="b" * 12)  # Gmail can't keep one id twice, but if it did: no destination
        self.assertEqual(self.match(KEPT_ID), (None, "ambiguous"))
        dl.close(self.dir, "b" * 12, "agent", NOW + 100)
        self.assertEqual(self.match(KEPT_ID), (None, "ambiguous"), "closed or not, two records share the id")
        self.setUp()
        self.record()
        rec = dl.close(self.dir, "a" * 12, "bogus", NOW + 100)
        self.assertEqual(rec["close_reason"], "owner")
        self.assertEqual(self.match(KEPT_ID), (None, "closed"))
        self.assertEqual(dl.usable(dl.get(self.dir, "a" * 12, NOW + 200), NOW + 200), "closed")
        self.assertIsNone(dl.close(self.dir, "c" * 12, "owner", NOW + 100))

    def test_expired_records_are_dropped_after_keep(self):
        self.record()
        self.assertIsNotNone(dl.get(self.dir, "a" * 12, NOW + dl.TTL + 10))
        self.assertIsNone(dl.get(self.dir, "a" * 12, NOW + dl.TTL + dl.KEEP + 10))
        self.assertEqual(dl.usable(None), "gone")

    def test_no_conversation_no_record(self):
        self.assertIsNone(self.record(origin=None))
        self.assertIsNone(self.record(origin={"chat": "42", "conv": "not-hex!", "account": "main"}))
        self.assertIsNone(self.record(draft="../evil"))
        self.assertFalse(os.path.exists(os.path.join(self.dir, dl.DELEGATIONS_FILE)))
        self.assertEqual(dl.clean_origin({"chat": "-100123", "conv": "0a1b2c3d", "account": "alt", "agent": "$x"}),
                         {"chat": "-100123", "conv": "0a1b2c3d", "account": "alt"})

    def test_unconfirmed_stops_after_max_checks(self):
        self.record(confirm=None)
        for i in range(dl.MAX_CHECKS):
            self.assertEqual(len(dl.unconfirmed(dl.load(self.dir, NOW), NOW)), 1, i)
            dl.confirm(self.dir, "a" * 12, None, NOW + i)
        self.assertEqual(dl.unconfirmed(dl.load(self.dir, NOW), NOW), [])


class InboundTest(Base):
    def test_a_second_email_with_the_same_message_id_is_a_duplicate(self):
        self.record()
        self.assertTrue(dl.claim_inbound(self.dir, ["gm1", "<reply1@muse.example>"], "a" * 12, NOW))
        self.assertTrue(dl.claim_inbound(self.dir, ["gm1", "<reply1@muse.example>"], "a" * 12, NOW),
                        "the same email again (a retried card) keeps its match")
        self.assertFalse(dl.claim_inbound(self.dir, ["gm2", "<reply1@muse.example>"], "a" * 12, NOW))
        self.assertFalse(dl.claim_inbound(self.dir, ["gm1", None], "b" * 12, NOW))
        self.assertTrue(dl.claim_inbound(self.dir, ["gm3", None], "a" * 12, NOW))
        stored = pathlib.Path(self.dir, dl.DELEGATIONS_FILE).read_text()
        self.assertNotIn("reply1", stored, "inbound ids are kept hashed")


class HeaderTest(unittest.TestCase):
    def test_one_msg_id(self):
        self.assertEqual(dl.one_msg_id([KEPT_ID]), KEPT_ID)
        self.assertEqual(dl.one_msg_id([f"  {KEPT_ID}\r\n "]), KEPT_ID)
        for bad in ([], [KEPT_ID, KEPT_ID], [f"{KEPT_ID} {SET_ID}"], ["no-brackets@x"], [f"{KEPT_ID} junk"],
                    ["<a b@x>"], ["<" + "a" * 300 + "@x>"]):
            self.assertIsNone(dl.one_msg_id(bad), bad)


if __name__ == "__main__":
    unittest.main()
