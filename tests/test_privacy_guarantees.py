from __future__ import annotations

import datetime as dt
import json
import os
import stat
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

from apotheken_ai.clients.model_router import ModelRouter
from apotheken_ai.config import Settings
from apotheken_ai.orchestrator.jobs import (
    cleanup_and_scrub_jobs_on_disk,
    create_job,
    list_jobs,
    load_job,
)
from apotheken_ai.orchestrator.workflows import (
    run_admin_doc_job,
    run_hr_doc_job,
    run_personal_inbox_job,
)
from apotheken_ai.privacy import redact_accidental_pii, scrub_hr_value_for_cloud


class TestPrivacyScrubber(unittest.TestCase):
    def test_redact_accidental_pii_comprehensive_and_preserves_clinical_and_placeholders(self) -> None:
        sample = (
            "Patientin: Frau Mareike Berger, geb. am 14.05.1988, wohnhaft in der Hauptstraße 12a, "
            "89407 Dillingen (Große Allee 28 A). Telefon: +49 8272 2481, Tel. 08272 / 2481, "
            "Mobil: 0171-1234567, E-Mail: mareike.berger@example.de, IBAN: DE89 3704 0044 0532 0130 00. "
            "KVNR: A123456789, SV-Nr.: 65 140588 M 012, Steuer-ID: 12 345 678 901, "
            "Rezept-Nr.: RX-2026-998877. Vertreter: Frau Müllers und Herrn Dr. med. Thomas Weber. "
            "Stellvertretung: Sandra Greck. Eintritt: 01.04.2026 bzw. 12. März 1985. "
            "Gehalt 4.850,00 € sowie 5200 EUR brutto. "
            "Platzhalter: {{VOLLER_NAME}} verdient {{BRUTTOGEHALT}} EUR. "
            "Klinisch: 3 Messungen im Abstand von 1-2 Min., Kassenhöchstbetrag 42 €, § 129 SGB V, "
            "Sehr geehrte Damen und Herren."
        )
        redacted = redact_accidental_pii(sample, strict_hr=False)

        for leaked in (
            "Mareike Berger",
            "14.05.1988",
            "Hauptstraße 12a",
            "89407 Dillingen",
            "Große Allee 28 A",
            "+49 8272 2481",
            "08272 / 2481",
            "0171-1234567",
            "mareike.berger@example.de",
            "DE89 3704 0044 0532 0130 00",
            "A123456789",
            "65 140588 M 012",
            "12 345 678 901",
            "RX-2026-998877",
            "Müllers",
            "Thomas Weber",
            "Sandra Greck",
            "01.04.2026",
            "12. März 1985",
            "4.850,00",
            "5200 EUR brutto",
        ):
            self.assertNotIn(leaked, redacted, f"Expected '{leaked}' to be redacted from: {redacted}")

        self.assertIn("{{VOLLER_NAME}}", redacted)
        self.assertIn("{{BRUTTOGEHALT}} EUR", redacted)
        self.assertIn("1-2 Min.", redacted)
        self.assertIn("42 €", redacted)
        self.assertIn("§ 129 SGB V", redacted)
        self.assertIn("Sehr geehrte Damen und Herren", redacted)

        # strict_hr=True also scrubs unlabelled Euro amounts while preserving placeholders
        hr_text = "Sonderzahlung 4800 EUR und {{BRUTTOGEHALT}} EUR"
        hr_redacted = scrub_hr_value_for_cloud(
            hr_text,
            local_pii={"first_name": "Max", "last_name": "Mustermann"},
        )
        self.assertNotIn("4800", hr_redacted)
        self.assertIn("{{BRUTTOGEHALT}} EUR", hr_redacted)


AGENTS_DIR = Path(__file__).resolve().parent.parent / "agents"


class TestModelRouterPrivacy(unittest.IsolatedAsyncioTestCase):
    async def test_local_only_never_routes_to_gemini(self) -> None:
        cfg = Settings(
            gemini_api_key="test-key",
            agents_dir=AGENTS_DIR,
        )
        router = ModelRouter(cfg)
        self.assertEqual(router.resolve_route("local_only", False), ("lemonade", cfg.lemonade_chat_model))
        self.assertEqual(router.resolve_route("local_only", True), ("lemonade", cfg.lemonade_chat_model))

        res = await router.gemini_grounded_research("Test query", privacy="local_only")
        self.assertFalse(res["grounded"])
        self.assertEqual(res["text"], "")

        router._call_lemonade = AsyncMock(  # type: ignore[method-assign]
            return_value={
                "provider": "lemonade",
                "model": cfg.lemonade_chat_model,
                "raw_text": "ok",
                "text": "ok",
            }
        )
        router.gemini_client = MagicMock()
        out = await router.chat(
            messages=[{"role": "user", "content": "Retaxation Herr Weber"}],
            privacy="local_only",
            prefer_frontier=True,
        )
        self.assertEqual(out["provider"], "lemonade")
        router._call_lemonade.assert_awaited_once()
        router.gemini_client.chat.completions.create.assert_not_called()


class TestWorkflowPrivacyEnforcement(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self._tmp.name)
        self.cfg = Settings(
            gemini_api_key="dummy-key",
            agents_dir=AGENTS_DIR,
            data_dir=self.tmp_path,
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    async def test_admin_backoffice_ignores_public_override_and_stays_local_only(self) -> None:
        recorded_calls: list[dict] = []

        async def fake_chat(
            router_self,
            messages,
            privacy="local_only",
            prefer_frontier=False,
            **kwargs,
        ):
            recorded_calls.append(
                {"privacy": privacy, "prefer_frontier": prefer_frontier, "messages": messages}
            )
            payload = json.dumps(
                {
                    "subject": "Einspruch",
                    "filename_slug": "einspruch-test",
                    "recipient_lines": ["Krankenkasse"],
                    "meta_fields": {"Rezept-Nr.": "[Nr.]"},
                    "salutation": "Sehr geehrte Damen und Herren,",
                    "sections": [{"heading": "Sachverhalt", "body": "Text"}],
                    "attachments": [],
                }
            )
            return {
                "provider": "lemonade",
                "model": "Qwen3.8-27B-GGUF-Q4_K_M",
                "raw_text": payload,
                "text": payload,
            }

        with (
            patch("apotheken_ai.orchestrator.jobs.get_settings", return_value=self.cfg),
            patch("apotheken_ai.orchestrator.registry.get_settings", return_value=self.cfg),
            patch("apotheken_ai.clients.model_router.get_settings", return_value=self.cfg),
            patch("apotheken_ai.orchestrator.workflows.brain_query_impl", new=AsyncMock(return_value=[])),
            patch(
                "apotheken_ai.orchestrator.workflows.create_din5008_docx_impl",
                new=AsyncMock(return_value={"docx_path": "KI-Workspace/01_KI-Review-Staging/Admin-Dokumente/test.docx", "bytes": 100}),
            ),
            patch.object(ModelRouter, "chat", new=fake_chat),
        ):
            raw_params = {
                "doc_type": "retax_einspruch",
                "branch": "wertingen",
                "title_hint": "Retax Patientenfall Weber",
                "instructions": "Einspruch für Patient Thomas Weber, geb. 14.05.1988, KVNR A123456789.",
                "privacy": "public_ok",  # Attempted downgrade must be ignored!
            }
            job = create_job("admin_doc", dict(raw_params))
            await run_admin_doc_job(job, raw_params=raw_params)

        self.assertEqual(job.status, "completed")
        self.assertGreaterEqual(len(recorded_calls), 2)
        for call in recorded_calls:
            self.assertEqual(call["privacy"], "local_only")
            self.assertFalse(call["prefer_frontier"])

    async def test_hr_doc_and_personal_inbox_scrub_all_pii_from_cloud_prompts(self) -> None:
        cloud_prompts: list[str] = []
        created_contracts: list[dict] = []

        async def fake_chat(
            router_self,
            messages,
            privacy="local_only",
            prefer_frontier=False,
            **kwargs,
        ):
            prompt_blob = "\n".join(str(m.get("content", "")) for m in messages)
            if privacy == "public_ok":
                cloud_prompts.append(prompt_blob)

            # First local_only stage in run_personal_inbox_job: Qwen omits "Petra König" from other_person_names!
            if privacy == "local_only":
                triage = {
                    "first_name": "Erika",
                    "last_name": "Müller",
                    "salutation": "Frau",
                    "birth_date": "14.05.1988",
                    "address": "Bahnhofstr. 9, 89407 Dillingen",
                    "start_date": "01.05.2026",
                    "end_date": "",
                    "gross_salary_eur": "5.400,00",
                    "weekly_hours": "40",
                    "deputy_name": "Sandra Greck",
                    "other_person_names": [],  # Deliberately incomplete!
                    "branch": "dillingen",
                    "position": "Filialleitung (Nachfolge für Müllers Team, 5.400 € brutto)",
                    "overall_grade": 1,
                    "explicit_intent": "arbeitsvertrag",
                    "key_duties": [
                        "Übergabe von Müllers Heimbelieferung",
                        "Abstimmung mit Frau Petra König und Dr. Klein in Bahnhofstr. 9, 89407 Dillingen",
                    ],
                    "goals_and_profile": "Müllervertretung, geb. am 14.05.1988, Gehalt 4800 EUR, Tel. 0176-11223344.",
                }
                raw = json.dumps(triage, ensure_ascii=False)
                return {"provider": "lemonade", "model": "Qwen3.8-27B", "raw_text": raw, "text": raw}

            contract = {
                "title": "ARBEITSVERTRAG ({{VOLLER_NAME}})",
                "employer_block": "Riesinger Apotheken\n{{FILIALE_NAME}}\n{{FILIALE_ADRESSE}}",
                "employee_block": "{{ANREDE}} {{VOLLER_NAME}}\ngeb. am {{GEBURTSDATUM}}\n{{ADRESSE}}",
                "clauses": [{"heading": "§ 1", "body": "Stellung für {{ANREDE}} {{VOLLER_NAME}} ab {{EINTRITTSDATUM}} mit {{BRUTTOGEHALT}} EUR."}],
            }
            raw = json.dumps(contract, ensure_ascii=False)
            return {"provider": "gemini", "model": "gemini-4-carbon", "raw_text": raw, "text": raw}

        async def fake_create_contract(**kwargs):
            created_contracts.append(kwargs)
            return {"docx_path": "KI-Verwaltung/01_Arbeitsvertraege-Entwuerfe/test.docx", "bytes": 123, "compartment": "KI-Verwaltung"}

        raw_doc_text = (
            "Stellenbeschreibung Frau Erika Müller, geb. am 14.05.1988, Bahnhofstr. 9, 89407 Dillingen.\n"
            "Vertretung: Frau Petra König. Kooperation mit Dr. Klein. Vergütung: 5.400,00 € brutto."
        )
        fake_nc = MagicMock()
        fake_nc.extract_text = AsyncMock(return_value=raw_doc_text)
        fake_nc.upload_markdown = AsyncMock(return_value="ok")

        with (
            patch("apotheken_ai.orchestrator.jobs.get_settings", return_value=self.cfg),
            patch("apotheken_ai.orchestrator.registry.get_settings", return_value=self.cfg),
            patch("apotheken_ai.clients.model_router.get_settings", return_value=self.cfg),
            patch("apotheken_ai.orchestrator.workflows.NextcloudClient", return_value=fake_nc),
            patch("apotheken_ai.orchestrator.workflows.create_hr_arbeitsvertrag_impl", new=fake_create_contract),
            patch.object(ModelRouter, "chat", new=fake_chat),
        ):
            hr_raw_params = {
                "hr_type": "arbeitsvertrag",
                "branch": "dillingen",
                "position": "Filialleitung (Nachfolge für Müllers Team, 5.400 € brutto, ab 01.05.2026)",
                "weekly_hours": "40",
                "fixed_term": "unbefristet",
                "tariff_mode": "Übertariflich 4800 EUR brutto",
                "key_duties": [
                    "Übergabe von Bergers Heimbelieferung mit Frau Dr. Klein in der Bahnhofstr. 9, 89407 Dillingen",
                    "Müllervertretung im Labor",
                ],
                "performance_notes": "Gehalt 4800 EUR, Tel. 0176-11223344, Müller-Team",
                "local_pii": {
                    "first_name": "Erika",
                    "last_name": "Müller",
                    "salutation": "Frau",
                    "birth_date": "14.05.1988",
                    "address": "Bahnhofstr. 9, 89407 Dillingen",
                    "start_date": "01.05.2026",
                    "gross_salary_eur": "5.400,00",
                    "deputy_name": "Sandra Greck",
                },
            }
            hr_job = create_job("hr_doc", dict(hr_raw_params))
            await run_hr_doc_job(hr_job, raw_params=hr_raw_params)
            self.assertEqual(hr_job.status, "completed")

            inbox_job = create_job(
                "personal_inbox",
                {"nc_source_path": "KI-Verwaltung/00_Personal-Inbox/_Verarbeitet/Erika Mueller.doc", "forced_mode": "auto"},
            )
            await run_personal_inbox_job(inbox_job)
            self.assertEqual(inbox_job.status, "completed")

        self.assertGreaterEqual(len(cloud_prompts), 4)
        forbidden_leaks = (
            "Erika",
            "Müller",
            "Mueller",
            "Müllers",
            "Berger",
            "Petra",
            "König",
            "Klein",
            "Sandra",
            "Greck",
            "Bahnhofstr",
            "89407",
            "5.400",
            "4800",
            "01.05.2026",
            "14.05.1988",
            "0176",
        )
        for prompt in cloud_prompts:
            for leak in forbidden_leaks:
                self.assertNotIn(leak, prompt, f"PII leak '{leak}' found in cloud prompt!\n{prompt}")

        # Verify local hydration still restored the real employee name in the generated DOCX payload
        self.assertEqual(len(created_contracts), 2)
        self.assertIn("Erika Müller", created_contracts[0]["employee_block"])
        self.assertIn("Erika Müller", created_contracts[1]["employee_block"])


class TestJobStorageAndRetention(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self._tmp.name)
        self.cfg = Settings(
            data_dir=self.tmp_path,
            hr_job_retention_hours=24,
            job_retention_hours=168,
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_zero_pii_persistence_permissions_and_cleanup(self) -> None:
        with patch("apotheken_ai.orchestrator.jobs.get_settings", return_value=self.cfg):
            hr_params = {
                "hr_type": "arbeitsvertrag",
                "branch": "wertingen",
                "position": "PTA",
                "key_duties": ["Beratung mit Frau Sonja Weber, Tel. 0171-9988776"],
                "performance_notes": "Gehalt 3900 EUR brutto, geb. am 02.03.1990",
                "local_pii": {
                    "first_name": "Erika",
                    "last_name": "Musterfrau",
                    "birth_date": "02.03.1990",
                    "address": "Musterweg 5, 86637 Wertingen",
                    "gross_salary_eur": "3.900,00",
                },
            }
            hr_job = create_job("hr_doc", hr_params)

            admin_params = {
                "doc_type": "retax_einspruch",
                "branch": "wertingen",
                "title_hint": "Retax Frau Sonja Weber",
                "instructions": "Patientin Sonja Weber, KVNR B987654321, Bahnhofstr. 3",
            }
            admin_job = create_job("admin_doc", admin_params)

            # Caller dicts remain intact for in-memory execution
            self.assertEqual(hr_params["local_pii"]["first_name"], "Erika")
            self.assertIn("B987654321", admin_params["instructions"])

            jobs_dir = self.tmp_path / "jobs"
            self.assertEqual(stat.S_IMODE(jobs_dir.stat().st_mode), 0o700)

            hr_file = jobs_dir / f"{hr_job.job_id}.json"
            self.assertEqual(stat.S_IMODE(hr_file.stat().st_mode), 0o600)
            raw_hr_disk = hr_file.read_text(encoding="utf-8")
            for secret in ("Erika", "Musterfrau", "02.03.1990", "Musterweg 5", "3.900,00", "3900 EUR", "Sonja Weber", "0171-9988776"):
                self.assertNotIn(secret, raw_hr_disk)

            admin_file = jobs_dir / f"{admin_job.job_id}.json"
            raw_admin_disk = admin_file.read_text(encoding="utf-8")
            self.assertNotIn("B987654321", raw_admin_disk)
            self.assertNotIn("Sonja Weber", raw_admin_disk)

            loaded = load_job(hr_job.job_id)
            assert loaded is not None
            self.assertEqual(loaded.params["local_pii"]["redacted"], True)
            self.assertIn("first_name", loaded.params["local_pii"]["provided_keys"])

            # Write a legacy plaintext expired HR job (>24h) and a legacy plaintext recent admin job (0644)
            old_ts = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=30)).isoformat()
            expired_hr = {
                "job_id": "legacyoldhr1",
                "job_type": "hr_doc",
                "status": "completed",
                "created_at": old_ts,
                "updated_at": old_ts,
                "params": {"local_pii": {"first_name": "Alt", "last_name": "Name", "gross_salary_eur": "4000"}},
                "logs": [],
                "result": {},
                "error": "",
            }
            expired_path = jobs_dir / "legacyoldhr1.json"
            expired_path.write_text(json.dumps(expired_hr), encoding="utf-8")

            recent_ts = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=2)).isoformat()
            legacy_admin = {
                "job_id": "legacyadmin1",
                "job_type": "admin_doc",
                "status": "completed",
                "created_at": recent_ts,
                "updated_at": recent_ts,
                "params": {"instructions": "Patient Klaus Becker, Tel. 0151-22334455"},
                "logs": [],
                "result": {},
                "error": "",
            }
            legacy_admin_path = jobs_dir / "legacyadmin1.json"
            legacy_admin_path.write_text(json.dumps(legacy_admin), encoding="utf-8")
            os.chmod(legacy_admin_path, 0o644)

            # Reading via API helpers immediately redacts even before cleanup runs
            listed = {j.job_id: j for j in list_jobs(limit=20)}
            self.assertNotIn("Klaus Becker", str(listed["legacyadmin1"].model_dump()))

            summary = cleanup_and_scrub_jobs_on_disk()
            self.assertEqual(summary["deleted"], 1)
            self.assertGreaterEqual(summary["scrubbed"], 1)
            self.assertFalse(expired_path.exists())
            self.assertTrue(legacy_admin_path.exists())
            self.assertEqual(stat.S_IMODE(legacy_admin_path.stat().st_mode), 0o600)
            cleaned_disk = legacy_admin_path.read_text(encoding="utf-8")
            self.assertNotIn("Klaus Becker", cleaned_disk)
            self.assertNotIn("0151-22334455", cleaned_disk)


if __name__ == "__main__":
    unittest.main()
