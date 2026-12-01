import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.error import URLError
import export


class UsedCatalogTest(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        overrides = {"OUT": Path(work.name), "CHECK": False, "build_new": lambda: None,
                     "build_repair": lambda: None, "build_tradein": lambda: None}
        self.enterContext(patch.multiple(export, **overrides))
        self.enterContext(contextlib.redirect_stdout(io.StringIO()))
        self.enterContext(contextlib.redirect_stderr(io.StringIO()))
        self.path = export.OUT / "used.json"
        self.data = {"source": "displex-crm", "updated": 1, "branches": [], "items": []}
        self.photo = "https://crm.apple-displex.ru/api/feeds/photo/example?size=site&s=test"
        self.item = dict.fromkeys(("memory","color","sim","battery","condition","condition_desc","note","warranty"), "")
        self.item.update(id="crm-u-31", cat="watch", model="Apple Watch", price=100, branch=0, ts=1, kit=[], photos=[self.photo], private="never publish")
        self.jpeg = b"\xff\xd8example\xff\xd9"

    def run_export(self, response):
        def fetch(url, timeout):
            if isinstance(response, Exception):
                raise response
            return io.BytesIO(self.jpeg if url == self.photo else json.dumps(response).encode())
        with patch.object(export.urllib.request, "urlopen", side_effect=fetch):
            export.main()

    def test_substitute_keep_then_remove(self):
        self.path.write_text('{"items":[{"id":"legacy"}]}')
        self.data["items"] = [self.item]
        self.run_export(self.data)
        good = self.path.read_bytes()
        self.assertNotIn(b"legacy", good)
        self.assertNotIn(b"private", good)
        product, = json.loads(good)["items"]
        photo = export.OUT / "thumbs" / Path(product["photos"][0]).name
        self.assertEqual(photo.read_bytes(), self.jpeg)
        for invalid in [URLError("offline"), {}, {**self.data, "items":[{}]}]:
            self.run_export(invalid)
            self.assertEqual(self.path.read_bytes(), good)
            self.assertEqual(photo.read_bytes(), self.jpeg)
        self.run_export({**self.data, "items":[]})
        self.assertEqual(json.loads(self.path.read_bytes())["items"], [])
        self.run_export(URLError("offline"))
        self.assertEqual(json.loads(self.path.read_bytes())["items"], [])

    def test_no_legacy_fallback(self):
        self.path.write_text('{"items":[{"id":"legacy"}]}')
        self.run_export(URLError("offline"))
        self.assertEqual(json.loads(self.path.read_bytes()), {**self.data, "updated":0})

    def test_dry_run_never_writes(self):
        self.path.write_text("before")
        with patch.object(export, "CHECK", True):
            self.run_export({**self.data, "items":[self.item]})
            self.run_export(URLError("offline"))
        self.assertEqual(self.path.read_text(), "before")
        self.assertEqual(list(export.OUT.iterdir()), [self.path])

if __name__ == "__main__":
    unittest.main()
