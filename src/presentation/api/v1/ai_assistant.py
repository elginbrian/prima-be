import json
from typing import List, Tuple
from fastapi import APIRouter, Depends, Request, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from src.infrastructure.config.settings import settings
from src.infrastructure.database import get_db
from src.infrastructure.storage.attachments_helper import MAX_FILES_CHAT, infer_mime_type
from src.application.dtos.response_wrapper import success_response
from src.application.dtos.omni_assistant_dto import OmniChatHistoryTurnDto
from src.application.use_cases.omni_assistant_use_case import OmniAssistantUseCase

router = APIRouter(prefix="/ai", tags=["Omni-Search Generative AI"])


@router.post("/omni-assistant", summary="Omni-Search Generative AI Q&A and Action Command Router (Multi-Attachment up to 5 files)")
async def query_omni_assistant(
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """
    Processes natural language questions, commands, and up to 5 optional file attachments
    from the /dashboard/onboarding Omni-Search bar, Diskusi AI page, or Global AI Sidebar.
    Supports both application/json and multipart/form-data.
    """
    content_type = (request.headers.get("content-type") or "").lower()
    query_str = ""
    page_context_str = ""
    ai_tier_str: str | None = None
    custom_model_id_str: str | None = None
    history_turns: List[OmniChatHistoryTurnDto] = []
    attachments_list: List[Tuple[bytes, str, str]] = []

    if "multipart/form-data" in content_type:
        form = await request.form()
        query_str = str(form.get("query") or "").strip()
        page_context_str = str(form.get("page_context") or "").strip()
        ai_tier_raw = form.get("ai_tier")
        ai_tier_str = str(ai_tier_raw).strip() if ai_tier_raw else None
        custom_id_raw = form.get("custom_model_id")
        custom_model_id_str = str(custom_id_raw).strip() if custom_id_raw else None
        raw_history = form.get("history")
        if raw_history and isinstance(raw_history, str):
            try:
                parsed_hist = json.loads(raw_history)
                if isinstance(parsed_hist, list):
                    history_turns = [
                        OmniChatHistoryTurnDto.model_validate(item)
                        for item in parsed_hist
                        if isinstance(item, dict)
                    ]
            except Exception:
                history_turns = []

        raw_uploads = list(form.getlist("files")) + list(form.getlist("file"))
        upload_items = [u for u in raw_uploads if u is not None and hasattr(u, "read") and getattr(u, "filename", None)]
        if len(upload_items) > MAX_FILES_CHAT:
            raise HTTPException(
                status_code=400,
                detail=f"Maksimal {MAX_FILES_CHAT} berkas lampiran per pesan diskusi AI.",
            )
        max_bytes = settings.max_upload_mb * 1024 * 1024
        for idx, up in enumerate(upload_items):
            fname = getattr(up, "filename", None) or f"lampiran_{idx + 1}"
            fbytes = await up.read(max_bytes + 1)  # type: ignore[misc]
            if len(fbytes) > max_bytes:
                raise HTTPException(
                    status_code=400,
                    detail=f"Ukuran berkas '{fname}' melebihi batas {settings.max_upload_mb} MB.",
                )
            if fbytes:
                fmime = infer_mime_type(fname, getattr(up, "content_type", None))
                attachments_list.append((fbytes, fmime, fname))
    else:
        body = await request.json()
        query_str = str(body.get("query") or "").strip()
        page_context_str = str(body.get("page_context") or "").strip()
        ai_tier_raw = body.get("ai_tier")
        ai_tier_str = str(ai_tier_raw).strip() if ai_tier_raw else None
        custom_id_raw = body.get("custom_model_id")
        custom_model_id_str = str(custom_id_raw).strip() if custom_id_raw else None
        raw_history = body.get("history") or []
        if isinstance(raw_history, list):
            history_turns = [
                OmniChatHistoryTurnDto.model_validate(item)
                for item in raw_history
                if isinstance(item, dict)
            ]

    if not query_str and attachments_list:
        names = ", ".join(a[2] for a in attachments_list)
        query_str = f"Tolong analisis dan ringkas isi {len(attachments_list)} berkas lampiran ({names}) ini."

    if len(query_str) < 2:
        raise HTTPException(status_code=422, detail="Pertanyaan atau perintah terlalu pendek.")

    first_att = attachments_list[0] if attachments_list else (None, None, None)
    uc = OmniAssistantUseCase(db)
    result = await uc.execute(
        query=query_str,
        history=history_turns,
        attachment_bytes=first_att[0],
        attachment_mime=first_att[1],
        attachment_filename=first_att[2],
        attachments=attachments_list or None,
        page_context=page_context_str or None,
        ai_tier=ai_tier_str,
        custom_model_id=custom_model_id_str,
    )
    return success_response(
        data=result.model_dump(mode="json"),
        message="Respons AI Omni-Assistant berhasil dibuat",
    )
