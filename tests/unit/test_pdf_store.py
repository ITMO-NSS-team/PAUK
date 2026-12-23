import tempfile
import unittest
from hashlib import sha256
from pathlib import Path
from unittest.mock import patch

import mongomock

from pauk.storage import PdfStore
from pauk.storage.pdf import PdfCacheMismatch, pdf_inputs_key
from tests.symlinks import requires_symlinks


class PdfStoreTest(unittest.TestCase):
    def setUp(self):
        self.db = mongomock.MongoClient()["pauk_test"]
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.pdf_dir = Path(tmp.name) / "pdf"

    def test_exists_is_false_before_save(self):
        store = PdfStore(self.db, self.pdf_dir)
        self.assertFalse(store.exists("W1"))

    def test_save_then_read_round_trips_the_bytes(self):
        store = PdfStore(self.db, self.pdf_dir)
        store.save("W1", b"%PDF-1.4 fake bytes")
        self.assertTrue(store.exists("W1"))
        self.assertEqual(store.read("W1"), b"%PDF-1.4 fake bytes")

    def test_save_creates_pdf_dir_if_missing(self):
        # pdf_dir doesn't exist yet at all (not even its parent) - nothing
        # pre-creates it, save() must.
        self.assertFalse(self.pdf_dir.exists())
        PdfStore(self.db, self.pdf_dir).save("W1", b"data")
        self.assertTrue((self.pdf_dir / "W1.pdf").exists())

    def test_save_records_a_pointer_with_fetched_at(self):
        PdfStore(self.db, self.pdf_dir).save("W1", b"data")
        pointer = self.db.pdfs.find_one({"_id": "W1"})
        assert pointer is not None
        self.assertIn("fetched_at", pointer)

    def test_save_overwrites_the_file_on_a_later_call(self):
        store = PdfStore(self.db, self.pdf_dir)
        store.save("W1", b"old bytes")
        store.save("W1", b"new bytes")
        self.assertEqual(store.read("W1"), b"new bytes")

    def test_main_hashed_source_cache_is_reachable_by_legacy_work_id(self):
        self.pdf_dir.mkdir(parents=True)
        key = "openalex:W1"
        filename = f"{sha256(key.encode()).hexdigest()}.pdf"
        (self.pdf_dir / filename).write_bytes(b"main cache")
        self.db.pdfs.insert_one({"_id": key, "record_key": key, "filename": filename})
        store = PdfStore(self.db, self.pdf_dir)
        self.assertTrue(store.exists("W1"))
        self.assertEqual(store.read("W1"), b"main cache")
        self.assertTrue(store.exists(key))
        self.assertEqual(store.read(key), b"main cache")

    def test_main_hashed_filename_is_reachable_without_pointer(self):
        self.pdf_dir.mkdir(parents=True)
        key = "openalex:W1"
        filename = f"{sha256(key.encode()).hexdigest()}.pdf"
        (self.pdf_dir / filename).write_bytes(b"orphaned cache")
        store = PdfStore(self.db, self.pdf_dir)
        self.assertTrue(store.exists("W1"))
        self.assertEqual(store.read("W1"), b"orphaned cache")

    def test_source_keys_are_saved_safely_and_preserve_the_main_pointer_format(self):
        key = "custom:source/path"
        store = PdfStore(self.db, self.pdf_dir)
        store.save(key, b"source bytes")
        pointer = self.db.pdfs.find_one({"_id": key})
        filename = f"{sha256(key.encode()).hexdigest()}.pdf"
        self.assertEqual(pointer["record_key"], key)
        self.assertEqual(pointer["filename"], filename)
        self.assertEqual((self.pdf_dir / filename).read_bytes(), b"source bytes")
        self.assertEqual(store.read(key), b"source bytes")

    def test_pointer_filename_must_not_escape_the_pdf_directory(self):
        outside = self.pdf_dir.parent / "outside.pdf"
        outside.write_bytes(b"outside")
        self.db.pdfs.insert_one({"_id": "W1", "filename": "../outside.pdf"})
        self.assertFalse(PdfStore(self.db, self.pdf_dir).exists("W1"))

    @requires_symlinks
    def test_cache_symlink_must_not_escape_the_pdf_directory(self):
        self.pdf_dir.mkdir(parents=True)
        outside = self.pdf_dir.parent / "outside.pdf"
        outside.write_bytes(b"outside")
        (self.pdf_dir / "W1.pdf").symlink_to(outside)
        store = PdfStore(self.db, self.pdf_dir)
        self.assertFalse(store.exists("W1"))
        with self.assertRaises(ValueError):
            store.read("W1")

    def test_url_keyed_source_subdirectory_cache_remains_readable_without_migration(self):
        key = "https://arxiv.org/pdf/2401.12345"
        filename = f"{sha256(key.encode()).hexdigest()}.pdf"
        legacy = self.pdf_dir / "sources" / filename
        legacy.parent.mkdir(parents=True)
        legacy.write_bytes(b"legacy arxiv cache")
        store = PdfStore(self.db, self.pdf_dir)
        for pointer in (False, True):
            with self.subTest(pointer=pointer):
                if pointer:
                    self.db.pdfs.insert_one({"_id": key, "filename": f"sources/{filename}"})
                self.assertTrue(store.exists(key))
                self.assertEqual(store.read(key), b"legacy arxiv cache")
                self.assertEqual(store.cache_identity(key), str(legacy.resolve()))
        store.save(key, b"refreshed cache")
        self.assertEqual(store.read(key), b"refreshed cache")
        self.assertEqual(legacy.read_bytes(), b"legacy arxiv cache")

    @requires_symlinks
    def test_source_subdirectory_and_file_symlinks_cannot_escape_the_cache(self):
        key = "https://arxiv.org/pdf/2401.12345"
        filename = f"{sha256(key.encode()).hexdigest()}.pdf"
        outside = self.pdf_dir.parent / "outside"
        outside.mkdir()
        (outside / filename).write_bytes(b"outside")
        sources = self.pdf_dir / "sources"
        sources.mkdir(parents=True)
        (sources / filename).symlink_to(outside / filename)
        store = PdfStore(self.db, self.pdf_dir)
        self.assertFalse(store.exists(key))
        (sources / filename).unlink()
        sources.rmdir()
        sources.symlink_to(outside, target_is_directory=True)
        self.assertFalse(store.exists(key))
    def test_provenance_is_bound_to_the_bytes_and_cleared_by_an_unknown_source(self) -> None:
        store = PdfStore(self.db, self.pdf_dir)
        source = "https://arxiv.org/pdf/2201.06114v2"
        store.save("W1", b"v2", source_url=source)
        self.assertEqual(store.read_with_source("W1"), (b"v2", source))
        (self.pdf_dir / "W1.pdf").write_bytes(b"other bytes")
        self.assertEqual(store.read_with_source("W1"), (b"other bytes", None))
        store.save("W1", b"v2")
        self.assertEqual(store.read_with_source("W1"), (b"v2", None))

    def test_file_handle_is_released_after_read(self):
        # Guards against WinError 32 (a handle held open across a delete):
        # read() must open, read, and close in one step so the caller is free
        # to replace or remove the file immediately after.
        store = PdfStore(self.db, self.pdf_dir)
        store.save("W1", b"data")
        store.read("W1")
        path = self.pdf_dir / "W1.pdf"
        path.unlink()
        self.assertFalse(path.exists())

    def test_source_record_key_is_hashed_and_windows_safe(self):
        store = PdfStore(self.db, self.pdf_dir)
        record_key = "archive:folder/тест:42"
        store.save(record_key, b"data")
        pointer = self.db.pdfs.find_one({"_id": record_key})
        self.assertEqual(pointer["record_key"], record_key)
        self.assertNotIn(":", pointer["filename"])
        self.assertNotIn("/", pointer["filename"])
        self.assertEqual(store.read(record_key), b"data")

    def test_openalex_record_key_reads_legacy_file(self):
        self.pdf_dir.mkdir(parents=True)
        (self.pdf_dir / "W1.pdf").write_bytes(b"legacy")
        store = PdfStore(self.db, self.pdf_dir)
        self.assertTrue(store.exists("openalex:W1"))
        self.assertEqual(store.read("openalex:W1"), b"legacy")
        self.assertEqual(store.cache_identity("openalex:W1"), store.cache_identity("W1"))

    def test_openalex_record_key_verifies_legacy_and_explicit_provenance(self) -> None:
        store = PdfStore(self.db, self.pdf_dir)
        legacy_source = "https://arxiv.org/pdf/2201.06114v1"
        explicit_source = "https://arxiv.org/pdf/2201.06114v2"
        store.save("W1", b"legacy-v1", source_url=legacy_source)
        self.assertEqual(store.read_with_source("openalex:W1"), (b"legacy-v1", legacy_source))
        store.save("openalex:W1", b"explicit-v2", source_url=explicit_source)
        self.assertEqual(store.read_with_source("openalex:W1"), (b"explicit-v2", explicit_source))

    def test_legacy_alias_checks_the_sources_of_a_bound_file(self):
        store = PdfStore(self.db, self.pdf_dir)
        key = pdf_inputs_key(["https://example.org/a.pdf", "https://example.org/b.pdf"], "10.1/test")
        store.save("W1", b"pdf", inputs_key=key)
        same_sources = pdf_inputs_key(
            ["https://example.org/b.pdf", "https://example.org/a.pdf", "https://example.org/b.pdf"],
            "10.1/test",
        )
        for migrated in (False, True):
            with self.subTest(migrated=migrated):
                if migrated:
                    self.db.pdfs.insert_one({"_id": "openalex:W1", "filename": "W1.pdf"})
                self.assertEqual(store.read("openalex:W1", inputs_key=same_sources), b"pdf")
                with self.assertRaises(PdfCacheMismatch):
                    store.read("openalex:W1", inputs_key=pdf_inputs_key([], None))

    def test_legacy_alias_follows_the_latest_versioned_pointer(self):
        store = PdfStore(self.db, self.pdf_dir)
        old_key = pdf_inputs_key(["https://example.org/old.pdf"], None)
        new_key = pdf_inputs_key(["https://example.org/new.pdf"], None)
        store.save("W1", b"old bytes", inputs_key=old_key)
        self.db.pdfs.insert_one({"_id": "openalex:W1", "filename": Path(store.cache_identity("W1")).name})
        store.save("W1", b"new bytes", inputs_key=new_key)

        self.assertEqual(store.read("openalex:W1", inputs_key=new_key), b"new bytes")
        with self.assertRaises(PdfCacheMismatch):
            store.read("openalex:W1", inputs_key=old_key)

    def test_interrupted_cache_write_does_not_assign_old_bytes_to_new_inputs(self):
        store = PdfStore(self.db, self.pdf_dir)
        old_key = pdf_inputs_key(["https://example.org/old.pdf"], None)
        key = pdf_inputs_key(["https://example.org/new.pdf"], None)
        store.save("W1", b"old pdf", inputs_key=old_key)

        def fail_write(_path, _data):
            self.assertEqual(store.read("W1", inputs_key=old_key), b"old pdf")
            raise OSError("disk unavailable")

        with (patch("pauk.storage.pdf.atomic_write_bytes", side_effect=fail_write),
              self.assertRaisesRegex(OSError, "disk unavailable")):
            store.save("W1", b"new pdf", inputs_key=key)
        self.assertEqual(store.read("W1", inputs_key=old_key), b"old pdf")
        with self.assertRaisesRegex(PdfCacheMismatch, "source inputs changed"):
            store.read("W1", inputs_key=key)
        store.save("W1", b"new pdf", inputs_key=key)
        self.assertEqual(store.read("W1", inputs_key=key), b"new pdf")

    def test_pointer_filename_cannot_escape_pdf_directory(self):
        outside = self.pdf_dir.parent / "outside.pdf"
        outside.write_bytes(b"outside")
        self.db.pdfs.insert_one({
            "_id": "archive:key", "record_key": "archive:key", "filename": "../outside.pdf",
        })
        store = PdfStore(self.db, self.pdf_dir)
        self.assertFalse(store.exists("archive:key"))


if __name__ == "__main__":
    unittest.main()
