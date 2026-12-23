"""Build a citizen service request the same way for every channel."""

from __future__ import annotations

from app.models.service_request import RequestStatus, ServiceRequest
from app.schemas.service_request_liff import ServiceRequestCreate


def media_attachment(media_id: object, name: str) -> dict:
    """One stored file as a request keeps it: our URL, never the client's."""
    return {"id": str(media_id), "url": f"/api/v1/media/{media_id}", "name": name}


def build_service_request(
    request: ServiceRequestCreate,
    *,
    user_id: int | None,
    submission_id: str | None,
    details: dict,
    attachments: list[dict],
    source: str = "LIFF",
) -> ServiceRequest:
    """An unsaved request. The caller owns verification and the transaction."""
    # Guard each part so an anonymous submission is stored as NULL, not "None None".
    full_name = f"{request.prefix or ''}{request.firstname or ''} {request.lastname or ''}".strip()
    if request.name and not full_name:
        full_name = request.name
    return ServiceRequest(
        submission_id=submission_id,
        source=source,
        user_id=user_id,
        status=RequestStatus.PENDING,
        priority=None,  # staff set it
        details=details,
        prefix=request.prefix,
        firstname=request.firstname,
        lastname=request.lastname,
        requester_name=full_name or None,
        phone_number=request.phone_number,
        email=request.email,
        agency=request.agency,
        province=request.province,
        district=request.district,
        sub_district=request.sub_district,
        topic_category=request.topic_category,
        topic_subcategory=request.topic_subcategory,
        category=request.topic_category or request.service_type,
        description=request.description,
        attachments=attachments,
    )
