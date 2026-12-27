from app.models.booking import service_label
from app.services.line_theme import BRAND_NAVY, BRAND_PRIMARY, TEXT_SECONDARY

_BOOKING_STATUS_MAP = {
    "CONFIRMED": {"text": "ยืนยันแล้ว", "color": "#10B981"},   # Emerald
    "CANCELLED": {"text": "ยกเลิก", "color": "#EF4444"},        # Rose
    "COMPLETED": {"text": "มาตามนัดแล้ว", "color": "#3B82F6"},  # Blue
    "NOSHOW": {"text": "ไม่มาตามนัด", "color": "#F59E0B"},      # Amber
}


ARRIVE_EARLY_TEXT = "กรุณามาก่อนเวลานัด 10 นาที"


def _format_thai_date(value):
    """Render a date as d/m/พ.ศ. — Buddhist era is what the counter uses."""
    if not value:
        return "-"
    return f"{value.day}/{value.month}/{value.year + 543}"


def _format_time(value):
    return value.strftime("%H:%M") if value else "-"


def _booking_detail_row(label, value):
    return {
        "type": "box",
        "layout": "horizontal",
        "margin": "md",
        "contents": [
            {"type": "text", "text": label, "size": "sm", "color": TEXT_SECONDARY, "flex": 2},
            {
                "type": "text",
                "text": value,
                "size": "sm",
                "color": "#333333",
                "flex": 4,
                "wrap": True,
                "align": "end",
            },
        ],
    }


def build_booking_confirmation(booking, *, title="✅ จองคิวสำเร็จ"):
    """Bubble sent right after a booking is confirmed, and again as a reminder."""
    return {
        "type": "bubble",
        "header": {
            "type": "box",
            "layout": "vertical",
            "contents": [
                {"type": "text", "text": title, "weight": "bold", "size": "xl", "color": BRAND_PRIMARY},
                {
                    "type": "text",
                    "text": service_label(booking),
                    "size": "sm",
                    "color": TEXT_SECONDARY,
                    "wrap": True,
                },
            ],
        },
        "body": {
            "type": "box",
            "layout": "vertical",
            "contents": [
                {
                    "type": "text",
                    "text": booking.queue_number or "-",
                    "weight": "bold",
                    "size": "xxl",
                    "align": "center",
                    "color": BRAND_PRIMARY,
                },
                {
                    "type": "text",
                    "text": "หมายเลขคิวของท่าน",
                    "size": "xs",
                    "align": "center",
                    "color": TEXT_SECONDARY,
                },
                {"type": "separator", "margin": "lg", "color": "#f0f0f0"},
                _booking_detail_row("วันที่", _format_thai_date(booking.booking_date)),
                _booking_detail_row("เวลา", f"{_format_time(booking.booking_time)} น."),
                _booking_detail_row("ชื่อผู้จอง", booking.contact_name or "-"),
            ],
        },
        "footer": {
            "type": "box",
            "layout": "vertical",
            "contents": [
                {
                    "type": "text",
                    "text": ARRIVE_EARLY_TEXT,
                    "size": "xs",
                    "align": "center",
                    "color": TEXT_SECONDARY,
                    "wrap": True,
                }
            ],
        },
    }


def build_booking_list(bookings, *, intake_voice: bool = False):
    """Bubble listing a citizen's upcoming bookings, for the 'คิว' query.

    ``intake_voice`` addresses the citizen the way chat intake does. Chat intake
    answers an empty list itself.
    """
    if not bookings:
        return {
            "type": "bubble",
            "body": {
                "type": "box",
                "layout": "vertical",
                "contents": [
                    {
                        "type": "text",
                        "text": "ไม่พบคิวนัดหมายของคุณ",
                        "weight": "bold",
                        "size": "md",
                        "align": "center",
                        "color": "#666666",
                    },
                    {
                        "type": "text",
                        "text": "ท่านสามารถจองคิวนัดหมายได้จากเมนูด้านล่างครับ",
                        "size": "xs",
                        "align": "center",
                        "color": TEXT_SECONDARY,
                        "wrap": True,
                        "margin": "md",
                    },
                ],
            },
        }

    rows = []
    for booking in bookings:
        status = _BOOKING_STATUS_MAP.get(
            getattr(booking.status, "value", str(booking.status)),
            {"text": str(booking.status), "color": "#999999"},
        )
        rows.append(
            {
                "type": "box",
                "layout": "vertical",
                "margin": "lg",
                "spacing": "sm",
                "contents": [
                    {
                        "type": "text",
                        "text": f"{booking.queue_number or '-'} · {service_label(booking)}",
                        "size": "sm",
                        "color": "#333333",
                        "weight": "bold",
                        "wrap": True,
                    },
                    {
                        "type": "box",
                        "layout": "horizontal",
                        "contents": [
                            {
                                "type": "text",
                                "text": status["text"],
                                "size": "xs",
                                "color": status["color"],
                                "flex": 0,
                            },
                            {"type": "filler"},
                            {
                                "type": "text",
                                "text": (
                                    f"{_format_thai_date(booking.booking_date)} "
                                    f"{_format_time(booking.booking_time)} น."
                                ),
                                "size": "xs",
                                "color": TEXT_SECONDARY,
                                "align": "end",
                            },
                        ],
                    },
                    {"type": "separator", "margin": "lg", "color": "#f0f0f0"},
                ],
            }
        )

    rows[-1]["contents"].pop()  # trailing separator

    return {
        "type": "bubble",
        "header": {
            "type": "box",
            "layout": "vertical",
            "contents": [
                {"type": "text", "text": f"📅 คิวนัดหมายของ{'ท่าน' if intake_voice else 'คุณ'}", "weight": "bold", "size": "xl", "color": BRAND_PRIMARY},
                {"type": "text", "text": f"{len(bookings)} รายการ", "size": "xs", "color": TEXT_SECONDARY},
            ],
        },
        "body": {"type": "box", "layout": "vertical", "contents": rows},
    }


def build_request_status_list(requests):
    """
    Build a Flex Message Bubble showing a list of service requests.
    
    Args:
        requests: List of ServiceRequest objects
    """
    
    if not requests:
        return {
            "type": "bubble",
            "body": {
                "type": "box",
                "layout": "vertical",
                "contents": [
                    {
                        "type": "text",
                        "text": "ไม่พบประวัติคำร้องของคุณ",
                        "weight": "bold",
                        "size": "md",
                        "align": "center",
                        "color": "#666666"
                    },
                    {
                        "type": "text",
                        "text": "คุณสามารถส่งข้อความหาเราเพื่อเริ่มเรื่องใหม่ได้เลยครับ",
                        "size": "xs",
                        "align": "center",
                        "color": TEXT_SECONDARY,
                        "wrap": True,
                        "margin": "md"
                    }
                ]
            }
        }

    # Header
    header_box = {
        "type": "box",
        "layout": "vertical",
        "contents": [
            {
                "type": "text",
                "text": "📋 คำร้องของคุณ",
                "weight": "bold",
                "size": "xl",
                "color": BRAND_PRIMARY
            },
            {
                "type": "text",
                "text": f"{len(requests)} รายการล่าสุด",
                "size": "xs",
                "color": TEXT_SECONDARY
            }
        ]
    }

    # Body (List of items)
    body_contents = []
    
    for req in requests:
        # Determine status color and text
        status_map = {
            "PENDING": {"text": "รอดำเนินการ", "color": "#F59E0B"}, # Amber
            "ACKNOWLEDGED": {"text": "รอดำเนินการ", "color": "#F59E0B"}, # not started yet
            "IN_PROGRESS": {"text": "กำลังดำเนินงาน", "color": "#3B82F6"}, # Blue
            "AWAITING_APPROVAL": {"text": "รออนุมัติ", "color": "#6366F1"}, # Indigo
            "COMPLETED": {"text": "เสร็จสิ้น", "color": "#10B981"}, # Emerald
            "REJECTED": {"text": "ยกเลิก/ปฏิเสธ", "color": "#EF4444"} # Rose
        }
        
        # str() of a (str, Enum) member is "RequestStatus.PENDING", so key on the value.
        status_info = status_map.get(
            getattr(req.status, "value", req.status),
            {"text": "ตรวจสอบสถานะอีกครั้ง", "color": "#999999"},
        )
        
        # Format Date (Simple Thai Date)
        # Assuming req.created_at is a datetime object
        created_date = req.created_at.strftime("%d/%m/%y") if req.created_at else "-"

        row = {
            "type": "box",
            "layout": "vertical",
            "margin": "lg",
            "spacing": "sm",
            "contents": [
                {
                    "type": "box",
                    "layout": "horizontal",
                    "contents": [
                        {
                            "type": "text",
                            "text": f"#{req.id} - {req.topic_category or 'ไม่ระบุหมวดหมู่'}",
                            "size": "sm",
                            "color": "#333333",
                            "weight": "bold",
                            "flex": 4,
                            "wrap": True
                        }
                    ]
                },
                {
                    "type": "box",
                    "layout": "horizontal",
                    "contents": [
                        {
                            "type": "box",
                            "layout": "horizontal",
                            "contents": [
                                {
                                    "type": "box",
                                    "layout": "vertical",
                                    "contents": [],
                                    "width": "6px",
                                    "height": "6px",
                                    "backgroundColor": status_info["color"],
                                    "cornerRadius": "3px",
                                    "offsetTop": "6px"
                                },
                                {
                                    "type": "text",
                                    "text": status_info["text"],
                                    "size": "xs",
                                    "color": status_info["color"],
                                    "margin": "sm",
                                    "flex": 0
                                }
                            ],
                            "flex": 0
                        },
                        {
                            "type": "filler"
                        },
                        {
                            "type": "text",
                            "text": created_date,
                            "size": "xs",
                            "color": TEXT_SECONDARY,
                            "align": "end"
                        }
                    ]
                },
                {
                    "type": "separator",
                    "margin": "lg",
                    "color": "#f0f0f0"
                }
            ]
        }
        body_contents.append(row)
        
    # Remove last separator
    if body_contents:
       body_contents[-1]["contents"].pop()

    return {
        "type": "bubble",
        "header": header_box,
        "body": {
            "type": "box",
            "layout": "vertical",
            "contents": body_contents
        }
    }


def postback_action(label: str, data: str) -> dict:
    return {"type": "postback", "label": label, "data": data, "displayText": label}


def message_action(label: str, text: str | None = None) -> dict:
    """Sends text, so the button works like typing the command."""
    return {"type": "message", "label": label, "text": text or label}


def _action_button(action: dict, style: str = "secondary") -> dict:
    button = {"type": "button", "height": "sm", "style": style, "action": action}
    if style != "secondary":
        button["color"] = BRAND_NAVY
    return button


def _wrapped(text: str, **extra: object) -> dict:
    return {"type": "text", "text": text, "wrap": True, "size": "sm", **extra}


def build_service_card(title: str, subtitle: str = "", *, body=(), actions=()) -> dict:
    """Header, lines of content and a stack of buttons."""
    header = [{"type": "text", "text": title, "weight": "bold", "size": "lg", "color": "#FFFFFF", "wrap": True}]
    if subtitle:
        header.append({"type": "text", "text": subtitle, "size": "xs", "color": "#DBEAFE", "wrap": True})
    card: dict = {
        "type": "bubble",
        "size": "mega",
        "header": {
            "type": "box",
            "layout": "vertical",
            "backgroundColor": BRAND_NAVY,
            "paddingAll": "16px",
            "spacing": "4px",
            "contents": header,
        },
    }
    if body:
        card["body"] = {"type": "box", "layout": "vertical", "spacing": "8px", "contents": list(body)}
    if actions:
        card["footer"] = {
            "type": "box",
            "layout": "vertical",
            "spacing": "8px",
            "contents": [_action_button(action, style) for action, style in actions],
        }
    return card


def build_case_row(heading: str, detail: str, action: dict) -> list[dict]:
    """One case in the list, with its own button."""
    return [
        _wrapped(heading, weight="bold"),
        _wrapped(detail, size="xs", color=TEXT_SECONDARY),
        _action_button(action, "link"),
    ]


def build_card_line(text: str, *, strong: bool = False) -> dict:
    return _wrapped(text, weight="bold") if strong else _wrapped(text)
