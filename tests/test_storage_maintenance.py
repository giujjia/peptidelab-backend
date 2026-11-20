import unittest
from unittest import mock
import os
import shutil
import tempfile
import sys
from datetime import datetime, timedelta, timezone
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from app.core.database import Base
from app.models.job import Job, JobStatus
from app.models.user import User
from app.worker.maintenance import (
    cleanup_stale_guest_dirs,
    cleanup_orphan_uploads,
    run_purge_failed_jobs,
    check_storage_health_and_alert
)

class TestStorageMaintenance(unittest.TestCase):

    def setUp(self):
        self.test_dir = tempfile.mkdtemp(prefix="test_storage_maint_")
        os.environ["TEST_STORAGE_PATH"] = self.test_dir
        
        # Cria estrutura de pastas
        self.guest_dir = os.path.join(self.test_dir, "guest")
        self.uploads_dir = os.path.join(self.test_dir, "uploads")
        os.makedirs(self.guest_dir, exist_ok=True)
        os.makedirs(self.uploads_dir, exist_ok=True)

    def tearDown(self):
        if os.path.exists(self.test_dir):
            shutil.rmtree(self.test_dir, ignore_errors=True)

    def test_cleanup_stale_guest_dirs(self):
        # 1. Pasta guest recente (não deve ser removida)
        recent_guest = os.path.join(self.guest_dir, "recent_123")
        os.makedirs(recent_guest, exist_ok=True)

        # 2. Pasta guest antiga (> 1 hora)
        old_guest = os.path.join(self.guest_dir, "old_123")
        os.makedirs(old_guest, exist_ok=True)
        old_time = datetime.now().timestamp() - 7200  # 2 horas atrás
        os.utime(old_guest, (old_time, old_time))

        import app.worker.maintenance as maint
        with mock.patch.object(maint, "STORAGE_PATH", self.test_dir):
            cleanup_stale_guest_dirs()

        self.assertTrue(os.path.exists(recent_guest))
        self.assertFalse(os.path.exists(old_guest))

    def test_check_storage_health(self):
        # Deve rodar sem levantar exceções
        import app.worker.maintenance as maint
        with mock.patch.object(maint, "STORAGE_PATH", self.test_dir):
            check_storage_health_and_alert()

if __name__ == "__main__":
    unittest.main()
