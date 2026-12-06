"""
PRIMA Google Drive Plugin Service
- Stores Google Drive OAuth Client ID & plugin configuration inside SettingsModel
- Securely downloads/exports Google Drive files via:
  1) Google Drive API v3 using a browser-acquired OAuth Bearer access token
  2) Public / shared Google Drive / Docs / Sheets / Slides URLs (zero-setup fallback)
"""
from __future__ import annotations

import asyncio
import html.parser
import json
import logging
import re
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Dict, List, Optional, Tuple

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
    Extracts Google Drive file/folder ID and resource kind
    ('doc' | 'sheet' | 'slide' | 'folder' | 'file')
    from any standard Google Drive / Docs / Sheets / Slides URL or raw ID.
    Rejects non-Google URLs to prevent SSRF.
    """
    val = (raw_url_or_id or "").strip()
    if not val:
        raise ValueError("URL atau ID file/folder Google Drive wajib diisi.")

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
    elif "/folders/" in path:
        kind = "folder"

    for pattern in (r"/folders/([A-Za-z0-9_-]{10,})", r"/d/([A-Za-z0-9_-]{10,})"):
        m = re.search(pattern, path)
        if m:
            if pattern.startswith(r"/folders/"):
                return m.group(1), "folder"
            return m.group(1), kind

    qs = urllib.parse.parse_qs(parsed.query)
    if "id" in qs and qs["id"]:
        return qs["id"][0], kind

    raise ValueError("Tidak dapat menemukan ID berkas atau folder dari tautan Google Drive tersebut.")


_FOLDER_MIME = "application/vnd.google-apps.folder"
_SHORTCUT_MIME = "application/vnd.google-apps.shortcut"
_UNSUPPORTED_WORKSPACE_MIMES = {
    "application/vnd.google-apps.form",
    "application/vnd.google-apps.site",
    "application/vnd.google-apps.map",
    "application/vnd.google-apps.fusiontable",
    "application/vnd.google-apps.script",
}


class _EmbeddedFolderHtmlParser(html.parser.HTMLParser):
    """Parses Google Drive embeddedfolderview#list HTML cleanly using Python stdlib."""

    def __init__(self) -> None:
        super().__init__()
        self.in_title = False
        self.title_parts: List[str] = []
        self.entries: List[Dict[str, str]] = []
        self._current_entry: Optional[Dict[str, str]] = None
        self._entry_div_depth = 0
        self._capture_entry_title = False
        self._entry_title_parts: List[str] = []

    def _commit_entry(self) -> None:
        if self._current_entry is not None and self._current_entry.get("href"):
            self.entries.append(self._current_entry)
        self._current_entry = None
        self._entry_div_depth = 0
        self._capture_entry_title = False
        self._entry_title_parts = []

    def handle_starttag(self, tag: str, attrs: List[Tuple[str, Optional[str]]]) -> None:
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        cls_tokens = attr_map.get("class", "").split()
        if tag == "title":
            self.in_title = True
        elif tag == "div" and "flip-entry" in cls_tokens:
            if self._current_entry is not None:
                self._commit_entry()
            self._current_entry = {"href": "", "title": ""}
            self._entry_div_depth = 1
        elif self._current_entry is not None and tag == "div":
            self._entry_div_depth += 1
            if "flip-entry-title" in cls_tokens:
                self._capture_entry_title = True
                self._entry_title_parts = []
        elif self._current_entry is not None and tag == "a" and not self._current_entry["href"]:
            self._current_entry["href"] = attr_map.get("href", "")

    def handle_endtag(self, tag: str) -> None:
        if tag == "title":
            self.in_title = False
        elif tag == "div" and self._current_entry is not None:
            if self._capture_entry_title:
                self._capture_entry_title = False
                self._current_entry["title"] = "".join(self._entry_title_parts).strip()
            self._entry_div_depth -= 1
            if self._entry_div_depth <= 0:
                self._commit_entry()

    def handle_data(self, data: str) -> None:
        if self.in_title:
            self.title_parts.append(data)
        elif self._capture_entry_title:
            self._entry_title_parts.append(data)


def _share_url_from_id_and_mime(item_id: str, mime_type: str) -> str:
    if mime_type == "application/vnd.google-apps.document":
        return f"https://docs.google.com/document/d/{item_id}/edit"
    if mime_type == "application/vnd.google-apps.spreadsheet":
        return f"https://docs.google.com/spreadsheets/d/{item_id}/edit"
    if mime_type == "application/vnd.google-apps.presentation":
        return f"https://docs.google.com/presentation/d/{item_id}/edit"
    if mime_type == _FOLDER_MIME:
        return f"https://drive.google.com/drive/folders/{item_id}"
    return f"https://drive.google.com/file/d/{item_id}/view"


def _mime_from_kind(kind: str, filename: str) -> str:
    if kind == "doc":
        return "application/vnd.google-apps.document"
    if kind == "sheet":
        return "application/vnd.google-apps.spreadsheet"
    if kind == "slide":
        return "application/vnd.google-apps.presentation"
    if kind == "folder":
        return _FOLDER_MIME
    return infer_mime_type(filename, None)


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
        clean_id, kind = extract_drive_file_id_and_kind(file_id)
        if kind == "folder":
            raise ValueError("Tautan mengarah ke folder Google Drive. Gunakan pemindaian isi folder untuk mengimpor berkas di dalamnya.")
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

    async def download_from_share_link(
        self,
        url: str,
        preferred_name: Optional[str] = None,
    ) -> Tuple[bytes, str, str]:
        """
        Downloads a publicly shared Google Drive / Docs / Sheets / Slides file from its URL.
        """
        file_id, kind = extract_drive_file_id_and_kind(url)
        if kind == "folder":
            raise ValueError(
                "Tautan mengarah ke folder Google Drive. Gunakan pemindaian folder di Google Drive Picker untuk memilih & mengimpor file di dalamnya."
            )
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
        filename = cd_name or (preferred_name or "").strip() or f"gdrive_{file_id}{fallback_ext or '.pdf'}"
        if fallback_ext:
            filename = _ensure_extension(filename, fallback_ext)
        resolved_mime = infer_mime_type(filename, ctype or fallback_mime)
        return data, resolved_mime, filename

    async def inspect_folder(
        self,
        *,
        url_or_id: str,
        access_token: Optional[str] = None,
        include_subfolders: bool = True,
        max_depth: int = 2,
        max_files: int = 60,
    ) -> Dict[str, Any]:
        """
        Lists downloadable files inside a Google Drive folder using:
          1) OAuth access token (private or shared drives)
          2) Configured server Google API Key (public folders)
          3) Public embeddedfolderview fallback (zero-setup public folders)
        """
        folder_id, kind = extract_drive_file_id_and_kind(url_or_id)
        raw_trim = (url_or_id or "").strip()
        if "http" in raw_trim.lower() and kind != "folder":
            raise ValueError("Tautan yang dimasukkan mengarah ke berkas tunggal, bukan folder Google Drive.")

        bounded_depth = max(0, min(int(max_depth), 3)) if include_subfolders else 0
        bounded_max_files = max(1, min(int(max_files), 100))

        token_clean = (access_token or "").strip()
        if token_clean:
            return await self._inspect_folder_via_drive_api(
                folder_id=folder_id,
                auth_headers={"Authorization": f"Bearer {token_clean}"},
                api_key=None,
                source_label="oauth",
                max_depth=bounded_depth,
                max_files=bounded_max_files,
            )

        if self.api_key:
            try:
                return await self._inspect_folder_via_drive_api(
                    folder_id=folder_id,
                    auth_headers={},
                    api_key=self.api_key,
                    source_label="api_key",
                    max_depth=bounded_depth,
                    max_files=bounded_max_files,
                )
            except ValueError as api_err:
                # If API key has restrictions or quota issue on public links, try embedded view before failing
                logger.warning("Drive API key folder inspect failed (%s), trying public embed fallback", api_err)
                try:
                    return await self._inspect_folder_via_public_embed(
                        folder_id=folder_id,
                        max_depth=bounded_depth,
                        max_files=bounded_max_files,
                    )
                except ValueError:
                    raise api_err

        return await self._inspect_folder_via_public_embed(
            folder_id=folder_id,
            max_depth=bounded_depth,
            max_files=bounded_max_files,
        )

    async def _inspect_folder_via_drive_api(
        self,
        *,
        folder_id: str,
        auth_headers: Dict[str, str],
        api_key: Optional[str],
        source_label: str,
        max_depth: int,
        max_files: int,
    ) -> Dict[str, Any]:
        key_param = f"&key={urllib.parse.quote(api_key)}" if api_key else ""
        try:
            root_meta = await asyncio.to_thread(
                _json_get_sync,
                f"https://www.googleapis.com/drive/v3/files/{urllib.parse.quote(folder_id)}?fields=id,name,mimeType&supportsAllDrives=true{key_param}",
                auth_headers,
            )
        except urllib.error.HTTPError as exc:
            if exc.code in (401, 403):
                raise ValueError(
                    "Folder Google Drive bersifat privat atau izin akses tidak mencukupi. Pastikan folder dibagikan atau login dengan akun Google yang memiliki akses."
                ) from exc
            if exc.code == 404:
                raise ValueError("Folder Google Drive tidak ditemukan.") from exc
            raise ValueError(f"Gagal membaca metadata folder Google Drive (HTTP {exc.code}).") from exc

        root_name = str(root_meta.get("name") or f"Folder {folder_id[:8]}").strip()
        if root_meta.get("mimeType") and root_meta.get("mimeType") != _FOLDER_MIME:
            raise ValueError("ID tersebut bukan merupakan folder Google Drive.")

        collected_files: List[Dict[str, Any]] = []
        subfolders_scanned = 0
        seen_ids = {folder_id}
        queue: List[Tuple[str, str, int]] = [(folder_id, "", 0)]

        while queue and len(collected_files) < max_files:
            cur_id, cur_path, depth = queue.pop(0)
            page_token: Optional[str] = None
            while len(collected_files) < max_files:
                q_expr = f"'{cur_id}' in parents and trashed = false"
                params = {
                    "q": q_expr,
                    "fields": "nextPageToken,files(id,name,mimeType,size,modifiedTime,shortcutDetails)",
                    "orderBy": "folder,name",
                    "pageSize": "100",
                    "supportsAllDrives": "true",
                    "includeItemsFromAllDrives": "true",
                }
                if api_key:
                    params["key"] = api_key
                if page_token:
                    params["pageToken"] = page_token

                list_url = f"https://www.googleapis.com/drive/v3/files?{urllib.parse.urlencode(params)}"
                try:
                    data = await asyncio.to_thread(_json_get_sync, list_url, auth_headers)
                except urllib.error.HTTPError as exc:
                    if cur_id == folder_id:
                        raise ValueError(f"Gagal memuat daftar isi folder Google Drive (HTTP {exc.code}).") from exc
                    break

                for entry in data.get("files") or []:
                    eid = str(entry.get("id") or "").strip()
                    ename = str(entry.get("name") or "").strip()
                    emime = str(entry.get("mimeType") or "").strip()
                    if not eid or eid in seen_ids:
                        continue

                    if emime == _SHORTCUT_MIME:
                        sc = entry.get("shortcutDetails") or {}
                        eid = str(sc.get("targetId") or "").strip()
                        emime = str(sc.get("targetMimeType") or emime).strip()
                        if not eid or eid in seen_ids:
                            continue

                    seen_ids.add(eid)
                    if emime == _FOLDER_MIME:
                        if depth < max_depth and subfolders_scanned < 15:
                            subfolders_scanned += 1
                            next_path = f"{cur_path}/{ename}" if cur_path else ename
                            queue.append((eid, next_path, depth + 1))
                        continue

                    if emime in _UNSUPPORTED_WORKSPACE_MIMES:
                        continue

                    raw_size = entry.get("size")
                    size_int = int(raw_size) if raw_size is not None and str(raw_size).isdigit() else None
                    collected_files.append({
                        "id": eid,
                        "name": ename or f"gdrive_{eid}",
                        "mime_type": emime,
                        "size": size_int,
                        "folder_path": cur_path,
                        "share_url": _share_url_from_id_and_mime(eid, emime),
                        "is_workspace_doc": emime in _GOOGLE_WORKSPACE_EXPORTS,
                    })
                    if len(collected_files) >= max_files:
                        break

                page_token = data.get("nextPageToken")
                if not page_token:
                    break

        return {
            "folder_id": folder_id,
            "folder_name": root_name,
            "source": source_label,
            "total_found": len(collected_files),
            "subfolders_scanned": subfolders_scanned,
            "files": collected_files,
        }

    async def _inspect_folder_via_public_embed(
        self,
        *,
        folder_id: str,
        max_depth: int,
        max_files: int,
    ) -> Dict[str, Any]:
        headers = {"User-Agent": "Mozilla/5.0 PRIMA-Drive-Importer/1.0"}
        collected_files: List[Dict[str, Any]] = []
        seen_ids = {folder_id}
        queue: List[Tuple[str, str, int]] = [(folder_id, "", 0)]
        root_name = f"Folder Google Drive ({folder_id[:8]})"
        subfolders_scanned = 0

        while queue and len(collected_files) < max_files:
            cur_id, cur_path, depth = queue.pop(0)
            embed_url = f"https://drive.google.com/embeddedfolderview?id={urllib.parse.quote(cur_id)}#list"
            try:
                raw_bytes, resp_headers, _ = await asyncio.to_thread(_download_sync, embed_url, headers, 8 * 1024 * 1024)
            except urllib.error.HTTPError as exc:
                if cur_id == folder_id:
                    if exc.code in (401, 403):
                        raise ValueError(
                            "Folder Google Drive bersifat privat. Ubah akses berbagi menjadi 'Siapa saja yang memiliki link' (Anyone with link), atau login Google Drive / atur API Key."
                        ) from exc
                    if exc.code == 404:
                        raise ValueError("Folder Google Drive tidak ditemukan.") from exc
                    raise ValueError(f"Gagal membaca folder Google Drive (HTTP {exc.code}).") from exc
                continue

            html_text = raw_bytes.decode("utf-8", errors="replace")
            lower_snip = html_text[:6000].lower()
            if (
                "accounts.google.com" in lower_snip
                or "servicelogin" in lower_snip
                or "request access" in lower_snip
                or "accessdenied" in lower_snip
            ):
                if cur_id == folder_id:
                    raise ValueError(
                        "Folder Google Drive ini bersifat privat. Ubah akses berbagi menjadi 'Siapa saja yang memiliki link' (Anyone with the link), atau gunakan Login Google Drive."
                    )
                continue

            parser = _EmbeddedFolderHtmlParser()
            parser.feed(html_text)
            parsed_title = "".join(parser.title_parts).strip()
            if cur_id == folder_id and parsed_title and "google drive" not in parsed_title.lower():
                root_name = parsed_title

            for item in parser.entries:
                href = item.get("href") or ""
                title = item.get("title") or ""
                if not href:
                    continue
                try:
                    cid, ckind = extract_drive_file_id_and_kind(href)
                except ValueError:
                    continue
                if cid in seen_ids:
                    continue
                seen_ids.add(cid)

                if ckind == "folder":
                    if depth < max_depth and subfolders_scanned < 12:
                        subfolders_scanned += 1
                        next_path = f"{cur_path}/{title}" if (cur_path and title) else (title or cur_path)
                        queue.append((cid, next_path, depth + 1))
                    continue

                cmime = _mime_from_kind(ckind, title)
                collected_files.append({
                    "id": cid,
                    "name": title or f"gdrive_{cid}",
                    "mime_type": cmime,
                    "size": None,
                    "folder_path": cur_path,
                    "share_url": _share_url_from_id_and_mime(cid, cmime),
                    "is_workspace_doc": cmime in _GOOGLE_WORKSPACE_EXPORTS,
                })
                if len(collected_files) >= max_files:
                    break

        return {
            "folder_id": folder_id,
            "folder_name": root_name,
            "source": "public_embed",
            "total_found": len(collected_files),
            "subfolders_scanned": subfolders_scanned,
            "files": collected_files,
        }


google_drive_service = GoogleDriveService()
