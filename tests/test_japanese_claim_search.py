from datetime import datetime
import unittest
from ravora.japanese_claim_search import (
    at_cutoff,
    guarded_verdicts,
    matched_sources,
    material,
    search_candidates,
)


class ClaimChecks(unittest.TestCase):
    def test_page_and_quote_required(self):
        claim = [dict(id="1", scope="primary")]
        d = dict(id="a", role="primary", text="企画は全24問である。")
        row = dict(id="1", label="OK", source="a", quote="全24問")

        def result(doc, r):
            return guarded_verdicts(claim, [doc], {"verdicts": [r]})[0]["label"]

        self.assertEqual(result(d, row), "OK")
        self.assertEqual(result(dict(d, role="background"), row), "保留")
        self.assertEqual(result(d, dict(row, quote="全42問")), "保留")
        with self.assertRaises(ValueError):
            guarded_verdicts(claim, [d], {"verdicts": [row, row]})

    def test_unknown_scope_and_duplicate_input_are_rejected(self):
        with self.assertRaisesRegex(ValueError, "scope"):
            guarded_verdicts([dict(id="i", scope="news")], [], {})
        claim = dict(id="i", scope="primary")
        with self.assertRaisesRegex(ValueError, "unique"):
            guarded_verdicts([claim, claim], [], {})

    def test_joint_search_keeps_literal_only_page_and_deduplicates_shared_body(self):
        shared = dict(id="shared", url="https://one.example/item", sha256="a", text="expanded")
        original = dict(shared, text="literal")
        extra = dict(id="extra", url="https://two.example/item", sha256="b", text="result")
        snapshots = {"gemini": {"documents": [shared]}, "literal": {"documents": [original, extra]}}
        pages, origins = search_candidates(snapshots)
        self.assertEqual(pages, [original, extra])
        self.assertEqual(origins, {"shared": ["gemini", "literal"], "extra": ["literal"]})
        snapshots["literal"]["documents"] = [dict(original, sha256="changed")]
        with self.assertRaisesRegex(ValueError, "identity"):
            search_candidates(snapshots)

    def test_future_page_cannot_be_primary(self):
        cutoff = datetime.fromisoformat("2026-12-07T18:00:00+09:00")
        d = dict(id="a", updated="2026-12-08", text="企画の開始日")
        self.assertFalse(at_cutoff(d, cutoff))
        r = dict(
            id="a", role="primary", matched=True, issuer="主催者", date="2026-12-07", quote="企画の開始日"
        )
        self.assertFalse(matched_sources({"observed": cutoff.isoformat()}, [d], {"sources": [r]}))

    def test_canonical_domain_and_search_snippet_are_not_page_text(self):
        data = '<html><title>見本</title><meta property="og:url" content="https://other.jp/x"><main>資料</main></html>'.encode()
        self.assertIsNone(material("https://example.jp/x", data, {"term": "資料"}, "資料"))
