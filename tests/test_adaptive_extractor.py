from app.services.adaptive_extractor import extract_adaptive_fields


def _words(line, top=10, page=1, confidence=92):
    result = []
    left = 10
    for token in line.split():
        result.append({
            "text": token, "confidence": confidence, "left": left,
            "top": top, "width": len(token) * 8, "height": 14, "page": page,
        })
        left += len(token) * 8 + 8
    return result


def test_extracts_labeled_fields_from_word_geometry():
    words = []
    words += _words("Certificate ID: SKA-2026-ABC123", top=10)
    words += _words("Student Name: Akshay Kulal", top=45)
    words += _words("Course: Advanced Python Training", top=80)

    result = extract_adaptive_fields(words)

    assert result["fields"]["certificate_id"] == "SKA-2026-ABC123"
    assert result["fields"]["recipient_name"] == "Akshay Kulal"
    assert result["fields"]["course_name"] == "Advanced Python Training"
    assert result["field_confidence"]["certificate_id"] > 0


def test_uses_value_below_label_when_same_line_value_is_missing():
    words = _words("Student Name:", top=10) + _words("Akshay Kulal", top=38)

    result = extract_adaptive_fields(words)

    assert result["fields"]["recipient_name"] == "Akshay Kulal"
    assert result["field_details"]["recipient_name"]["selected"]["source"] == "below_label"


def test_approved_correction_can_contribute_local_label_example():
    example = {
        "raw_ocr": "Candidate Full Name Akshay Kulal completed the programme",
        "corrected_fields": {"recipient_name": "Akshay Kulal"},
    }
    result = extract_adaptive_fields(_words("Candidate Full Name: Akshay Kulal"), examples=[example])

    assert result["approved_examples_used"] == 1
    assert result["fields"]["recipient_name"] == "Akshay Kulal"
