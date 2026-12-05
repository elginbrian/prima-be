"""
Shared helper utilities for multi-file attachments across Documents, Validations, Guarantees, and AI Chat.
"""
from __future__ import annotations

import io
import mimetypes
import uuid
from typing import Any, Dict, List, Optional, Tuple
from pydantic import BaseModel

from src.infrastructure.config.settings import settings
from src.infrastructure.storage.s3_service import s3_service
from src.domain.exceptions import ValidationException

MAX_FILES_PER_ENTITY = 10
MAX_FILES_CHAT = 5


class AttachmentMetaDto(BaseModel):
    id: str
    file_name: str
    file_url: str
    file_url_signed: Optional[str] = None
    mime_type: Optional[str] = None
    size_bytes: Optional[int] = None
    source: str = "local"  # "local" | "google_drive"
    drive_file_id: Optional[str] = None


def infer_mime_type(filename: str, provided_mime: Optional[str] = None) -> str:
    clean_mime = (provided_mime or "").strip().lower()
    if clean_mime and clean_mime != "application/octet-stream":
        if clean_mime == "image/jpg":
            return "image/jpeg"
        return clean_mime
    guessed, _ = mimetypes.guess_type(filename or "")
    if guessed:
        return guessed
    ext = (filename or "").rsplit(".", 1)[-1].lower() if "." in (filename or "") else ""
    ext_map = {
        "pdf": "application/pdf",
        "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        "doc": "application/msword",
        "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        "xls": "application/vnd.ms-excel",
        "csv": "text/csv",
        "txt": "text/plain",
        "png": "image/png",
        "jpg": "image/jpeg",
        "jpeg": "image/jpeg",
        "webp": "image/webp",
    }
    return ext_map.get(ext, "application/octet-stream")


def upload_multiple_files_to_storage(
    files_data: List[Tuple[bytes, str, str]],
    prefix: str,
    *,
    max_files: int = MAX_FILES_PER_ENTITY,
    source: str = "local",
) -> List[Dict[str, Any]]:
    """
    Validates file count/size and persists up to `max_files` uploaded files into S3/local storage.
    Returns normalized JSON-serializable attachment metadata dictionaries.
    """
    if not files_data:
        raise ValidationException("Minimal 1 berkas harus diunggah.")
    if len(files_data) > max_files:
        raise ValidationException(f"Maksimal {max_files} berkas dapat diunggah sekaligus.")

    max_bytes = settings.max_upload_mb * 1024 * 1024
    uploaded_meta: List[Dict[str, Any]] = []

    for idx, (content, mime_type, filename) in enumerate(files_data):
        if not content:
            raise ValidationException(f"Berkas '{filename}' kosong.")
        if len(content) > max_bytes:
            raise ValidationException(
                f"Ukuran berkas '{filename}' melebihi batas {settings.max_upload_mb} MB."
            )
        safe_name = (filename or f"berkas_{idx + 1}.pdf").strip()
        resolved_mime = infer_mime_type(safe_name, mime_type)
        unique_key = f"{prefix.rstrip('/')}/{uuid.uuid4().hex[:8]}_{safe_name}"
        try:
            saved_key = s3_service.upload_file(
                io.BytesIO(content), unique_key, content_type=resolved_mime
            )
        except Exception:
            saved_key = f"/uploads/{unique_key}"

        uploaded_meta.append(
            {
                "id": f"ATT-{uuid.uuid4().hex[:8].upper()}",
                "file_name": safe_name,
                "file_url": saved_key,
                "mime_type": resolved_mime,
                "size_bytes": len(content),
                "source": source,
                "drive_file_id": None,
            }
        )

    return uploaded_meta


def hydrate_attachments(
    raw_attachments: Optional[List[Dict[str, Any]]],
    *,
    fallback_file_url: Optional[str] = None,
    fallback_file_name: Optional[str] = None,
    fallback_mime_type: Optional[str] = None,
    expiration: int = 1800,
) -> List[Dict[str, Any]]:
    """
    Returns attachments list populated with fresh presigned URLs.
    Falls back cleanly to legacy single `file_url` rows so existing data always renders seamlessly.
    """
    items: List[Dict[str, Any]] = []
    if isinstance(raw_attachments, list):
        for idx, raw in enumerate(raw_attachments):
            if not isinstance(raw, dict):
                continue
            f_url = raw.get("file_url")
            if not f_url:
                continue
            f_name = raw.get("file_name") or fallback_file_name or f"Berkas {idx + 1}"
            signed = (
                f_url
                if str(f_url).startswith(("http://", "https://"))
                else (
                    s3_service.generate_presigned_url(
                        f_url, expiration=expiration, inline_filename=f_name
                    )
                    or f_url
                )
            )
            items.append(
                {
                    "id": str(raw.get("id") or f"ATT-{idx + 1}"),
                    "file_name": f_name,
                    "file_url": f_url,
                    "file_url_signed": signed,
                    "mime_type": raw.get("mime_type") or infer_mime_type(f_name),
                    "size_bytes": raw.get("size_bytes"),
                    "source": raw.get("source") or "local",
                    "drive_file_id": raw.get("drive_file_id"),
                }
            )

    if not items and fallback_file_url:
        f_name = fallback_file_name or fallback_file_url.split("/")[-1] or "Dokumen"
        signed = (
            fallback_file_url
            if str(fallback_file_url).startswith(("http://", "https://"))
            else (
                s3_service.generate_presigned_url(
                    fallback_file_url, expiration=expiration, inline_filename=f_name
                )
                or fallback_file_url
            )
        )
        items.append(
            {
                "id": "ATT-PRIMARY",
                "file_name": f_name,
                "file_url": fallback_file_url,
                "file_url_signed": signed,
                "mime_type": fallback_mime_type or infer_mime_type(f_name),
                "size_bytes": None,
                "source": "local",
                "drive_file_id": None,
            }
        )

    return items


def read_attachments_bytes(
    raw_attachments: Optional[List[Dict[str, Any]]],
    *,
    fallback_file_url: Optional[str] = None,
    fallback_file_name: Optional[str] = None,
    fallback_mime_type: Optional[str] = None,
) -> List[Tuple[bytes, str, str]]:
    """
    Loads file bytes for all stored attachments (or falls back to single legacy file_url).
    Returns List[(bytes, mime_type, filename)].
    """
    hydrated = hydrate_attachments(
        raw_attachments,
        fallback_file_url=fallback_file_url,
        fallback_file_name=fallback_file_name,
        fallback_mime_type=fallback_mime_type,
    )
    loaded: List[Tuple[bytes, str, str]] = []
    for item in hydrated:
        file_bytes = s3_service.read_file_bytes(item.get("file_url"))
        if file_bytes:
            fname = item.get("file_name") or "dokumen.pdf"
            mime = item.get("mime_type") or infer_mime_type(fname)
            loaded.append((file_bytes, mime, fname))
    return loaded


async def read_upload_files_list(
    *,
    files: Optional[List[Any]] = None,
    file: Optional[Any] = None,
    max_files: int = MAX_FILES_PER_ENTITY,
    required: bool = True,
) -> List[Tuple[bytes, str, str]]:
    """
    Collects bytes/mime/filename tuples from FastAPI `files` and/or legacy `file` upload parameters.
    Enforces max_files and per-file size limit consistently across all endpoints.
    """
    raw_uploads: List[Any] = []
    if files:
        raw_uploads.extend([f for f in files if f is not None and getattr(f, "filename", None)])
    if file is not None and getattr(file, "filename", None):
        raw_uploads.append(file)

    if not raw_uploads:
        if required:
            raise ValidationException("Minimal 1 berkas harus diunggah.")
        return []

    if len(raw_uploads) > max_files:
        raise ValidationException(
            f"Maksimal {max_files} berkas dapat diunggah sekaligus dalam satu proses."
        )

    max_bytes = settings.max_upload_mb * 1024 * 1024
    collected: List[Tuple[bytes, str, str]] = []
    for idx, up in enumerate(raw_uploads):
        fname = (getattr(up, "filename", None) or f"berkas_{idx + 1}.pdf").strip()
        content = await up.read(max_bytes + 1)
        if len(content) > max_bytes:
            raise ValidationException(
                f"Ukuran berkas '{fname}' melebihi batas {settings.max_upload_mb} MB."
            )
        if not content:
            raise ValidationException(f"Berkas '{fname}' kosong.")
        resolved_mime = infer_mime_type(fname, getattr(up, "content_type", None))
        collected.append((content, resolved_mime, fname))

    return collected

