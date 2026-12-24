"""The สถานะ card names every request status in Thai."""

import json

import pytest

from app.models.service_request import RequestStatus, ServiceRequest
from app.services.flex_messages import build_request_status_list

LABELS = {
    RequestStatus.PENDING: "รอดำเนินการ",
    RequestStatus.ACKNOWLEDGED: "รอดำเนินการ",
    RequestStatus.IN_PROGRESS: "กำลังดำเนินงาน",
    RequestStatus.AWAITING_APPROVAL: "รออนุมัติ",
    RequestStatus.COMPLETED: "เสร็จสิ้น",
    RequestStatus.REJECTED: "ยกเลิก/ปฏิเสธ",
    None: "ตรวจสอบสถานะอีกครั้ง",
}


def test_every_status_has_an_expected_label():
    assert set(LABELS) == {*RequestStatus, None}


@pytest.mark.parametrize(("status", "label"), LABELS.items())
def test_card_shows_the_thai_label(status, label):
    card = json.dumps(
        build_request_status_list([ServiceRequest(id=1, status=status)]), ensure_ascii=False
    )

    assert f'"{label}"' in card
    assert "RequestStatus" not in card
