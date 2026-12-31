#!/usr/bin/env python3
"""Unit tests for tools/gerar-previsao-cidades.py (stdlib unittest, offline)."""
from __future__ import annotations

import importlib.util
import io
import json
import sys
import tempfile
import unittest
import urllib.error
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

TOOLS_DIR = Path(__file__).resolve().parent
SPEC = importlib.util.spec_from_file_location("gerar_previsao_cidades", TOOLS_DIR / "gerar-previsao-cidades.py")
assert SPEC and SPEC.loader
GEN = importlib.util.module_from_spec(SPEC)
sys.modules["gerar_previsao_cidades"] = GEN
SPEC.loader.exec_module(GEN)


def _sample_payload(
    *,
    generated_at: str = "2026-12-31T08:15:00Z",
    generated_at_brt: str = "31/12/2026 às 05:15",
    nome: str = "Teresina",
) -> dict:
    days = [
        {
            "date": "2026-12-31" if i == 0 else f"2027-01-{i:02d}",
            "day_offset": i,
            "weekday_pt": ["quinta", "sexta", "sábado", "domingo", "segunda", "terça", "quarta"][i],
            "weekday_short_pt": ["qui", "sex", "sáb", "dom", "seg", "ter", "qua"][i],
            "score": round(81.4 - i, 1),
            "nota": int(round(81.4 - i)),
            "score_label_pt": "Muito bom" if (81.4 - i) >= 75 else "Bom",
            "score_tier": "high" if (81.4 - i) >= 75 else "mid",
            "best_window": "06:00–09:00",
        }
        for i in range(7)
    ]
    return {
        "generated_at": generated_at,
        "generated_at_brt": generated_at_brt,
        "timezone": "America/Sao_Paulo",
        "water_color": "clara",
        "species_order": ["tucunare", "traira"],
        "cities": [
            {
                "slug": "teresina",
                "nome": nome,
                "uf": "PI",
                "lat": -5.0892,
                "lon": -42.8019,
                "ambiente": "rio",
                "ambiente_label_pt": "Rio",
                "water_color": "clara",
                "date": "2026-12-31",
                "timezone": "America/Fortaleza",
                "generated_at": generated_at,
                "daily_weather": {
                    "2026-12-31": {"temp_min": 23, "temp_max": 32, "wind_kmh": 9, "weather": "poucas nuvens"},
                },
                "daily_moon": {
                    "2026-12-31": {"phase_pt": "minguante", "illumination": 40},
                },
                "species": {
                    "tucunare": {
                        "nome_pt": "Tucunaré",
                        "score": 81.4,
                        "nota": 81,
                        "score_label_pt": "Muito bom",
                        "score_tier": "high",
                        "best_window": "06:00–09:00",
                        "best_time_windows": ["06:00–09:00", "15:00–18:00"],
                        "reasons": ["Temperatura: na faixa em que o peixe mais se alimenta", "Vento: leve"],
                        "days": days,
                    },
                    "traira": {
                        "nome_pt": "Traíra",
                        "score": 74.6,
                        "nota": 75,
                        "score_label_pt": "Bom",
                        "score_tier": "mid",
                        "best_window": "17:00–20:00",
                        "best_time_windows": ["17:00–20:00"],
                        "reasons": ["Vento: leve"],
                        "days": days,
                    },
                },
            },
            {
                "slug": "barra-bonita",
                "nome": "Barra Bonita",
                "uf": "SP",
                "lat": -22.4947,
                "lon": -48.5583,
                "ambiente": "barragem",
                "ambiente_label_pt": "Represa / açude",
                "water_color": "clara",
                "date": "2026-12-31",
                "timezone": "America/Sao_Paulo",
                "generated_at": generated_at,
                "daily_weather": {},
                "daily_moon": {},
                "species": {
                    "tucunare": {
                        "nome_pt": "Tucunaré",
                        "score": 88.0,
                        "nota": 88,
                        "score_label_pt": "Muito bom",
                        "score_tier": "high",
                        "best_window": "06:00–09:00",
                        "best_time_windows": ["06:00–09:00"],
                        "reasons": ["Temperatura: ideal"],
                        "days": days,
                    }
                },
            },
        ],
    }


class _FakeHTTPResponse:
    def __init__(self, body: bytes) -> None:
        self._body = body

    def read(self) -> bytes:
        return self._body

    def __enter__(self) -> _FakeHTTPResponse:
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        return False


class GeneratorTests(unittest.TestCase):
    def test_normalize_api_url(self) -> None:
        self.assertEqual(
            GEN.normalize_api_url("https://pescacerta-api.3-18-194-76.sslip.io"),
            "https://pescacerta-api.3-18-194-76.sslip.io/public/previsao-cidades.json",
        )
        self.assertEqual(
            GEN.normalize_api_url("https://example.com/public/previsao-cidades.json"),
            "https://example.com/public/previsao-cidades.json",
        )
        with self.assertRaises(ValueError):
            GEN.normalize_api_url("ftp://example.com/x.json")

    def test_fetch_retries_on_5xx_and_urlerror_but_not_4xx(self) -> None:
        sleeps: list[float] = []
        calls = {"n": 0}

        def fake_5xx(req, timeout=0):
            calls["n"] += 1
            if calls["n"] < 3:
                raise urllib.error.HTTPError(req.full_url, 503, "Service Unavailable", {}, io.BytesIO(b""))
            return _FakeHTTPResponse(b'{"ok":true}')

        with mock.patch.object(GEN.urllib.request, "urlopen", side_effect=fake_5xx):
            data = GEN.fetch_json_from_url("https://example.com/api.json", sleep_fn=sleeps.append)
        self.assertEqual(data, {"ok": True})
        self.assertEqual(calls["n"], 3)
        self.assertEqual(sleeps, [1.0, 3.0])

        sleeps.clear()
        calls["n"] = 0

        def fake_urlerror(req, timeout=0):
            calls["n"] += 1
            if calls["n"] < 3:
                raise urllib.error.URLError("reset")
            return _FakeHTTPResponse(b'{"ok":2}')

        with mock.patch.object(GEN.urllib.request, "urlopen", side_effect=fake_urlerror):
            data = GEN.fetch_json_from_url("https://example.com/api.json", sleep_fn=sleeps.append)
        self.assertEqual(data, {"ok": 2})
        self.assertEqual(calls["n"], 3)

        calls["n"] = 0

        def fake_404(req, timeout=0):
            calls["n"] += 1
            raise urllib.error.HTTPError(req.full_url, 404, "Not Found", {}, io.BytesIO(b""))

        with mock.patch.object(GEN.urllib.request, "urlopen", side_effect=fake_404):
            with self.assertRaises(urllib.error.HTTPError):
                GEN.fetch_json_from_url("https://example.com/api.json", sleep_fn=sleeps.append)
        self.assertEqual(calls["n"], 1)

    def test_score_tier_aligns_with_unrounded_score_and_label(self) -> None:
        # 74.6 rounds to 75, yet label is "Bom" -> must stay tier-mid, not tier-high.
        self.assertEqual(GEN.score_tier_class(score=74.6, nota=75, label_pt="Bom"), "tier-mid")
        self.assertEqual(GEN.score_tier_class(score=75.0, nota=75, label_pt="Muito bom"), "tier-high")
        self.assertEqual(GEN.score_tier_class(score=59.6, nota=60, label_pt="Moderado"), "tier-low")
        self.assertEqual(GEN.score_tier_class(nota=75, label_pt="Bom"), "tier-mid")

    def test_fresh_generation_outputs_seo_cta_escaping_static_dates_and_sitemap(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            payload = _sample_payload(nome='Teresina <script>alert("x")</script>')
            payload["cities"][0]["species"]["tucunare"]["reasons"] = ['Vento <script>alert("xss")</script>']
            now = datetime(2026, 12, 31, 12, 0, tzinfo=timezone.utc)

            stats = GEN.generate_site(payload, out_root=root, now_utc=now)
            self.assertEqual(stats["cities_written"], 2)
            self.assertFalse(stats["is_stale"])
            self.assertTrue(stats["robots_created"])

            city_html = (root / "pescacerta" / "previsao" / "teresina" / "index.html").read_text(encoding="utf-8")
            self.assertIn("Atualizado em 31/12/2026 às 05:15 (horário de Brasília)", city_html)
            self.assertIn("Escala de 0 a 100:", city_html)
            self.assertIn("06:00–09:00", city_html)
            # Static HTML uses concrete dates ('qui, 31/12', 'sex, 1/1') instead of hardcoded Hoje/Amanhã.
            self.assertIn('<strong class="day-label">qui, 31/12</strong>', city_html)
            self.assertIn('<strong class="day-label">sex, 1/1</strong>', city_html)
            self.assertIn('data-city-tz="America/Fortaleza"', city_html)
            # 74.6 (nota 75, Bom) renders tier-mid!
            self.assertIn('class="score-pill tier-mid" aria-label="Nota 75 de 100, Bom"', city_html)
            # JSON-LD escapes '<' as \u003c
            self.assertIn("\\u003cscript>", city_html)
            self.assertNotIn("<script>alert", city_html)
            self.assertIn("&lt;script&gt;alert(&quot;xss&quot;)&lt;/script&gt;", city_html)
            self.assertIn(
                "https://felipenunes04.github.io/pescacerta/?utm_source=site&amp;utm_medium=cidade&amp;utm_campaign=teresina",
                city_html,
            )
            self.assertIn('<link rel="canonical" href="https://felipenunes04.github.io/pescacerta/previsao/teresina/">', city_html)
            self.assertIn('<meta property="og:image" content="https://felipenunes04.github.io/pescacerta/og-image.jpg">', city_html)

            sitemap_path = root / "sitemap.xml"
            tree = ET.fromstring(sitemap_path.read_text(encoding="utf-8"))
            ns = "{http://www.sitemaps.org/schemas/sitemap/0.9}"
            urls = {
                el.find(f"{ns}loc").text: (el.find(f"{ns}lastmod").text if el.find(f"{ns}lastmod") is not None else None)
                for el in tree.findall(f"{ns}url")
            }
            # Root, privacy, support, and pescacerta are included WITHOUT fake lastmod since they didn't change.
            self.assertIn("https://felipenunes04.github.io/", urls)
            self.assertIn("https://felipenunes04.github.io/privacy/", urls)
            self.assertIn("https://felipenunes04.github.io/support/", urls)
            self.assertIn("https://felipenunes04.github.io/pescacerta/", urls)
            self.assertIsNone(urls["https://felipenunes04.github.io/"])
            self.assertIsNone(urls["https://felipenunes04.github.io/privacy/"])
            self.assertIsNone(urls["https://felipenunes04.github.io/support/"])
            self.assertIsNone(urls["https://felipenunes04.github.io/pescacerta/"])
            # Newly generated city and index pages DO get lastmod.
            self.assertEqual(urls["https://felipenunes04.github.io/pescacerta/previsao/"], "2026-12-31")
            self.assertEqual(urls["https://felipenunes04.github.io/pescacerta/previsao/teresina/"], "2026-12-31")

            # Re-running with identical data on a later day must NOT bump lastmod for unchanged pages.
            later = datetime(2027, 1, 1, 12, 0, tzinfo=timezone.utc)
            stats2 = GEN.generate_site(payload, out_root=root, now_utc=later)
            self.assertEqual(stats2["pages_changed"], 0)
            tree2 = ET.fromstring(sitemap_path.read_text(encoding="utf-8"))
            urls2 = {
                el.find(f"{ns}loc").text: (el.find(f"{ns}lastmod").text if el.find(f"{ns}lastmod") is not None else None)
                for el in tree2.findall(f"{ns}url")
            }
            self.assertEqual(urls2["https://felipenunes04.github.io/pescacerta/previsao/teresina/"], "2026-12-31")

    def test_robots_txt_preserved_if_already_present(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "robots.txt").write_text("User-agent: *\nDisallow: /private/\n", encoding="utf-8")
            now = datetime(2026, 12, 31, 12, 0, tzinfo=timezone.utc)
            stats = GEN.generate_site(_sample_payload(), out_root=root, now_utc=now)
            self.assertFalse(stats["robots_created"])
            self.assertEqual((root / "robots.txt").read_text(encoding="utf-8"), "User-agent: *\nDisallow: /private/\n")

    def test_stale_payload_over_36h_hides_numbers_updated_line_and_duplicate_cta(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            gen_dt = datetime(2026, 12, 29, 20, 0, tzinfo=timezone.utc)
            now = gen_dt + timedelta(hours=37)
            stats = GEN.generate_site(
                _sample_payload(generated_at=gen_dt.isoformat()),
                out_root=root,
                now_utc=now,
            )
            self.assertTrue(stats["is_stale"])

            city_html = (root / "pescacerta" / "previsao" / "teresina" / "index.html").read_text(encoding="utf-8")
            self.assertIn("Previsão desatualizada — veja no app", city_html)
            self.assertNotIn("Atualizado em", city_html)
            self.assertEqual(city_html.count("Baixar o Pesca Certa (grátis)"), 1)
            self.assertNotIn("Próximos 7 dias", city_html)
            self.assertNotIn("06:00–09:00", city_html)

            index_html = (root / "pescacerta" / "previsao" / "index.html").read_text(encoding="utf-8")
            self.assertIn("Previsão desatualizada — veja no app", index_html)
            self.assertNotIn("Atualizado em", index_html)
            self.assertEqual(index_html.count("Baixar o Pesca Certa (grátis)"), 1)

    def test_does_not_delete_existing_city_pages_unless_prune_passed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            orphan = root / "pescacerta" / "previsao" / "cidade-antiga"
            orphan.mkdir(parents=True)
            (orphan / "index.html").write_text("<html>old</html>", encoding="utf-8")

            now = datetime(2026, 12, 31, 12, 0, tzinfo=timezone.utc)
            # Default: prune=False -> must preserve existing city page.
            GEN.generate_site(_sample_payload(), out_root=root, now_utc=now)
            self.assertTrue((orphan / "index.html").exists())
            sitemap = (root / "sitemap.xml").read_text(encoding="utf-8")
            self.assertIn("/pescacerta/previsao/cidade-antiga/", sitemap)

            # With prune=True -> removes orphan city folder.
            GEN.generate_site(_sample_payload(), out_root=root, now_utc=now, prune=True)
            self.assertFalse(orphan.exists())

            bad = _sample_payload()
            bad["cities"][0]["slug"] = "../../etc"
            with self.assertRaises(ValueError):
                GEN.generate_site(bad, out_root=root, now_utc=now)

    def test_compact_daily_weather_and_moon_rendered(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            payload = _sample_payload()
            city0 = payload["cities"][0]
            city0["daily_weather"] = {
                "2026-12-31": {"temp_min": 21, "temp_max": 29, "wind_kmh": 11, "weather": "nublado"}
            }
            city0["daily_moon"] = {"2026-12-31": {"phase_pt": "cheia", "illumination": 99}}
            now = datetime(2026, 12, 31, 12, 0, tzinfo=timezone.utc)
            GEN.generate_site(payload, out_root=root, now_utc=now)
            city_html = (root / "pescacerta" / "previsao" / "teresina" / "index.html").read_text(encoding="utf-8")
            self.assertIn("21–29°C · nublado · vento 11 km/h · Lua cheia", city_html)

    def test_cli_input_mode_writes_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fixture = root / "fixture.json"
            fixture.write_text(json.dumps(_sample_payload()), encoding="utf-8")
            rc = GEN.main(
                [
                    "--input",
                    str(fixture),
                    "--out-root",
                    str(root),
                    "--now",
                    "2026-12-31T12:00:00Z",
                ]
            )
            self.assertEqual(rc, 0)
            self.assertTrue((root / "pescacerta" / "previsao" / "teresina" / "index.html").exists())


if __name__ == "__main__":
    unittest.main()
