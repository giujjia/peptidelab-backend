import os
import logging
from pathlib import Path
from dataclasses import dataclass, field
from typing import List
from app.models.job import Job
from app.services.job_summary import caminho_resumo

logger = logging.getLogger(__name__)

@dataclass
class JobDeletionResult:
    removed: List[str] = field(default_factory=list)
    missing: List[str] = field(default_factory=list)
    failed: List[str] = field(default_factory=list)
    security_violations: List[str] = field(default_factory=list)

    @property
    def is_success(self) -> bool:
        return len(self.failed) == 0 and len(self.security_violations) == 0

class JobCleanupService:
    def __init__(self, base_storage_dir: Path):
        self.base_dir = base_storage_dir.resolve()

    def get_allowed_base_dirs(self) -> List[Path]:
        from app.core.config import settings
        dirs = [self.base_dir]
        prod_storage = getattr(settings, "STORAGE_DIR", "/app/storage")
        dirs.append(Path(prod_storage).resolve())
        test_storage = os.environ.get("TEST_STORAGE_PATH")
        if test_storage:
            dirs.append(Path(test_storage).resolve())

        tests_dir = Path("/app/tests").resolve()
        if tests_dir.exists():
            dirs.append(tests_dir)

        return list(set(dirs))

    def _alvo(self, file_path: str) -> Path:
        """Caminho que sera validado e removido: relativos sempre a partir de base_dir"""
        path_obj = Path(file_path)
        return path_obj if path_obj.is_absolute() else self.base_dir / path_obj

    def is_safe_path(self, file_path: str) -> bool:
        """
        Valida se o caminho:
        1. Não é nulo e não é uma URL lógica HTTP/S ou endpoint API.
        2. Não contém componentes '..'.
        3. O alvo (relativos a partir de base_dir) está lexicalmente e canonicamente na mesma raiz autorizada.
        4. Nenhum componente do alvo dentro da raiz é um symlink.
        """
        if not file_path or file_path.startswith(("http://", "https://", "/api/")):
            return False

        try:
            if ".." in Path(file_path).parts:
                return False

            target = self._alvo(file_path)
            resolved = target.resolve(strict=False)

            matched_base = None
            for base_dir in self.get_allowed_base_dirs():
                if target.is_relative_to(base_dir) and resolved.is_relative_to(base_dir):
                    matched_base = base_dir
                    break

            if not matched_base:
                return False

            rel_path = target.relative_to(matched_base)

            curr = matched_base
            for part in rel_path.parts:
                curr = curr / part
                if curr.is_symlink():
                    logger.warning(f"Segurança: Symlink detectado no componente {curr}")
                    return False

            return True
        except Exception as e:
            logger.error(f"Erro ao validar segurança do caminho {file_path}: {e}")
            return False

    def outputs_dir(self) -> Path:
        return self.base_dir / "outputs"

    def arquivos_do_job(self, job_id) -> List[str]:
        """Arquivos em outputs com o prefixo do Job, inclusive temporarios de entrada"""
        pasta = self.outputs_dir()
        if not pasta.is_dir():
            return []
        prefixo = f"{job_id}_"
        return [str(p) for p in pasta.iterdir() if p.name.startswith(prefixo) and p.is_file() and not p.is_symlink()]

    def delete_job_files(self, job: Job) -> JobDeletionResult:
        """
        Executa exclusão segura e idempotente dos arquivos do job.
        Preserva resultado detalhado.
        """
        result = JobDeletionResult()
        
        candidate_paths = [
            job.output_fasta_path,
            job.output_dbf_path,
            job.output_dbpepmutref_path,
            job.output_inframe_path,
            job.output_ext_path
        ]
        
        # Saidas parciais e resumo seguem o prefixo <job_id>_ mesmo sem estar nos campos do Job
        if getattr(job, "id", None) is not None:
            candidate_paths.extend(self.arquivos_do_job(job.id))
        resumo = caminho_resumo(job)
        if resumo and os.path.exists(resumo):
            candidate_paths.append(resumo)
        candidate_paths = list(dict.fromkeys(p for p in candidate_paths if p))

        if job.file_url and not job.file_url.startswith(("http://", "https://", "/api/")):
            candidate_paths.append(job.file_url)

        for p in candidate_paths:
            if not p:
                continue

            if not self.is_safe_path(p):
                logger.error(f"Segurança Violada: Caminho rejeitado no cleanup: {p}")
                result.security_violations.append(p)
                continue

            target = self._alvo(p)

            if not target.exists():
                result.missing.append(p)
                continue

            if target.is_dir() or target.is_symlink():
                result.security_violations.append(p)
                continue

            try:
                target.unlink()
                result.removed.append(p)
                logger.info(f"Arquivo de job removido com sucesso: {p}")
            except Exception as e:
                logger.error(f"Falha de I/O ao remover arquivo {p}: {e}")
                result.failed.append(p)

        return result
