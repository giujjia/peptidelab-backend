import os
import shutil
import uuid
import aiofiles
from fastapi import HTTPException, UploadFile
from app.core.config import settings

MAX_FILE_SIZE = 10 * 1024 * 1024
ALLOWED_EXTENSIONS = {".txt", ".tsv", ".csv", ".xlsx"}
ALLOWED_MIME_TYPES = {
    "text/plain",
    "text/csv",
    "text/tab-separated-values",
    "application/csv",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "application/octet-stream"
}


def ensure_disk_space(path: str = None) -> None:
    target = path or os.environ.get("TEST_STORAGE_PATH", "/app/storage")
    while target and not os.path.exists(target):
        parent = os.path.dirname(target)
        if parent == target:
            target = "/"
            break
        target = parent
    try:
        total, used, _ = shutil.disk_usage(target or "/")
    except OSError:
        return
    if total > 0 and (used / total) * 100.0 >= settings.DISK_BLOCK_THRESHOLD_PERCENT:
        raise HTTPException(
            status_code=507,
            detail="Server storage is nearly full. Uploads are temporarily disabled.",
        )


async def save_upload_file(upload_file: UploadFile, category: str = "jobs", allowed_extensions=None) -> str:
    base_uploads = os.path.join(os.environ.get("TEST_STORAGE_PATH", "/app/storage"), "uploads")
    ensure_disk_space(base_uploads)
    category_path = os.path.join(base_uploads, category)
    if not os.path.exists(category_path):
        os.makedirs(category_path, exist_ok=True)

    filename = upload_file.filename or "unknown.txt"
    ext = os.path.splitext(filename)[1].lower()
    # Cada rota informa os formatos que realmente consegue ler
    if ext not in (allowed_extensions or ALLOWED_EXTENSIONS):
        raise ValueError(f"File extension not allowed: {ext}")

    content_type = upload_file.content_type
    if not content_type or (content_type not in ALLOWED_MIME_TYPES and not content_type.startswith("text/")):
        raise ValueError(f"MIME type not allowed: {content_type}")

    unique_filename = f"{uuid.uuid4()}{ext}"
    file_path = os.path.join(category_path, unique_filename)

    total_size = 0
    try:
        async with aiofiles.open(file_path, "wb") as out_file:
            while content := await upload_file.read(1024 * 1024):
                total_size += len(content)
                if total_size > MAX_FILE_SIZE:
                    raise ValueError("File exceeds the 10MB maximum limit")
                await out_file.write(content)
    except BaseException:
        # Falha no meio da copia nao deixa arquivo parcial
        if os.path.exists(file_path):
            os.remove(file_path)
        raise

    return file_path
