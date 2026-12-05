from datetime import datetime, timedelta, timezone
from fastapi import APIRouter, Depends, HTTPException, UploadFile, File, Form
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select
from typing import List, Optional
from uuid import uuid4

from src.infrastructure.database import get_db
from src.infrastructure.integrations import n8n_webhook_service
from src.infrastructure.models.guarantee_model import GuaranteeModel
from src.infrastructure.models.notification_model import NotificationModel
from src.application.dtos.response_wrapper import success_response, error_response
from src.application.dtos.guarantee_dto import (
    GuaranteeCreateDto,
    GuaranteeUpdateDto,
    GuaranteeResponseDto,
    ClaimGuaranteeDto,
    ReleaseGuaranteeDto,
    AmendGuaranteeDto,
)
from src.infrastructure.storage.s3_service import s3_service
from src.infrastructure.storage.attachments_helper import (
    MAX_FILES_PER_ENTITY,
    hydrate_attachments,
    read_upload_files_list,
    upload_multiple_files_to_storage,
)
from src.infrastructure.ai.gemini_service import gemini_service
from src.infrastructure.config import settings
from src.domain.exceptions import ValidationException

from src.infrastructure.models.procurement_model import ProcurementRequestModel

router = APIRouter(prefix="/guarantees", tags=["Guarantees - D2"])

ALLOWED_CONTENT_TYPES = {
    "application/pdf": "pdf",
    "image/jpeg": "jpg",
    "image/jpg": "jpg",
    "image/png": "png",
    "image/webp": "webp",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": "docx",
    "application/msword": "doc",
}


def _serialize_guarantee(g: GuaranteeModel, proc_amount: Optional[float] = None) -> dict:
    """Serializes GuaranteeModel with hydrated attachments, presigned URLs, and 5%/1% threshold checks."""
    hydrated_atts = hydrate_attachments(
        getattr(g, "attachments", None),
        fallback_file_url=g.file_url,
        fallback_file_name=f"Jaminan_{(g.reference_no or g.id).replace('/', '_')}.pdf",
        expiration=1800,
    )
    g_data = GuaranteeResponseDto.model_validate(g).model_dump(mode="json")
    g_data["attachments"] = hydrated_atts
    if g.file_url and not str(g.file_url).startswith(("http://", "https://")):
        url = s3_service.generate_presigned_url(g.file_url, expiration=1800)
        g_data["file_url_signed"] = url if url else g.file_url
    elif g.file_url:
        g_data["file_url_signed"] = g.file_url
    elif hydrated_atts:
        g_data["file_url_signed"] = hydrated_atts[0].get("file_url_signed")

    compliant, min_req, warning = _evaluate_threshold(g.type, g.value, proc_amount)
    g_data["is_threshold_compliant"] = compliant
    g_data["min_required_value"] = min_req
    g_data["threshold_warning"] = warning
    return g_data

def _evaluate_threshold(guarantee_type: str, value: float, procurement_amount: Optional[float]):
    if not procurement_amount or procurement_amount <= 0:
        return True, 0.0, None
    
    g_type = (guarantee_type or "").lower()
    val = value or 0.0
    
    if "pelaksanaan" in g_type or "pemeliharaan" in g_type:
        min_required = round(procurement_amount * 0.05, 2)
        if val < min_required:
            return False, min_required, f"Nilai jaminan (Rp {val:,.0f}) di bawah ambang batas minimal 5% nilai kontrak (Rp {min_required:,.0f})"
        return True, min_required, None
        
    if "penawaran" in g_type:
        min_required = round(procurement_amount * 0.01, 2)
        if val < min_required:
            return False, min_required, f"Nilai jaminan (Rp {val:,.0f}) di bawah ambang batas minimal 1% pagu tender (Rp {min_required:,.0f})"
        return True, min_required, None
        
    return True, 0.0, None

@router.post("/extract")
async def extract_guarantee(
    files: Optional[List[UploadFile]] = File(None),
    file: Optional[UploadFile] = File(None),
    ai_tier: str = Form("cekatan"),
    db: AsyncSession = Depends(get_db),
):
    """Extract data from 1 or more guarantee, contract, or bid letter documents using Gemini AI or Custom AI OCR"""
    try:
        from src.presentation.api.v1.integrations import _load_synced_integration_config
        await _load_synced_integration_config(db)
    except Exception:
        pass

    collected = await read_upload_files_list(files=files, file=file, max_files=MAX_FILES_PER_ENTITY)
    for _, mime_type, fname in collected:
        lower = fname.lower()
        if mime_type not in ALLOWED_CONTENT_TYPES and not lower.endswith((".pdf", ".jpg", ".jpeg", ".png", ".webp", ".docx", ".doc")):
            raise ValidationException(f"Format file '{fname}' tidak didukung. Gunakan PDF, DOCX, JPG, atau PNG.")

    data = await gemini_service.extract_guarantee_data(
        ai_tier=ai_tier,
        files=collected,
    )
    return success_response(data=data, message="Data extracted successfully")


@router.get("")
async def get_guarantees(request_id: Optional[str] = None, db: AsyncSession = Depends(get_db)):
    """Get all guarantees (Modul D2 - Monitoring Jaminan). Optionally filter by request_id."""
    query = select(GuaranteeModel)
    if request_id:
        query = query.where(GuaranteeModel.request_id == request_id)
        
    result = await db.execute(query)
    guarantees = result.scalars().all()
    
    req_ids = list({g.request_id for g in guarantees if g.request_id})
    req_amounts = {}
    if req_ids:
        req_res = await db.execute(
            select(ProcurementRequestModel.id, ProcurementRequestModel.amount).where(
                ProcurementRequestModel.id.in_(req_ids)
            )
        )
        for r_id, r_amt in req_res.all():
            req_amounts[r_id] = r_amt

    data = [_serialize_guarantee(g, req_amounts.get(g.request_id)) for g in guarantees]
    return success_response(data=data, message="Guarantees fetched")


@router.post("/evaluate-expiry", summary="Evaluate guarantee expiration dates and emit n8n alerts")
async def evaluate_guarantee_expiry(
    days_ahead: int = 14,
    db: AsyncSession = Depends(get_db),
):
    """Checks active guarantees expiring within `days_ahead` days and emits guarantee.expiring_soon webhooks."""
    now = datetime.now(timezone.utc)
    today = now.date()
    cutoff = today + timedelta(days=max(1, min(days_ahead, 180)))

    res = await db.execute(
        select(GuaranteeModel).where(GuaranteeModel.status == "Active")
    )
    guarantees = res.scalars().all()
    expiring_events = []

    for g in guarantees:
        exp = g.expiry_date
        exp_date = exp.date() if hasattr(exp, "date") else exp
        if not exp_date:
            continue
        if exp_date <= cutoff:
            remaining_days = (exp_date - today).days
            g_data = GuaranteeResponseDto.model_validate(g).model_dump(mode="json")
            g_data["remaining_days"] = remaining_days
            expiring_events.append(g_data)

    for g_data in expiring_events:
        n8n_webhook_service.emit(
            "guarantee.expiring_soon",
            g_data,
            actor={"id": "SYSTEM", "name": "PRIMA Guarantee Monitor"},
        )

    return success_response(
        data={
            "evaluated_count": len(guarantees),
            "expiring_count": len(expiring_events),
            "days_ahead": days_ahead,
            "items": expiring_events,
            "evaluated_at": now.isoformat(),
        },
        message=f"Evaluasi jaminan selesai ({len(expiring_events)} mendekati/melewati batas)",
    )


@router.get("/{id}")
async def get_guarantee_by_id(id: str, db: AsyncSession = Depends(get_db)):
    query = select(GuaranteeModel).where(GuaranteeModel.id == id)
    result = await db.execute(query)
    guarantee = result.scalar_one_or_none()
    if not guarantee:
        raise HTTPException(status_code=404, detail="Guarantee not found")
        
    p_req = await db.scalar(
        select(ProcurementRequestModel).where(ProcurementRequestModel.id == guarantee.request_id)
    )
    g_data = _serialize_guarantee(guarantee, p_req.amount if p_req else None)
    return success_response(data=g_data, message=f"Guarantee {id} fetched")


@router.post("")
async def add_guarantee(payload: GuaranteeCreateDto, db: AsyncSession = Depends(get_db)):
    """Add a new guarantee"""
    new_id = f"G-{uuid4().hex[:8].upper()}"
    payload_dict = payload.model_dump()
    if payload_dict.get("attachments"):
        payload_dict["attachments"] = [
            a.model_dump() if hasattr(a, "model_dump") else dict(a)
            for a in payload_dict["attachments"]
        ]
    guarantee = GuaranteeModel(id=new_id, **payload_dict)
    db.add(guarantee)
    await db.commit()
    await db.refresh(guarantee)

    p_req = await db.scalar(
        select(ProcurementRequestModel).where(ProcurementRequestModel.id == guarantee.request_id)
    )
    g_data = _serialize_guarantee(guarantee, p_req.amount if p_req else None)

    n8n_webhook_service.emit("guarantee.created", g_data)
    return success_response(
        data=g_data,
        message="Guarantee added",
        code=201
    )


@router.patch("/{id}")
async def update_guarantee(id: str, payload: GuaranteeUpdateDto, db: AsyncSession = Depends(get_db)):
    """Update guarantee details (e.g. extend expiry or attachments)"""
    query = select(GuaranteeModel).where(GuaranteeModel.id == id)
    result = await db.execute(query)
    guarantee = result.scalar_one_or_none()
    
    if not guarantee:
        raise HTTPException(status_code=404, detail="Guarantee not found")
        
    update_data = payload.model_dump(exclude_unset=True)
    if "attachments" in update_data and update_data["attachments"] is not None:
        update_data["attachments"] = [
            a.model_dump() if hasattr(a, "model_dump") else dict(a)
            for a in update_data["attachments"]
        ]
        if not update_data.get("file_url") and update_data["attachments"]:
            update_data["file_url"] = update_data["attachments"][0].get("file_url")
    for key, value in update_data.items():
        setattr(guarantee, key, value)
        
    await db.commit()
    await db.refresh(guarantee)

    p_req = await db.scalar(
        select(ProcurementRequestModel).where(ProcurementRequestModel.id == guarantee.request_id)
    )
    g_data = _serialize_guarantee(guarantee, p_req.amount if p_req else None)

    n8n_webhook_service.emit("guarantee.amended", g_data)
    return success_response(
        data=g_data,
        message=f"Guarantee {id} updated"
    )


@router.post("/{id}/attachments", summary="Upload 1 to 10 attachment files directly to a guarantee")
async def upload_guarantee_attachments(
    id: str,
    files: Optional[List[UploadFile]] = File(None),
    file: Optional[UploadFile] = File(None),
    replace: bool = Form(False),
    db: AsyncSession = Depends(get_db),
):
    """Uploads 1..10 files (local or imported from Google Drive) and attaches them to a single guarantee."""
    result = await db.execute(select(GuaranteeModel).where(GuaranteeModel.id == id))
    guarantee = result.scalar_one_or_none()
    if not guarantee:
        raise HTTPException(status_code=404, detail="Guarantee not found")

    collected = await read_upload_files_list(files=files, file=file, max_files=MAX_FILES_PER_ENTITY)
    existing = [] if replace else list(getattr(guarantee, "attachments", None) or [])
    if not existing and not replace and guarantee.file_url:
        existing = hydrate_attachments([], fallback_file_url=guarantee.file_url, fallback_file_name=f"{guarantee.reference_no or id}.pdf")
    if len(existing) + len(collected) > MAX_FILES_PER_ENTITY:
        raise ValidationException(
            f"Total berkas dalam 1 jaminan tidak boleh melebihi {MAX_FILES_PER_ENTITY} berkas (saat ini {len(existing)} berkas)."
        )

    for _, mime_type, fname in collected:
        lower = fname.lower()
        if mime_type not in ALLOWED_CONTENT_TYPES and not lower.endswith((".pdf", ".jpg", ".jpeg", ".png", ".webp", ".docx", ".doc")):
            raise ValidationException(f"Format file '{fname}' tidak didukung. Gunakan PDF, DOCX, JPG, atau PNG.")

    uploaded_meta = upload_multiple_files_to_storage(
        collected,
        prefix=f"guarantees/{id}",
        max_files=MAX_FILES_PER_ENTITY,
    )
    merged = existing + uploaded_meta
    guarantee.attachments = merged
    if not guarantee.file_url or replace:
        guarantee.file_url = merged[0]["file_url"]

    await db.commit()
    await db.refresh(guarantee)

    p_req = await db.scalar(
        select(ProcurementRequestModel).where(ProcurementRequestModel.id == guarantee.request_id)
    )
    g_data = _serialize_guarantee(guarantee, p_req.amount if p_req else None)
    return success_response(
        data=g_data,
        message=f"{len(uploaded_meta)} berkas berhasil dilampirkan ke jaminan",
    )


@router.delete("/{id}")
async def delete_guarantee(id: str, db: AsyncSession = Depends(get_db)):
    """Delete a guarantee and remove all stored S3/local files."""
    result = await db.execute(select(GuaranteeModel).where(GuaranteeModel.id == id))
    guarantee = result.scalar_one_or_none()
    if not guarantee:
        raise HTTPException(status_code=404, detail="Guarantee not found")

    keys_to_delete = set()
    if guarantee.file_url:
        keys_to_delete.add(guarantee.file_url)
    for att in list(getattr(guarantee, "attachments", None) or []):
        if isinstance(att, dict) and att.get("file_url"):
            keys_to_delete.add(att["file_url"])
    for key in keys_to_delete:
        s3_service.delete_file(key)

    await db.delete(guarantee)
    await db.commit()
    return success_response(data=None, message=f"Guarantee {id} deleted")


@router.get("/{id}/upload-url")
async def get_upload_url(id: str, content_type: str, db: AsyncSession = Depends(get_db)):
    """Generate a presigned URL to upload a guarantee document directly to S3"""
    extension = ALLOWED_CONTENT_TYPES.get(content_type)
    if not extension:
        raise ValidationException("Format file tidak didukung. Gunakan PDF, JPG, atau PNG.")

    query = select(GuaranteeModel).where(GuaranteeModel.id == id)
    result = await db.execute(query)
    guarantee = result.scalar_one_or_none()
    
    if not guarantee:
        raise HTTPException(status_code=404, detail="Guarantee not found")
        
    object_name = f"guarantees/{id}/{uuid4().hex}.{extension}"
    
    # Generate presigned POST url (size-limited, see S3Service)
    upload_info = s3_service.generate_presigned_post(
        object_name, content_type, max_bytes=settings.max_upload_mb * 1024 * 1024
    )
    
    if not upload_info:
        raise HTTPException(status_code=503, detail="Penyimpanan file belum tersedia. Hubungi administrator.")
        
    return success_response(
        data={
            "presigned_post": upload_info,
            "object_key": object_name
        },
        message="Upload URL generated"
    )


@router.post("/{id}/claim")
async def claim_guarantee(id: str, payload: ClaimGuaranteeDto, db: AsyncSession = Depends(get_db)):
    """Initiate a formal claim for a guarantee due to vendor default"""
    result = await db.execute(select(GuaranteeModel).where(GuaranteeModel.id == id))
    guarantee = result.scalar_one_or_none()
    if not guarantee:
        raise HTTPException(status_code=404, detail="Guarantee not found")
    
    guarantee.status = "Klaim Diajukan"
    guarantee.next_action = f"Klaim diajukan ke {guarantee.issuer} (Surat: {payload.claim_letter_no}). Alasan: {payload.claim_reason}"
    await db.commit()
    await db.refresh(guarantee)
    g_data = GuaranteeResponseDto.model_validate(guarantee).model_dump(mode="json")
    n8n_webhook_service.emit("guarantee.claimed_or_released", {**g_data, "action_type": "claim"})
    return success_response(
        data=g_data,
        message="Klaim jaminan berhasil diajukan"
    )


@router.post("/{id}/release")
async def release_guarantee(id: str, payload: ReleaseGuaranteeDto, db: AsyncSession = Depends(get_db)):
    """Release/return original physical guarantee to vendor after project completion (BAST)"""
    result = await db.execute(select(GuaranteeModel).where(GuaranteeModel.id == id))
    guarantee = result.scalar_one_or_none()
    if not guarantee:
        raise HTTPException(status_code=404, detail="Guarantee not found")
    
    guarantee.status = "Dikembalikan"
    guarantee.next_action = f"Warkat jaminan telah dikembalikan ke vendor (BAST: {payload.bast_no})"
    await db.commit()
    await db.refresh(guarantee)
    g_data = GuaranteeResponseDto.model_validate(guarantee).model_dump(mode="json")
    n8n_webhook_service.emit("guarantee.claimed_or_released", {**g_data, "action_type": "release"})
    return success_response(
        data=g_data,
        message="Jaminan berhasil dikembalikan ke vendor"
    )


@router.post("/{id}/amend")
async def amend_guarantee(id: str, payload: AmendGuaranteeDto, db: AsyncSession = Depends(get_db)):
    """Extend expiry date or amend guarantee value following project addendum"""
    result = await db.execute(select(GuaranteeModel).where(GuaranteeModel.id == id))
    guarantee = result.scalar_one_or_none()
    if not guarantee:
        raise HTTPException(status_code=404, detail="Guarantee not found")
    
    guarantee.expiry_date = payload.new_expiry_date
    if payload.new_value is not None:
        guarantee.value = payload.new_value
    guarantee.status = "Active"
    expiry_formatted = payload.new_expiry_date.strftime("%d-%m-%Y")
    guarantee.next_action = f"Amandemen disetujui (No: {payload.amendment_no}) s.d. {expiry_formatted}"
    await db.commit()
    await db.refresh(guarantee)
    g_data = GuaranteeResponseDto.model_validate(guarantee).model_dump(mode="json")
    n8n_webhook_service.emit("guarantee.amended", g_data)
    return success_response(
        data=g_data,
        message=f"Jaminan berhasil diperpanjang hingga {expiry_formatted}"
    )


@router.get("/{id}/view-url")
async def get_guarantee_view_url(id: str, db: AsyncSession = Depends(get_db)):
    """Generate a presigned GET URL for viewing / downloading the guarantee document"""
    result = await db.execute(select(GuaranteeModel).where(GuaranteeModel.id == id))
    guarantee = result.scalar_one_or_none()
    if not guarantee:
        raise HTTPException(status_code=404, detail="Guarantee not found")

    file_key = guarantee.file_url
    if not file_key or not s3_service.file_exists(file_key):
        raise HTTPException(
            status_code=404,
            detail="Berkas warkat jaminan fisik belum diunggah ke penyimpanan S3."
        )

    safe_ref = (guarantee.reference_no or id).replace("/", "_")
    url = s3_service.generate_presigned_url(
        file_key,
        expiration=1800,
        inline_filename=f"Jaminan_{safe_ref}.pdf",
    )
    if not url:
        raise HTTPException(status_code=404, detail="Tautan pratinjau jaminan tidak tersedia.")
    return success_response(
        data={"view_url": url, "file_name": f"Jaminan_{safe_ref}.pdf"},
        message="View URL generated"
    )
