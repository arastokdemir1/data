from __future__ import annotations

import json
import hashlib
import base64
import os
import sys
import tempfile
import unittest
from unittest.mock import patch
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import update_fuel_prices_opet as fuel
import update_toll_prices as toll
import report_health as health
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from validate_pricing_data import _canonical_manifest_payload, validate_manifest, validate_toll_file


FIXTURES = ROOT / "tests" / "fixtures"


def districts(count: int = 70, price: float = 80.0) -> list[dict]:
    return [
        {
            "provinceCode": index, "provinceName": f"Province {index}",
            "districtName": f"District {index}", "gasoline": price, "diesel": price + 10,
        }
        for index in range(count)
    ]


class FakeResponse:
    status = 200

    def __init__(self, payload: bytes):
        self.payload = payload
        self.offset = 0

    def read(self, size: int = -1) -> bytes:
        if self.offset >= len(self.payload):
            return b""
        end = len(self.payload) if size < 0 else self.offset + size
        value = self.payload[self.offset:end]
        self.offset += len(value)
        return value

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False


class FuelAutomationTests(unittest.TestCase):
    def test_retries_a_transient_download_failure(self):
        attempts = 0

        def opener(*_, **__):
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise OSError("temporary outage")
            return FakeResponse(b'{"ok": true}')

        self.assertEqual(fuel.fetch_bytes("https://example.test", attempts=2, opener=opener, sleeper=lambda _: None), b'{"ok": true}')
        self.assertEqual(attempts, 2)

    def test_opet_fixture_builds_istanbul_compact_prices(self):
        source = json.loads((FIXTURES / "opet_allprices_valid.json").read_text())
        normalized = [fuel.normalize_district(row) for row in source]
        compact = fuel.build_compact_prices(normalized, 32.3, "2026-09-19T00:00:00Z")
        self.assertEqual(compact.gasoline, 80.23)
        self.assertEqual(compact.diesel, 96.18)

    def test_broken_opet_fixture_cannot_produce_a_publishable_payload(self):
        source = json.loads((FIXTURES / "opet_allprices_broken.json").read_text())
        normalized = [fuel.normalize_district(row) for row in source]
        with self.assertRaises(fuel.DataValidationError):
            fuel.build_compact_prices(normalized, 32.3, "2026-09-19T00:00:00Z")

    def test_aytemiz_fixture_is_a_real_gasoline_fallback_schema(self):
        original = fuel.MIN_PROVINCES
        fuel.MIN_PROVINCES = 3
        try:
            rows, timestamp = fuel.parse_aytemiz_prices((FIXTURES / "aytemiz_prices_valid.html").read_text())
        finally:
            fuel.MIN_PROVINCES = original
        self.assertEqual(len(rows), 3)
        self.assertEqual(rows[0]["gasoline"], 80.16)
        self.assertEqual(rows[0]["diesel"], 96.12)
        self.assertEqual(timestamp, "2026-09-19T20:46:00Z")

    def test_petrol_ofisi_lpg_averages_both_istanbul_rows(self):
        payload = """
        <table><thead><tr class="table-primary"><th>Şehir</th><th>V/Max Kurşunsuz 95</th><th>PO/gaz Otogaz</th></tr></thead>
        <tbody>
        <tr class="price-row"><td>ADANA</td><td>81.90 68.25 TL/LT +KDV</td><td>40.99 34.16 TL/LT +KDV</td></tr>
        <tr class="price-row"><td>ISTANBUL (AVRUPA)</td><td>80.40 67.00 TL/LT +KDV</td><td>41.20 34.33 TL/LT +KDV</td></tr>
        <tr class="price-row"><td>ISTANBUL (ANADOLU)</td><td>80.30 66.92 TL/LT +KDV</td><td>40.60 33.83 TL/LT +KDV</td></tr>
        </tbody></table>"""
        self.assertEqual(fuel.parse_po_lpg(payload), 40.9)

    def test_petrol_ofisi_without_otogaz_column_is_rejected(self):
        with self.assertRaises(fuel.DataValidationError):
            fuel.parse_po_lpg("<table><tr><th>Şehir</th></tr><tr class=\"price-row\"><td>ISTANBUL (AVRUPA)</td></tr></table>")

    def test_large_change_needs_explicit_approval(self):
        """19 Ekim hatası: %25'lik hatalı düşüş eski eşikle yayına giriyordu."""
        now = datetime(2026, 10, 19, tzinfo=timezone.utc)
        candidate = fuel.CompactPrices(62.92, 65.10, 32, "2026-10-19T00:00:00Z")
        previous = {"gasoline": 83.68, "diesel": 96.52, "lpg": 32}
        with patch.object(fuel, "ALLOW_LARGE_CHANGE", False):
            with self.assertRaises(fuel.DataValidationError):
                fuel.validate_candidate(candidate, districts(), previous=previous, now=now)
        with patch.object(fuel, "ALLOW_LARGE_CHANGE", True):
            fuel.validate_candidate(candidate, districts(), previous=previous, now=now)

    def test_small_daily_move_is_still_published(self):
        now = datetime(2026, 10, 19, tzinfo=timezone.utc)
        candidate = fuel.CompactPrices(84.5, 97.0, 32, "2026-10-19T00:00:00Z")
        previous = {"gasoline": 83.68, "diesel": 96.52, "lpg": 32}
        with patch.object(fuel, "ALLOW_LARGE_CHANGE", False):
            fuel.validate_candidate(candidate, districts(), previous=previous, now=now)

    def test_rejects_stale_or_incomplete_or_large_change_data(self):
        stale = fuel.CompactPrices(80, 90, 32, "2026-09-01T00:00:00Z")
        with self.assertRaises(fuel.DataValidationError):
            fuel.validate_candidate(stale, districts(), previous=None, now=datetime(2026, 9, 19, tzinfo=timezone.utc))
        fresh = fuel.CompactPrices(130, 90, 32, "2026-09-19T00:00:00Z")
        with self.assertRaises(fuel.DataValidationError):
            fuel.validate_candidate(fresh, districts(), previous={"gasoline": 80, "diesel": 90, "lpg": 32}, now=datetime(2026, 9, 19, tzinfo=timezone.utc))
        with self.assertRaises(fuel.DataValidationError):
            fuel.validate_candidate(fuel.CompactPrices(80, 90, 32, "2026-09-19T00:00:00Z"), districts(2), previous=None, now=datetime(2026, 9, 19, tzinfo=timezone.utc))

    def test_stale_opet_falls_back_to_fresh_aytemiz(self):
        stale_opet = fuel.CompactPrices(80, 90, 32, "2026-09-01T00:00:00Z")
        fresh_aytemiz = fuel.CompactPrices(81, 91, 32, datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"))
        with patch.object(fuel, "fetch_opet_prices", return_value=(stale_opet, districts())), \
             patch.object(fuel, "fetch_aytemiz_prices", return_value=(districts(price=81), fresh_aytemiz.last_update)):
            compact, selected, source, _ = fuel.select_verified_prices(32, previous=None)
        self.assertEqual(compact, fresh_aytemiz)
        self.assertEqual(len(selected), 70)
        self.assertIn("Aytemiz", source)


class HeldFuelTests(unittest.TestCase):
    """2 Kasım–3 Aralık 2026: LPG 40,90 → 50,40 olunca benzin ve motorin de bir ay dondu."""

    OLD = {"gasoline": 80.34, "diesel": 100.37, "lpg": 40.9}
    RICH = {"districtPrices": districts(price=80.34)}

    def setUp(self):
        now = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        self.now = now
        guard = patch.object(fuel, "ALLOW_LARGE_CHANGE", False)
        guard.start(); self.addCleanup(guard.stop)

    def lpg(self, po, aytemiz, third=None):
        held = []
        with patch.object(fuel, "fetch_po_lpg", return_value=po), \
             patch.object(fuel, "fetch_aytemiz_lpg", return_value=aytemiz), \
             patch.object(fuel, "fetch_hasanadiguzel", return_value={"diesel": None, "lpg": third}):
            return fuel.select_verified_lpg(self.OLD, held), held

    def select(self, opet, aytemiz, lpg=40.9):
        held = []
        def compact(pair): return fuel.CompactPrices(pair[0], pair[1], lpg, self.now)
        def rows(pair):
            return [{**row, "gasoline": pair[0], "diesel": pair[1]} for row in districts()]
        with patch.object(fuel, "fetch_opet_prices", return_value=(compact(opet), rows(opet))), \
             patch.object(fuel, "fetch_aytemiz_prices", return_value=(rows(aytemiz), self.now)):
            result = fuel.select_verified_prices(lpg, self.OLD, self.RICH, held)
        return result, held

    def test_november_lpg_jump_no_longer_stops_gasoline_and_diesel(self):
        lpg, held = self.lpg(50.4, None)
        self.assertEqual(lpg, 40.9)
        self.assertEqual(len(held), 1)
        (compact, _, source, _), _ = self.select((78.0, 97.0), (78.1, 97.1), lpg)
        self.assertEqual((compact.gasoline, compact.diesel, compact.lpg), (78.0, 97.0, 40.9))
        self.assertIn("OPET", source)

    def test_lpg_jump_is_published_when_second_source_agrees(self):
        self.assertEqual(self.lpg(50.4, 50.9), (50.4, []))

    def test_lpg_uses_the_other_source_when_only_one_jumped(self):
        self.assertEqual(self.lpg(90.0, 41.5), (41.5, []))

    def test_normal_lpg_move_needs_no_second_source(self):
        self.assertEqual(self.lpg(42.0, None), (42.0, []))

    def test_lpg_without_any_source_is_not_invented(self):
        self.assertEqual(self.lpg(None, None), (None, []))

    def test_real_price_rise_is_published_when_both_providers_agree(self):
        (compact, _, _, _), held = self.select((96.0, 101.0), (96.4, 101.2))
        self.assertEqual((compact.gasoline, compact.diesel), (96.0, 101.0))
        self.assertEqual(held, [])

    def test_wrong_provider_is_replaced_by_the_sane_one(self):
        (compact, _, source, _), held = self.select((62.92, 65.10), (80.5, 100.2))
        self.assertEqual((compact.gasoline, compact.diesel), (80.5, 100.2))
        self.assertIn("Aytemiz", source)
        self.assertEqual(held, [])

    def test_only_the_unconfirmed_fuel_is_held_everywhere(self):
        (compact, rows, _, _), held = self.select((60.0, 99.0), (110.0, 99.5))
        self.assertEqual((compact.gasoline, compact.diesel), (80.34, 99.0))
        self.assertEqual({row["gasoline"] for row in rows}, {80.34})
        self.assertEqual({row["diesel"] for row in rows}, {99.0})
        self.assertEqual(len(held), 1)
        self.assertIn("Benzin", held[0])

    def test_aytemiz_lpg_table_averages_istanbul(self):
        payload = """<table><tbody>
        <tr><td></td><td>İstanbul / Anadolu</td><td></td><td>46,42</td></tr>
        <tr><td></td><td>İstanbul / Avrupa</td><td></td><td>46,72</td></tr>
        <tr><td></td><td>İzmir</td><td></td><td>45,00</td></tr></tbody></table>"""
        self.assertEqual(fuel.parse_aytemiz_lpg(payload), 46.57)


class HealthReportTests(unittest.TestCase):
    def test_streak_ignores_running_and_stops_at_success(self):
        runs = [{"status": "in_progress", "conclusion": ""}, {"status": "completed", "conclusion": "failure"},
                {"status": "completed", "conclusion": "cancelled"}, {"status": "completed", "conclusion": "success"},
                {"status": "completed", "conclusion": "failure"}]
        self.assertEqual(health.consecutive_failures(runs), 2)

    def test_opens_once_and_closes_on_recovery(self):
        def act(**kwargs):
            return health.decide(**{"ok": False, "warning": "", "previous_failures": 0, "threshold": 3, "has_open": False, **kwargs})
        self.assertEqual(act(previous_failures=1), "bekle")
        self.assertEqual(act(previous_failures=2), "ac")
        self.assertEqual(act(previous_failures=9, has_open=True), "bekle")
        self.assertEqual(act(ok=True, warning="LPG tutuldu"), "ac")
        self.assertEqual(act(ok=True, warning="LPG tutuldu", has_open=True), "bekle")
        self.assertEqual(act(ok=True, has_open=True), "kapat")
        self.assertEqual(act(ok=True), "bekle")


class TariffYearTests(unittest.TestCase):
    OLD = "https://kgm.test/2026Gecis_Ucret/x.pdf"
    NEW = "https://kgm.test/2027Gecis_Ucret/x.pdf"

    @staticmethod
    def response(status, content=b""):
        return type("Response", (), {"status_code": status, "content": content})()

    def test_new_year_folder_is_tried_first(self):
        with patch.object(toll, "YEAR", 2027):
            self.assertEqual(toll.tariff_urls(self.OLD), [self.NEW, self.OLD])
        with patch.object(toll, "YEAR", 2026):
            self.assertEqual(toll.tariff_urls(self.OLD), [self.OLD])

    def test_missing_new_folder_falls_back_to_old_year(self):
        body = b"%PDF" + b"x" * 3000
        def getter(url, **_):
            return self.response(404) if url == self.NEW else self.response(200, body)
        self.assertEqual(toll.download_pdf([self.NEW, self.OLD], getter=getter, sleeper=lambda _: None), body)

    def test_connection_failure_never_falls_back_to_old_prices(self):
        asked = []
        def getter(url, **_):
            asked.append(url)
            raise toll.requests.ConnectionError("kapalı")
        self.assertIsNone(toll.download_pdf([self.NEW, self.OLD], getter=getter, sleeper=lambda _: None))
        self.assertEqual(set(asked), {self.NEW})

    def test_one_missing_file_stops_the_whole_update(self):
        with patch.object(toll, "download_pdf", side_effect=lambda urls, **_: None if "b" in urls[0] else b"pdf"):
            toll.prefetch([["a.pdf"]])
            with self.assertRaisesRegex(RuntimeError, "b.pdf"):
                toll.prefetch([["a.pdf"], ["b.pdf"]])

    def test_same_file_is_downloaded_once(self):
        asked = []
        with patch.object(toll, "download_pdf", side_effect=lambda urls, **_: asked.append(urls) or b"pdf"):
            toll.prefetch([[self.NEW, self.OLD], [self.NEW], [self.NEW, self.OLD]])
        self.assertEqual(asked, [[self.NEW, self.OLD]])

    def test_store_round_trip_detects_corruption_and_remembers_missing(self):
        body = b"%PDF" + b"x" * 3000
        with tempfile.TemporaryDirectory() as directory, patch.object(toll, "PDF_CACHE", {self.NEW: None, self.OLD: body}):
            root = Path(directory)
            self.assertIsNone(toll.load_store(root))
            self.assertEqual(toll.save_store(root), ["2026-x.pdf"])
            self.assertEqual(toll.save_store(root), [])
            toll.PDF_CACHE.clear()
            self.assertLess(toll.load_store(root), 0.1)
            self.assertEqual(toll.PDF_CACHE, {self.NEW: None, self.OLD: body})
            (root / toll.STORE_DIR / "2026-x.pdf").write_bytes(b"%PDF bozuk")
            with self.assertRaises(RuntimeError):
                toll.load_store(root)

    def test_old_store_or_old_year_raises_a_warning(self):
        def warning(age, cache, year=2026):
            with tempfile.TemporaryDirectory() as directory:
                output = Path(directory) / "out"
                output.write_text("")
                with patch.object(toll, "PDF_CACHE", cache), patch.object(toll, "YEAR", year), \
                     patch.dict(os.environ, {"GITHUB_OUTPUT": str(output)}):
                    toll.warn_if_outdated(age)
                return output.read_text()
        self.assertEqual(warning(1, {self.OLD: b"x"}), "")
        self.assertIn("9 gündür", warning(9, {self.OLD: b"x"}))
        self.assertIn("2027 tarifesi bulunamadı", warning(1, {self.NEW: None, self.OLD: b"x"}, 2027))

    def test_slow_trickle_is_cut_off(self):
        class Slow:
            status_code = 200
            def iter_content(self, _):
                while True:
                    yield b"x"
            def close(self): pass
        clock = iter(range(0, 10_000, 30))
        with patch.object(toll.requests, "get", return_value=Slow()), \
             patch.object(toll.time, "monotonic", side_effect=lambda: next(clock)):
            with self.assertRaises(toll.requests.Timeout):
                toll._get_with_deadline("https://kgm.test", headers={}, timeout=(1, 1))


class TollAutomationTests(unittest.TestCase):
    def test_zero_cost_edges_are_removed_instead_of_published(self):
        payload = {
            "lastUpdated": "old",
            "corridors": [{
                "id": "road",
                "matrix": {
                    "entry": {
                        "entry": {"1": 0, "2": 0, "3": 0, "4": 0},
                        "broken_exit": {"1": 0, "2": 0, "3": 0, "4": 0},
                        "paid_exit": {"1": 10, "2": 20, "3": 30, "4": 40},
                    }
                },
            }],
        }
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "matrix.json"
            path.write_text(json.dumps(payload))
            self.assertTrue(toll.remove_zero_cost_matrix_edges(path))
            cleaned = json.loads(path.read_text())
        destinations = cleaned["corridors"][0]["matrix"]["entry"]
        self.assertIn("entry", destinations, "Aynı istasyon diyagonali korunmalı")
        self.assertNotIn("broken_exit", destinations)
        self.assertIn("paid_exit", destinations)

    def test_pdf_download_retries_a_transient_failure(self):
        attempts = 0

        class Response:
            status_code = 200
            content = b"%PDF" + (b"x" * 3000)

        def getter(*_, **__):
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise toll.requests.ConnectionError("temporary outage")
            return Response()

        payload = toll.download_pdf(
            ["https://example.test/toll.pdf"],
            attempts=2,
            getter=getter,
            sleeper=lambda _: None,
        )
        self.assertIsNotNone(payload)
        self.assertEqual(attempts, 2)

    def test_bridge_pdf_uses_current_tariff_not_old_side_column(self):
        rows = [
            ["ARAÇ SINIF", "ARAÇ TİPİ", "KÖPRÜ GEÇİŞ ÜCRETİ", "Mevcut Tarife"],
            ["1", "İki akslı", "59,00", "8,75"],
            ["2", "İki akslı büyük", "75,00", "11,25"],
            ["3", "Üç akslı", "168,00", "24,5"],
            ["4", "Dört veya beş akslı", "333,00", "49"],
            ["5", "Altı akslı", "440,00", "65,25"],
            ["6", "Motosiklet", "25,00", "3,5"],
        ]
        self.assertEqual(
            toll.extract_price_rows(rows, highest_numeric=True),
            {"1": 59.0, "2": 75.0, "3": 168.0, "4": 333.0, "5": 440.0, "6": 25.0},
        )

    def test_shared_bridge_pdf_populates_both_fixed_points(self):
        source = {
            "kind": "fixedPoint",
            "ids": ["15_temmuz_sehitler_koprusu", "fatih_sultan_mehmet_koprusu"],
            "label": "15 Temmuz + FSM",
            "extract": "bridge_current",
            "urls": ["https://example.test/bridges.pdf"],
        }
        prices = {"1": 59.0, "2": 75.0, "3": 168.0, "4": 333.0}
        with patch.object(toll, "PDF_SOURCES", [source]), \
             patch.object(toll, "download_pdf", return_value=b"pdf"), \
             patch.object(toll, "extract_bridge_current", return_value=prices):
            fixed, corridors = toll.scrape_pdfs()
        self.assertEqual(corridors, {})
        self.assertEqual(fixed[source["ids"][0]], prices)
        self.assertEqual(fixed[source["ids"][1]], prices)

    def test_partial_scrape_never_reaches_publish_step(self):
        with self.assertRaises(RuntimeError):
            toll.require_complete_scrape({}, {})

    def test_toll_matrix_rejects_bad_class_or_amount(self):
        payload = {
            "fixedPoints": [{"id": "bridge", "prices": {"1": 10, "2": 20, "3": 30, "4": 40}}],
            "corridors": [{"id": "road", "headlineFullTransitPrices": {"1": 10, "2": 20, "3": 30, "4": 40}}],
        }
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "matrix.json"
            path.write_text(json.dumps(payload))
            validate_toll_file(path)
            payload["corridors"][0]["headlineFullTransitPrices"]["1"] = 0
            path.write_text(json.dumps(payload))
            with self.assertRaises(fuel.DataValidationError):
                validate_toll_file(path)

    def test_toll_matrix_rejects_zero_cost_between_distinct_stations(self):
        payload = {
            "fixedPoints": [{"id": "bridge", "prices": {"1": 10, "2": 20, "3": 30, "4": 40}}],
            "corridors": [{"id": "road", "matrix": {"entry": {"exit": {"1": 0, "2": 0, "3": 0, "4": 0}}}}],
        }
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "matrix.json"
            path.write_text(json.dumps(payload))
            with self.assertRaises(fuel.DataValidationError):
                validate_toll_file(path)

    def test_manifest_detects_a_changed_file(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            data_file = root / "sample.json"
            data_file.write_text('{"version": 1}')
            payload = data_file.read_bytes()
            (root / "pricing_manifest.json").write_text(json.dumps({"files": [{
                "filename": "sample.json",
                "bytes": len(payload),
                "sha256": hashlib.sha256(payload).hexdigest(),
            }]}))
            validate_manifest(root)
            data_file.write_text('{"version": 2}')
            with self.assertRaises(fuel.DataValidationError):
                validate_manifest(root)

    def test_signed_manifest_rejects_a_manifest_mutation(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            data_file = root / "sample.json"
            data_file.write_text('{"version": 1}')
            payload = data_file.read_bytes()
            manifest = {"files": [{
                "filename": "sample.json", "bytes": len(payload), "sha256": hashlib.sha256(payload).hexdigest(),
            }]}
            private_key = Ed25519PrivateKey.generate()
            manifest["signature"] = {
                "algorithm": "ed25519",
                "keyId": "test",
                "value": base64.b64encode(private_key.sign(_canonical_manifest_payload(manifest))).decode(),
            }
            (root / "pricing_manifest.json").write_text(json.dumps(manifest))
            old_public_key = os.environ.get("PRICING_MANIFEST_PUBLIC_KEY")
            os.environ["PRICING_MANIFEST_PUBLIC_KEY"] = base64.b64encode(private_key.public_key().public_bytes_raw()).decode()
            try:
                validate_manifest(root, require_signature=True)
                manifest["generatedAt"] = "tampered"
                (root / "pricing_manifest.json").write_text(json.dumps(manifest))
                with self.assertRaises(fuel.DataValidationError):
                    validate_manifest(root, require_signature=True)
            finally:
                if old_public_key is None:
                    os.environ.pop("PRICING_MANIFEST_PUBLIC_KEY", None)
                else:
                    os.environ["PRICING_MANIFEST_PUBLIC_KEY"] = old_public_key


if __name__ == "__main__":
    unittest.main()
