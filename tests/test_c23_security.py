import asyncio
import os
import tempfile
import unittest
import zipfile
from types import SimpleNamespace
from unittest import mock

import pandas as pd
from fastapi import HTTPException
from fastapi.testclient import TestClient

from app.core.config import settings
from app.core.rate_limiter import rate_limiter
from app.main import app
from app.processors import dispatch
from app.processors.esm_predictor import ESM1vPredictor
from app.processors.utils import load_proteins_fasta, load_transcripts_versioned
from app.services import analysis_limits, analysis_session


class TestC23Security(unittest.TestCase):
    def test_fasta_loaders_filter_by_target_bases(self):
        with tempfile.TemporaryDirectory() as tmp:
            nm_path = os.path.join(tmp, "nm.fasta")
            with open(nm_path, "w") as f:
                f.write(">NM_0001.1 desc\nATGGCC\nTAA\n>NM_0002.1 desc\nATGTTT\nTAG\n")
            nm = load_transcripts_versioned(nm_path, target_bases={"NM_0002"})
            self.assertEqual(list(nm.keys()), ["NM_0002"])
            self.assertEqual(nm["NM_0002"][1], "ATGTTTTAG")

            np_path = os.path.join(tmp, "np.fasta")
            with open(np_path, "w") as f:
                f.write(">NP_0001.1 desc\nMKKK\n>NP_0002.1 desc\nMAAA\n")
            np_map = load_proteins_fasta(np_path, target_bases={"NP_0001"})
            self.assertEqual(list(np_map.keys()), ["NP_0001"])
            self.assertEqual(np_map["NP_0001"], "MKKK")

    def test_sync_processor_slot_limits_concurrency(self):
        with dispatch.sync_processor_slot():
            with dispatch.sync_processor_slot():
                with self.assertRaises(HTTPException) as ctx:
                    with dispatch.sync_processor_slot():
                        pass
                self.assertEqual(ctx.exception.status_code, 503)

    def test_xlsx_size_reads_actual_decompressed_bytes(self):
        with tempfile.TemporaryDirectory() as tmp:
            zpath = os.path.join(tmp, "bomb.xlsx")
            with zipfile.ZipFile(zpath, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                zf.writestr("xl/sheet1.xml", b"A" * 5000)
            with mock.patch.object(settings, "ANALYSIS_MAX_XLSX_UNCOMPRESSED", 1024):
                total = analysis_limits._tamanho_descompactado_xlsx(zpath)
                self.assertGreater(total, 1024)

    def test_rate_limiter_uses_route_template_across_path_params(self):
        dep = rate_limiter(limite=1, janela=60)
        route = SimpleNamespace(path="/api/v1/analysis/download/{session_id}")
        req_a = SimpleNamespace(
            client=SimpleNamespace(host="203.0.113.55"),
            headers={},
            url=SimpleNamespace(path="/api/v1/analysis/download/aaa"),
            scope={"route": route},
        )
        req_b = SimpleNamespace(
            client=SimpleNamespace(host="203.0.113.55"),
            headers={},
            url=SimpleNamespace(path="/api/v1/analysis/download/bbb"),
            scope={"route": route},
        )
        asyncio.run(dep(req_a))
        with self.assertRaises(HTTPException) as ctx:
            asyncio.run(dep(req_b))
        self.assertEqual(ctx.exception.status_code, 429)

    def test_esm_predictor_rejects_special_tokens_in_sequence(self):
        predictor = object.__new__(ESM1vPredictor)
        with self.assertRaises(ValueError):
            predictor.predict("ACDE<mask>FGHIK", 1, "A", "G")
        with self.assertRaises(ValueError):
            predictor.predict("ACDE<eos>FGHIK", 1, "A", "G")

    def test_guest_text_rejects_over_100kb(self):
        client = TestClient(app)
        big_text = "NP_0001.1:p.Arg1His " + ("A" * (101 * 1024))
        resp = client.post(
            "/api/v1/jobs/guest",
            data={"mutation_type": "missense", "input_mode": "text", "input_text": big_text},
        )
        self.assertEqual(resp.status_code, 400)
        self.assertIn("100 KB", resp.json()["detail"])

    def test_toggle_columns_returns_404_for_missing_sheet(self):
        client = TestClient(app)
        sessao = analysis_session.criar_sessao({"data": pd.DataFrame({"a": [1]})})
        resp = client.post(
            "/api/v1/analysis/toggle-columns",
            json={"session_id": sessao.session_id, "sheet_name": "missing", "hidden_columns": ["a"]},
        )
        self.assertEqual(resp.status_code, 404)

    def test_delete_account_revokes_active_sessions(self):
        client = TestClient(app)
        reg = client.post(
            "/api/v1/auth/register",
            json={"email": "revoke_del@example.com", "password": "secret123"},
        )
        self.assertEqual(reg.status_code, 201, reg.text)
        old_token = reg.json()["access_token"]
        headers = {"Authorization": f"Bearer {old_token}"}

        delete_resp = client.delete("/api/v1/auth/account", headers=headers)
        self.assertEqual(delete_resp.status_code, 200, delete_resp.text)

        # Relogin reactivates account but old JWT must remain revoked
        relogin = client.post(
            "/api/v1/auth/login",
            json={"email": "revoke_del@example.com", "password": "secret123"},
        )
        self.assertEqual(relogin.status_code, 200, relogin.text)

        old_check = client.get("/api/v1/jobs/", headers=headers)
        self.assertEqual(old_check.status_code, 401)

    def test_saved_jobs_limit_and_14_day_retention_default(self):
        self.assertEqual(settings.JOB_RETENTION_DAYS, 14)
        self.assertEqual(settings.JOBS_MAX_SAVED_USER, 50)

        client = TestClient(app)
        reg = client.post(
            "/api/v1/auth/register",
            json={"email": "max_saved_jobs@example.com", "password": "secret123"},
        )
        self.assertEqual(reg.status_code, 201, reg.text)
        headers = {"Authorization": f"Bearer {reg.json()['access_token']}"}

        with mock.patch.object(settings, "JOBS_MAX_SAVED_USER", 1):
            first = client.post(
                "/api/v1/jobs/",
                data={"mutation_type": "missense", "input_mode": "text", "input_text": "NP_0001.1:p.Arg1His"},
                headers=headers,
            )
            self.assertEqual(first.status_code, 201, first.text)

            second = client.post(
                "/api/v1/jobs/",
                data={"mutation_type": "missense", "input_mode": "text", "input_text": "NP_0001.1:p.Arg1His"},
                headers=headers,
            )
            self.assertEqual(second.status_code, 400, second.text)
            self.assertIn("saved jobs", second.json()["detail"])
            self.assertIn("14 days", second.json()["detail"])

    def test_disk_circuit_breaker_returns_507_at_95_percent(self):
        client = TestClient(app)
        fake_usage = SimpleNamespace(total=1000, used=960, free=40)
        with mock.patch("app.services.storage.shutil.disk_usage", return_value=(fake_usage.total, fake_usage.used, fake_usage.free)):
            resp = client.post(
                "/api/v1/analysis/upload",
                files={"files": ("data.csv", b"a,b\n1,2\n", "text/csv")},
            )
            self.assertEqual(resp.status_code, 507, resp.text)

            guest = client.post(
                "/api/v1/jobs/guest",
                data={"mutation_type": "missense", "input_mode": "text", "input_text": "NP_0001.1:p.Arg1His"},
            )
            self.assertEqual(guest.status_code, 507, guest.text)

    def test_guest_file_mode_enforces_10_mutation_limit(self):
        client = TestClient(app)
        lines = "\n".join(f"NP_0001.1:p.Arg{i}His" for i in range(1, 12)).encode()
        resp = client.post(
            "/api/v1/jobs/guest",
            data={"mutation_type": "missense", "input_mode": "file"},
            files={"file": ("muts.tsv", lines, "text/plain")},
        )
        self.assertEqual(resp.status_code, 400, resp.text)
        self.assertIn("10 mutations", resp.json()["detail"])

    def test_compare_and_crossval_validate_columns_and_same_sheet_case_insensitive(self):
        import pandas as pd
        from app.services.analysis_session import criar_sessao, remover_sessao
        client = TestClient(app)
        sess = criar_sessao({
            "Round1": pd.DataFrame({"Peptide": ["ACDEFGH"], "Score": [1.0]}),
            "Round2": pd.DataFrame({"Peptide": ["ACDEFGH"], "Score": [2.0]}),
        })
        try:
            same = client.post(
                "/api/v1/analysis/run-compare",
                json={"session_id": sess.session_id, "sheet_a": "Round1", "sheet_b": "round1", "col_key": "Peptide"},
            )
            self.assertEqual(same.status_code, 400, same.text)

            bad_col = client.post(
                "/api/v1/analysis/run-compare",
                json={"session_id": sess.session_id, "sheet_a": "Round1", "sheet_b": "Round2", "col_key": "MissingCol"},
            )
            self.assertEqual(bad_col.status_code, 400, bad_col.text)

            bad_cv = client.post(
                "/api/v1/analysis/run-crossval",
                json={
                    "session_id": sess.session_id,
                    "sheet_a": "Round1",
                    "sheet_b": "Round2",
                    "join_keys": ["Peptide"],
                    "score_col_a": "Score",
                    "score_col_b": "MissingScore",
                    "margin_percentage": 10.0,
                },
            )
            self.assertEqual(bad_cv.status_code, 400, bad_cv.text)
        finally:
            remover_sessao(sess.session_id)
