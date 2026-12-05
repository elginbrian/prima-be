from pydantic import BaseModel, ConfigDict, Field
from typing import Optional, List
from datetime import datetime
from src.infrastructure.storage.attachments_helper import AttachmentMetaDto

class DocumentCreateDto(BaseModel):
    request_id: str
    name: str
    type: str
    document_kind: Optional[str] = None
    status: str
    pic_id: str
    pic_name: str
    issues: Optional[List[str]] = []
    next_action: Optional[str] = None
    procurement_step: Optional[str] = None
    document_date: Optional[str] = None
    document_number: Optional[str] = None
    file_url: Optional[str] = None
    mime_type: Optional[str] = None
    attachments: Optional[List[AttachmentMetaDto]] = Field(default_factory=list)
    version_number: Optional[int] = 1
    parent_document_id: Optional[str] = None
    revision_notes: Optional[str] = None

class DocumentRevisionCreateDto(BaseModel):
    name: Optional[str] = None
    file_url: Optional[str] = None
    mime_type: Optional[str] = None
    attachments: Optional[List[AttachmentMetaDto]] = Field(default_factory=list)
    pic_id: str
    pic_name: str
    revision_notes: str
    document_date: Optional[str] = None
    document_number: Optional[str] = None

class DocumentUpdateDto(BaseModel):
    status: Optional[str] = None
    issues: Optional[List[str]] = None
    next_action: Optional[str] = None
    revision_notes: Optional[str] = None
    file_url: Optional[str] = None
    mime_type: Optional[str] = None
    attachments: Optional[List[AttachmentMetaDto]] = None

class DocumentResponseDto(BaseModel):
    id: str
    request_id: str
    name: str
    type: str
    document_kind: Optional[str]
    status: str
    upload_date: datetime
    pic_id: str
    pic_name: str
    issues: List[str]
    next_action: Optional[str]
    procurement_step: Optional[str]
    document_date: Optional[str]
    document_number: Optional[str]
    file_url: Optional[str]
    file_url_signed: Optional[str] = None
    mime_type: Optional[str]
    attachments: List[AttachmentMetaDto] = Field(default_factory=list)
    version_number: int = 1
    parent_document_id: Optional[str] = None
    revision_notes: Optional[str] = None

    model_config = ConfigDict(from_attributes=True)
