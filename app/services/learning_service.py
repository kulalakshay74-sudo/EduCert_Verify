"""Local continuous-learning utilities based on administrator-approved corrections.

No external APIs or model downloads are used. Each correction is converted into
at most one reusable field-label/layout pattern, keyed to its source correction
so repeated imports do not inflate its support count.
"""
import json
import re
from collections import Counter

from ..extensions import db
from .models import CorrectionLog, LearningPattern

LEARNABLE_FIELDS = {
    "certificate_id", "student_id", "recipient_name", "student_name",
    "institution_name", "course_name", "issuer", "issue_date",
}
STOP_PHRASES = {
    "this is to certify that", "successfully completed", "has successfully",
    "certificate of", "presented to", "awarded to",
}


def _normalize(value):
    return re.sub(r"[^a-z0-9]+", " ", str(value or "").lower()).strip()


def _candidate_context(raw_text, corrected_value):
    """Return a label phrase and relation when the corrected value is visible in OCR."""
    value = _normalize(corrected_value)
    if len(value) < 3:
        return None
    lines = [re.sub(r"\\s+", " ", line).strip(" :|#-") for line in (raw_text or "").splitlines() if line.strip()]
    target = " ".join(value.split())
    for index, line in enumerate(lines):
        normalized = _normalize(line)
        position = normalized.find(target)
        if position >= 0:
            prefix = normalized[:position].strip()
            if prefix:
                tokens = prefix.split()[-4:]
                phrase = " ".join(tokens)
                relation = "same_line"
            elif index > 0:
                phrase = " ".join(_normalize(lines[index - 1]).split()[-4:])
                relation = "below_line"
            else:
                continue
            if not phrase or phrase in STOP_PHRASES or len(phrase) < 3:
                continue
            if not any(len(token) > 2 for token in phrase.split()):
                continue
            return phrase, relation
    return None


def sync_approved_patterns():
    """Materialize newly approved correction examples exactly once."""
    added = 0
    corrections = (CorrectionLog.query
                   .filter_by(approved_for_learning=True)
                   .order_by(CorrectionLog.created_at.asc()).all())
    for correction in corrections:
        try:
            corrected = json.loads(correction.corrected_fields_json or "{}")
        except (TypeError, ValueError):
            continue
        raw = correction.raw_ocr or ""
        if not raw:
            continue
        for field, value in corrected.items():
            if field not in LEARNABLE_FIELDS or not value:
                continue
            context = _candidate_context(raw, value)
            if not context:
                continue
            phrase, relation = context
            exists = LearningPattern.query.filter_by(
                source_correction_id=correction.id,
                field_name=field,
            ).first()
            if exists:
                continue
            db.session.add(LearningPattern(
                source_correction_id=correction.id,
                field_name=field,
                label_phrase=phrase,
                relation=relation,
                approved=True,
            ))
            added += 1
    if added:
        db.session.commit()

    rows = LearningPattern.query.filter_by(approved=True).all()
    counts = Counter((row.field_name, row.label_phrase, row.relation) for row in rows)
    return [
        {"field": field, "phrase": phrase, "relation": relation, "support_count": count}
        for (field, phrase, relation), count in counts.items()
    ]
