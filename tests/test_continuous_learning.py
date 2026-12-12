from app.services.learning_service import _candidate_context
from app.services.adaptive_extractor import _learned_labels, extract_adaptive_fields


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


def test_learning_context_extracts_label_before_corrected_value():
    assert _candidate_context(
        "Candidate Full Name: Akshay Kulal",
        "Akshay Kulal",
    ) == ("candidate full name", "same_line")


def test_learning_context_rejects_generic_certificate_statement():
    assert _candidate_context(
        "This is to certify that Akshay Kulal",
        "Akshay Kulal",
    ) is None


def test_learned_phrase_requires_two_approved_supporting_examples():
    one = [{"field": "recipient_name", "phrase": "candidate full name", "support_count": 1}]
    two = [{"field": "recipient_name", "phrase": "candidate full name", "support_count": 2}]
    assert "candidate full name" not in _learned_labels([], one)["recipient_name"]
    assert "candidate full name" in _learned_labels([], two)["recipient_name"]


def test_repeated_learned_label_is_used_for_extraction():
    patterns = [{"field": "recipient_name", "phrase": "candidate full name", "relation": "same_line", "support_count": 2}]
    words = _words("Candidate Full Name: Akshay Kulal")
    result = extract_adaptive_fields(words, learned_patterns=patterns)
    assert result["approved_examples_used"] == 0
    assert result["learned_patterns_used"] == 1
    assert result["fields"]["recipient_name"] == "Akshay Kulal"
