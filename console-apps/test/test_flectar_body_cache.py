"""The memory cache of message bodies (flectar_jmap.DETAILS) is bounded."""
import os
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, os.environ.get("MALRUNAR_CONSOLE_APPS_CODE", str(Path(__file__).resolve().parents[1])))
import flectar_jmap as jmap


def body(n=1000):
    return {"text": "x" * n, "attachments": [{"name": "a", "part": 1}]}


ONE = jmap.approx_bytes("a") + jmap.approx_bytes(body())     # what one entry of these tests costs


class SizedLRUTests(unittest.TestCase):
    def test_the_least_recently_used_entry_goes_first(self):
        cache = jmap.SizedLRU(3 * ONE)
        for key in "abc":
            cache[key] = body()
        cache.get("a")
        cache["d"] = body()
        self.assertEqual(list(cache), ["c", "a", "d"])
        self.assertEqual(cache.size, 3 * ONE)

    def test_nested_and_wide_text_counts(self):
        self.assertGreater(jmap.approx_bytes(body()), 1000)
        self.assertGreater(jmap.approx_bytes({"a": ["\U0001F600" * 1000]}), 4000)

    def test_an_oversized_value_is_not_kept_and_evicts_nothing(self):
        cache = jmap.SizedLRU(2 * ONE)
        cache["a"] = body()
        cache["b"] = body(5 * ONE)
        self.assertEqual(list(cache), ["a"])
        cache["a"] = body(5 * ONE)      # nor is the value it was to replace
        self.assertEqual((list(cache), cache.size), ([], 0))

    def test_replacement_and_deletion_keep_the_count(self):
        cache = jmap.SizedLRU(3 * ONE)
        cache["a"] = body()
        cache["a"] = body()
        cache["b"] = body()
        self.assertEqual(cache.size, 2 * ONE)
        cache.pop("a")
        cache.pop("missing", None)
        self.assertEqual(cache.size, ONE)
        cache.clear()
        self.assertEqual(cache.size, 0)

    def test_a_copy_can_be_taken_and_put_back(self):
        cache = jmap.SizedLRU(3 * ONE)
        cache.update(a=body(), b=body())
        self.assertEqual(dict(cache), {"a": body(), "b": body()})


class DetailTests(unittest.TestCase):
    def test_a_body_too_large_to_keep_is_read_once_per_request(self):
        eid = jmap.email_id("zz-folder", "zz@example.org")
        with patch.object(jmap, "DETAILS", jmap.SizedLRU(1)), patch.object(jmap, "MIRROR", None), \
                patch.object(jmap, "prime_folder"), patch.object(jmap, "fetch_detail", return_value=body()) as fetch:
            obj = jmap.full_object(eid, ["textBody"], {"fetchTextBodyValues": True})
            self.assertEqual(obj["bodyValues"]["t"]["value"], body()["text"])
            self.assertEqual(fetch.call_count, 1)


if __name__ == "__main__":
    unittest.main()
