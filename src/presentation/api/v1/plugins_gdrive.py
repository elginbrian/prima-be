"""
PRIMA Google Drive Plugin Router (/api/v1/plugins/google-drive)
Manages Google Drive OAuth config and proxies file downloads / share-link imports into PRIMA.
"""
from __future__ import annotations

import urllib.parse
from typing import Optional
from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import Response
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from src.application.dtos.response_wrapper import success_response
from src.infrastructure.database import get_db
from src.infrastructure.integrations.google_drive_service import google_drive_service
from src.presentation.auth_dependencies import (
    ROLE_MANAGER,
    ROLE_SUPER_ADMIN,
    get_current_user,
    require_roles,
)

router = APIRouter(prefix="/plugins/google-drive", tags=["Plugins - Google Drive"])


class GoogleDriveConfigUpdateDto(BaseModel):
    enabled: bool = Field(default=True)
    oauth_client_id: str = Field(default="", max_length=255)
    api_key: Optional[str] = Field(default=None, max_length=255)
    default_folder_id: str = Field(default="", max_length=150)


class GoogleDriveDownloadOAuthDto(BaseModel):
    file_id: str = Field(..., min_length=1)
    access_token: str = Field(..., min_length=1)
    file_name: Optional[str] = None
    mime_type: Optional[str] = None


class GoogleDriveDownloadLinkDto(BaseModel):
    url: str = Field(..., min_length=1)
    file_name: Optional[str] = None


class GoogleDriveInspectFolderDto(BaseModel):
    url_or_id: str = Field(..., min_length=1)
    access_token: Optional[str] = None
    include_subfolders: bool = Field(default=True)
    max_depth: int = Field(default=2, ge=0, le=3)


def _file_download_response(file_bytes: bytes, mime_type: str, filename: str) -> Response:
    encoded_name = urllib.parse.quote(filename, safe="")
    ascii_fallback = "".join(c if 32 <= ord(c) < 127 and c not in '"\\' else "_" for c in filename) or "gdrive_file"
    return Response(
        content=file_bytes,
        media_type=mime_type or "application/octet-stream",
        headers={
            "Content-Disposition": f"attachment; filename=\"{ascii_fallback}\"; filename*=UTF-8''{encoded_name}",
            "X-PRIMA-File-Name": encoded_name,
            "Access-Control-Expose-Headers": "X-PRIMA-File-Name, Content-Disposition",
        },
    )


@router.get(
    "/config",
    summary="Get Google Drive plugin configuration (OAuth Client ID & status)",
    dependencies=[Depends(get_current_user)],
)
async def get_google_drive_config(db: AsyncSession = Depends(get_db)):
    cfg = await google_drive_service.load_from_db(db)
    return success_response(
        data=cfg,
        message="Konfigurasi plugin Google Drive berhasil dimuat",
    )


@router.put(
    "/config",
    summary="Update Google Drive plugin OAuth Client ID and settings",
    dependencies=[Depends(require_roles(ROLE_SUPER_ADMIN, ROLE_MANAGER))],
)
async def update_google_drive_config(
    payload: GoogleDriveConfigUpdateDto,
    db: AsyncSession = Depends(get_db),
):
    await google_drive_service.load_from_db(db)
    resolved_api_key = google_drive_service.api_key
    if payload.api_key is not None:
        cleaned = payload.api_key.strip()
        if cleaned and "•" not in cleaned and "..." not in cleaned:
            resolved_api_key = cleaned
        elif cleaned == "":
            resolved_api_key = ""

    cfg = await google_drive_service.save_to_db(
        db,
        {
            "enabled": payload.enabled,
            "oauth_client_id": payload.oauth_client_id.strip(),
            "api_key": resolved_api_key,
            "default_folder_id": payload.default_folder_id.strip(),
        },
    )
    return success_response(
        data=cfg,
        message="Konfigurasi Google Drive berhasil disimpan",
    )


@router.post(
    "/download",
    summary="Download/export a Google Drive file using user OAuth access token",
    dependencies=[Depends(get_current_user)],
)
async def download_from_google_drive_oauth(payload: GoogleDriveDownloadOAuthDto):
    try:
        file_bytes, mime_type, filename = await google_drive_service.download_with_oauth(
            file_id=payload.file_id,
            access_token=payload.access_token,
            preferred_name=payload.file_name,
            preferred_mime=payload.mime_type,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    return _file_download_response(file_bytes, mime_type, filename)


@router.post(
    "/fetch-link",
    summary="Download/export a publicly shared Google Drive / Docs / Sheets file from URL",
    dependencies=[Depends(get_current_user)],
)
async def download_from_google_drive_link(payload: GoogleDriveDownloadLinkDto):
    try:
        file_bytes, mime_type, filename = await google_drive_service.download_from_share_link(
            payload.url,
            preferred_name=payload.file_name,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    return _file_download_response(file_bytes, mime_type, filename)


@router.post(
    "/inspect-folder",
    summary="List downloadable files inside a Google Drive folder link (OAuth, API Key, or public embed)",
    dependencies=[Depends(get_current_user)],
)
async def inspect_google_drive_folder(payload: GoogleDriveInspectFolderDto):
    try:
        folder_info = await google_drive_service.inspect_folder(
            url_or_id=payload.url_or_id,
            access_token=payload.access_token,
            include_subfolders=payload.include_subfolders,
            max_depth=payload.max_depth,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    return success_response(
        data=folder_info,
        message=f"Ditemukan {folder_info['total_found']} berkas di folder '{folder_info['folder_name']}'",
    )
