from unittest.mock import patch

from app.services.import_service import extract_certificate


def _ocr(fields):
    return {"available": True, "fields": fields, "confidence": 92, "text": "OCR sample text"}


def _complete_qr():
    return {
        "found": True,
        "payload_type": "json",
        "parsed_data": {
            "certificate_id": "CERT-2026-001",
            "recipient_name": "Asha Rao",
            "institution_name": "Srinivas Institute of Technology",
            "student_id": "MCA001",
            "course_name": "Master of Computer Applications",
            "issuer": "Srinivas Institute of Technology",
        },
        "certificate_id": "CERT-2026-001",
    }


def test_complete_structured_qr_with_matching_ocr_can_auto_approve():
    fields = {
        "recipient_name": "Asha Rao",
        "institution_name": "Srinivas Institute of Technology",
        "course_name": "Master of Computer Applications",
    }
    with patch("app.services.import_service.decode_qr", return_value=_complete_qr()), patch(
        "app.services.import_service.extract_ocr", return_value=_ocr(fields)
    ):
        result = extract_certificate("unused.pdf")

    assert result["auto_approve"] is True
    assert result["fields"]["recipient_name"] == "Asha Rao"


def test_qr_url_and_ocr_only_details_are_sent_to_review():
    qr = {
        "found": True,
        "payload_type": "url",
        "raw_data": "https://example.org/verify/CERT-2026-001",
        "certificate_id": "CERT-2026-001",
    }
    fields = {
        "recipient_name": "Asha Rao",
        "institution_name": "Srinivas Institute of Technology",
        "course_name": "Master of Computer Applications",
    }
    with patch("app.services.import_service.decode_qr", return_value=qr), patch(
        "app.services.import_service.extract_ocr", return_value=_ocr(fields)
    ):
        result = extract_certificate("unused.pdf")

    assert result["auto_approve"] is False
    assert any("structured QR" in reason for reason in result["review_reasons"])


def test_conflicting_qr_and_ocr_name_is_sent_to_review():
    qr = _complete_qr()
    fields = {
        "recipient_name": "Different Person",
        "institution_name": "Srinivas Institute of Technology",
        "course_name": "Master of Computer Applications",
    }
    with patch("app.services.import_service.decode_qr", return_value=qr), patch(
        "app.services.import_service.extract_ocr", return_value=_ocr(fields)
    ):
        result = extract_certificate("unused.pdf")

    assert result["auto_approve"] is False
    assert any("disagree" in reason for reason in result["review_reasons"])


def test_missing_core_course_is_sent_to_review():
    qr = _complete_qr()
    qr["parsed_data"].pop("course_name")
    with patch("app.services.import_service.decode_qr", return_value=qr), patch(
        "app.services.import_service.extract_ocr", return_value=_ocr({})
    ):
        result = extract_certificate("unused.pdf")

    assert result["auto_approve"] is False
    assert any("Course/program" in reason for reason in result["review_reasons"])
    assert result["fields"]["course_name"] == ""
