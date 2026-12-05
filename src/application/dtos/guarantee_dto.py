from pydantic import BaseModel, ConfigDict, Field
from typing import Optional, List
from datetime import datetime
from src.infrastructure.storage.attachments_helper import AttachmentMetaDto

class GuaranteeCreateDto(BaseModel):
    request_id: str
    reference_no: str
    type: str
    value: float
    issuer: str
    issuer_type: Optional[str] = None
    beneficiary: Optional[str] = None
    vendor_id: str
    vendor_name: str
    issue_date: datetime
    expiry_date: datetime
    pic_id: str
    pic_name: str
    status: str = "Active"
    next_action: Optional[str] = None
    file_url: Optional[str] = None
    attachments: Optional[List[AttachmentMetaDto]] = Field(default_factory=list)

class GuaranteeUpdateDto(BaseModel):
    reference_no: Optional[str] = None
    type: Optional[str] = None
    value: Optional[float] = None
    issuer: Optional[str] = None
    issuer_type: Optional[str] = None
    beneficiary: Optional[str] = None
    vendor_id: Optional[str] = None
    vendor_name: Optional[str] = None
    issue_date: Optional[datetime] = None
    expiry_date: Optional[datetime] = None
    status: Optional[str] = None
    next_action: Optional[str] = None
    file_url: Optional[str] = None
    attachments: Optional[List[AttachmentMetaDto]] = None

class GuaranteeResponseDto(GuaranteeCreateDto):
    id: str
    file_url: Optional[str] = None
    attachments: List[AttachmentMetaDto] = Field(default_factory=list)
    created_at: datetime
    updated_at: datetime
    is_threshold_compliant: Optional[bool] = None
    min_required_value: Optional[float] = None
    threshold_warning: Optional[str] = None

    model_config = ConfigDict(from_attributes=True)


class ClaimGuaranteeDto(BaseModel):
    claim_letter_no: str
    claim_reason: str
    claim_amount: Optional[float] = None
    claim_date: Optional[datetime] = None


class ReleaseGuaranteeDto(BaseModel):
    bast_no: str
    release_notes: Optional[str] = None
    return_date: Optional[datetime] = None


class AmendGuaranteeDto(BaseModel):
    amendment_no: str
    new_expiry_date: datetime
    new_value: Optional[float] = None
    amendment_reason: Optional[str] = None
