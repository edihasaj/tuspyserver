from datetime import datetime
from email.utils import parsedate_to_datetime
from typing import Dict, Hashable, List, Optional, Union

from pydantic import BaseModel


class TusUploadParams(BaseModel):
    metadata: Dict[Hashable, str]
    size: Optional[int]
    offset: int = 0
    upload_part: int = 0
    created_at: str
    defer_length: bool = False
    upload_chunk_size: int = 0
    expires: Optional[Union[float, str]]
    error: Optional[str] = None
    is_partial: bool = False
    is_final: bool = False
    partial_uploads: Optional[List[str]] = None


def parse_upload_expiry(expires: Optional[Union[float, str]]) -> Optional[datetime]:
    """Parse an upload's HTTP date, ISO date, or Unix timestamp."""
    if not expires:
        return None
    if isinstance(expires, (int, float)):
        return datetime.fromtimestamp(expires)
    try:
        return parsedate_to_datetime(expires)
    except (ValueError, TypeError):
        try:
            return datetime.fromisoformat(expires.replace("Z", "+00:00"))
        except ValueError:
            return None
