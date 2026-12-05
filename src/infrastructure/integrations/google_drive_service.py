"""
PRIMA Google Drive Plugin Service
- Stores Google Drive OAuth Client ID & plugin configuration inside SettingsModel
- Securely downloads/exports Google Drive files via:
  1) Google Drive API v3 using a browser-acquired OAuth Bearer access token
  2) Public / shared Google Drive / Docs / Sheets / Slides URLs (zero-setup fallback)
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Dict, Optional, Tuple

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.infrastructure.config.settings import settings
from src.infrastructure.models.settings_model import SettingsModel
from src.infrastructure.storage.attachments_helper import infer_mime_type

logger = logging.getLogger(__name__)

_GDRIVE_STORAGE_KEY = "__google_drive_plugin_config__"
_REQUEST_TIMEOUT_SECONDS = 30.0

_GOOGLE_WORKSPACE_EXPORTS: Dict[str, Tuple[str, str]] = {
    "application/vnd.google-apps.document": (
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        ".docx",
    ),
    "application/vnd.google-apps.spreadsheet": (
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        ".xlsx",
    ),
    "application/vnd.google-apps.presentation": ("application/pdf", ".pdf"),
    "application/vnd.google-apps.drawing": ("image/png", ".png"),
}

_ALLOWED_GOOGLE_HOSTS = {
    "drive.google.com",
    "docs.google.com",
    "www.googleapis.com",
    "drive.usercontent.google.com",
}


def extract_drive_file_id_and_kind(raw_url_or_id: str) -> Tuple[str, str]:
    """
    Extracts Google Drive file ID and resource kind ('doc' | 'sheet' | 'slide' | 'file')
    from any standard Google Drive / Docs / Sheets / Slides URL or raw file ID.
    Rejects non-Google URLs to prevent SSRF.
    """
    val = (raw_url_or_id or "").strip()
    if not val:
        raise ValueError("URL atau ID file Google Drive wajib diisi.")

    if re.fullmatch(r"[A-Za-z0-9_-]{10,120}", val):
        return val, "file"

    parsed = urllib.parse.urlparse(val)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError("Format tautan Google Drive tidak valid.")

    host = parsed.hostname.lower()
    if host not in _ALLOWED_GOOGLE_HOSTS:
        raise ValueError(
            "Hanya tautan resmi Google Drive / Google Docs / Google Sheets (drive.google.com / docs.google.com) yang diizinkan."
        )

    path = parsed.path or ""
    kind = "file"
    if host == "docs.google.com":
        if "/document/" in path:
            kind = "doc"
        elif "/spreadsheets/" in path:
            kind = "sheet"
        elif "/presentation/" in path:
            kind = "slide"

    for pattern in (r"/d/([A-Za-z0-9_-]{10,})", r"/folders/([A-Za-z0-9_-]{10,})"):
        m = re.search(pattern, path)
        if m:
            if "/folders/" in pattern and "/folders/" in path:
                raise ValueError(
                    "Tautan mengarah ke folder Google Drive, bukan berkas spesifik. Pilih berkas langsung di Drive Picker atau tempel tautan berkas."
                )
            return m.group(1), kind

    qs = urllib.parse.parse_qs(parsed.query)
    if "id" in qs and qs["id"]:
        return qs["id"][0], kind

    raise ValueError("Tidak dapat menemukan ID berkas dari tautan Google Drive tersebut.")


def _parse_content_disposition_filename(header_val: Optional[str]) -> Optional[str]:
    if not header_val:
        return None
    m_star = re.search(r"filename\*\s*=\s*UTF-8''([^;]+)", header_val, re.IGNORECASE)
    if m_star:
        return urllib.parse.unquote(m_star.group(1)).strip('"\' ')
    m_plain = re.search(r'filename\s*=\s*"?([^";]+)"?', header_val, re.IGNORECASE)
    if m_plain:
        return m_plain.group(1).strip('"\' ')
    return None


def _ensure_extension(filename: str, required_ext: str) -> str:
    if not required_ext:
        return filename
    if filename.lower().endswith(required_ext.lower()):
        return filename
    return f"{filename}{required_ext}"


def _download_sync(url: str, headers: Optional[Dict[str, str]] = None, max_bytes: int = 26214400) -> Tuple[bytes, Dict[str, str], str]:
    req = urllib.request.Request(url=url, headers=headers or {}, method="GET")
    with urllib.request.urlopen(req, timeout=_REQUEST_TIMEOUT_SECONDS) as resp:
        data = resp.read(max_bytes + 1)
        if len(data) > max_bytes:
            raise ValueError(
                f"Ukuran berkas Google Drive melebihi batas maksimal {settings.max_upload_mb} MB."
            )
        resp_headers = {k.lower(): v for k, v in resp.headers.items()}
        return data, resp_headers, resp.geturl()


def _json_get_sync(url: str, headers: Dict[str, str]) -> Dict[str, Any]:
    req = urllib.request.Request(url=url, headers=headers, method="GET")
    with urllib.request.urlopen(req, timeout=15.0) as resp:
        return json.loads(resp.read(1024 * 1024).decode("utf-8", errors="replace"))


class GoogleDriveService:
    """Manages Google Drive plugin settings & file fetching."""

    def __init__(self) -> None:
        self.enabled: bool = True
        self.oauth_client_id: str = ""
        self.api_key: str = ""
        self.default_folder_id: str = ""

    def _serialize(self) -> Dict[str, Any]:
        return {
            "enabled": self.enabled,
            "oauth_client_id": self.oauth_client_id,
            "api_key": self.api_key,
            "default_folder_id": self.default_folder_id,
        }

    def _apply_raw(self, raw: Optional[Dict[str, Any]]) -> None:
        if not isinstance(raw, dict):
            return
        self.enabled = bool(raw.get("enabled", True))
        self.oauth_client_id = str(raw.get("oauth_client_id") or "").strip()
        self.api_key = str(raw.get("api_key") or "").strip()
        self.default_folder_id = str(raw.get("default_folder_id") or "").strip()

    async def load_from_db(self, db: AsyncSession) -> Dict[str, Any]:
        res = await db.execute(select(SettingsModel).where(SettingsModel.id == "1"))
        st = res.scalar_one_or_none()
        if st and isinstance(st.department_reviewers, dict):
            raw = st.department_reviewers.get(_GDRIVE_STORAGE_KEY)
            if isinstance(raw, str) and raw.strip():
                try:
                    self._apply_raw(json.loads(raw))
                except Exception as exc:
                    logger.warning("Failed parsing stored Google Drive config: %s", exc)
            elif isinstance(raw, dict):
                self._apply_raw(raw)
        return self.get_public_config()

    async def save_to_db(self, db: AsyncSession, payload: Dict[str, Any]) -> Dict[str, Any]:
        self._apply_raw(payload)
        res = await db.execute(select(SettingsModel).where(SettingsModel.id == "1"))
        st = res.scalar_one_or_none()
        if not st:
            st = SettingsModel(id="1", department_reviewers={})
            db.add(st)
        rev = dict(st.department_reviewers or {})
        rev[_GDRIVE_STORAGE_KEY] = json.dumps(self._serialize())
        st.department_reviewers = rev
        await db.commit()
        return self.get_public_config()

    def get_public_config(self) -> Dict[str, Any]:
        return {
            "enabled": self.enabled,
            "oauth_client_id": self.oauth_client_id,
            "has_oauth_client": bool(self.oauth_client_id),
            "has_api_key": bool(self.api_key),
            "api_key_masked": (
                f"{self.api_key[:6]}••••{self.api_key[-4:]}"
                if len(self.api_key) > 10
                else ("••••" if self.api_key else "")
            ),
            "default_folder_id": self.default_folder_id,
        }

    async def download_with_oauth(
        self,
        *,
        file_id: str,
        access_token: str,
        preferred_name: Optional[str] = None,
        preferred_mime: Optional[str] = None,
    ) -> Tuple[bytes, str, str]:
        """
        Fetches a Drive file (or exports Workspace Docs/Sheets/Slides) using the user's OAuth token.
        Returns (bytes, mime_type, filename).
        """
        clean_id, _ = extract_drive_file_id_and_kind(file_id)
        if not access_token or not access_token.strip():
            raise ValueError("Access token Google Drive diperlukan.")

        auth_headers = {"Authorization": f"Bearer {access_token.strip()}"}
        max_bytes = settings.max_upload_mb * 1024 * 1024

        try:
            meta = await asyncio.to_thread(
                _json_get_sync,
                f"https://www.googleapis.com/drive/v3/files/{urllib.parse.quote(clean_id)}?fields=id,name,mimeType,size&supportsAllDrives=true",
                auth_headers,
            )
        except urllib.error.HTTPError as exc:
            if exc.code in (401, 403):
                raise ValueError("Sesi login Google Drive kedaluwarsa atau tidak memiliki izin akses ke berkas ini.") from exc
            if exc.code == 404:
                raise ValueError("Berkas tidak ditemukan di Google Drive.") from exc
            raise ValueError(f"Gagal membaca metadata Google Drive (HTTP {exc.code}).") from exc

        orig_name = str(meta.get("name") or preferred_name or f"gdrive_{clean_id}").strip()
        drive_mime = str(meta.get("mimeType") or preferred_mime or "").strip()

        if drive_mime == "application/vnd.google-apps.folder":
            raise ValueError("Folder Google Drive tidak dapat diunggah sebagai file. Buka folder lalu pilih file di dalamnya.")

        if drive_mime in _GOOGLE_WORKSPACE_EXPORTS:
            export_mime, ext = _GOOGLE_WORKSPACE_EXPORTS[drive_mime]
            dl_url = (
                f"https://www.googleapis.com/drive/v3/files/{urllib.parse.quote(clean_id)}/export"
                f"?mimeType={urllib.parse.quote(export_mime)}"
            )
            file_bytes, _, _ = await asyncio.to_thread(_download_sync, dl_url, auth_headers, max_bytes)
            final_name = _ensure_extension(orig_name, ext)
            return file_bytes, export_mime, final_name

        dl_url = (
            f"https://www.googleapis.com/drive/v3/files/{urllib.parse.quote(clean_id)}"
            "?alt=media&supportsAllDrives=true"
        )
        file_bytes, resp_headers, _ = await asyncio.to_thread(_download_sync, dl_url, auth_headers, max_bytes)
        final_mime = infer_mime_type(
            orig_name,
            drive_mime or resp_headers.get("content-type"),
        )
        return file_bytes, final_mime, orig_name

    async def download_from_share_link(self, url: str) -> Tuple[bytes, str, str]:
        """
        Downloads a publicly shared Google Drive / Docs / Sheets / Slides file from its URL.
        """
        file_id, kind = extract_drive_file_id_and_kind(url)
        max_bytes = settings.max_upload_mb * 1024 * 1024
        headers = {"User-Agent": "Mozilla/5.0 PRIMA-Drive-Importer/1.0"}

        if kind == "doc":
            dl_url = f"https://docs.google.com/document/d/{file_id}/export?format=docx"
            fallback_ext = ".docx"
            fallback_mime = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
        elif kind == "sheet":
            dl_url = f"https://docs.google.com/spreadsheets/d/{file_id}/export?format=xlsx"
            fallback_ext = ".xlsx"
            fallback_mime = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        elif kind == "slide":
            dl_url = f"https://docs.google.com/presentation/d/{file_id}/export/pdf"
            fallback_ext = ".pdf"
            fallback_mime = "application/pdf"
        else:
            dl_url = f"https://drive.usercontent.google.com/download?id={file_id}&export=download&confirm=t"
            fallback_ext = ""
            fallback_mime = "application/octet-stream"

        try:
            data, resp_headers, _ = await asyncio.to_thread(_download_sync, dl_url, headers, max_bytes)
        except urllib.error.HTTPError as exc:
            if exc.code in (401, 403):
                raise ValueError(
                    "Berkas Google Drive belum dibagikan untuk publik (Anyone with the link). Ubah akses link atau gunakan login Google Drive."
                ) from exc
            if exc.code == 404:
                raise ValueError("Tautan berkas Google Drive tidak ditemukan.") from exc
            raise ValueError(f"Gagal mengunduh dari Google Drive (HTTP {exc.code}).") from exc

        ctype = (resp_headers.get("content-type") or "").split(";")[0].strip().lower()
        # Detect HTML sign-in / permission gate returned by Drive
        if ctype == "text/html":
            snippet = data[:4000].decode("utf-8", errors="ignore").lower()
            if "accounts.google.com" in snippet or "servicelogin" in snippet or "accessdenied" in snippet or "request access" in snippet:
                raise ValueError(
                    "Berkas Google Drive bersifat privat. Ubah akses link menjadi 'Siapa saja yang memiliki link' (Anyone with link), atau hubungkan akun Google Drive di tombol Login."
                )
            # Some Drive virus-scan warning pages ask for confirm parameter on uc URL
            m_uuid = re.search(r'name="uuid"\s+value="([^"]+)"', snippet)
            if m_uuid and kind == "file":
                retry_url = (
                    f"https://drive.usercontent.google.com/download?id={file_id}&export=download&confirm=t&uuid={urllib.parse.quote(m_uuid.group(1))}"
                )
                data, resp_headers, _ = await asyncio.to_thread(_download_sync, retry_url, headers, max_bytes)
                ctype = (resp_headers.get("content-type") or "").split(";")[0].strip().lower()

        if ctype == "text/html":
            raise ValueError(
                "Berkas tidak dapat diunduh langsung dari tautan tersebut. Pastikan link mengarah ke berkas (bukan halaman privat) atau gunakan Login Google Drive."
            )

        cd_name = _parse_content_disposition_filename(resp_headers.get("content-disposition"))
        filename = cd_name or f"gdrive_{file_id}{fallback_ext or '.pdf'}"
        if fallback_ext:
            filename = _ensure_extension(filename, fallback_ext)
        resolved_mime = infer_mime_type(filename, ctype or fallback_mime)
        return data, resolved_mime, filename


google_drive_service = GoogleDriveService()
