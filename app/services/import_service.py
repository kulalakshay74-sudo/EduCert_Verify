import hashlib
import json

from .qr_service import decode_qr
from .ocr_service import extract_ocr


def norm(value):
    return "".join(ch.lower() for ch in str(value or "") if ch.isalnum())


def _value(data, *keys):
    for key in keys:
        value = data.get(key)
        if value is not None and str(value).strip() and str(value).strip().lower() not in {"unknown", "n/a", "none", "null", "-"}:
            return str(value).strip()
    return ""


def _valid_core_value(value, field):
    value = str(value or "").strip()
    if not value or value.lower() in {"unknown", "n/a", "none", "null", "-"}:
        return False
    low = value.lower()
    if field == "recipient_name":
        if len(value) < 3 or len(value) > 100:
            return False
        if any(word in low for word in ("certificate", "successfully completed", "student id", "course:", "college:")):
            return False
    elif field == "institution_name":
        if len(value) < 4 or len(value) > 180:
            return False
        # Do not require a specific suffix: many institutions use their proper
        # name without the words college/university/institute in the OCR field.
        if any(word in low for word in ("this is to certify", "successfully completed", "student name")):
            return False
    elif field == "course_name":
        if len(value) < 3 or len(value) > 180:
            return False
        if any(word in low for word in ("this is to certify", "certificate of", "supported by", "issued by")):
            return False
    return True


def extract_certificate(file_path):
    """Extract certificate details and route only incomplete or uncertain records to review.

    Structured QR values take priority. QR URLs can supply the certificate ID while
    OCR supplies the remaining fields. OCR-only certificates are also eligible for
    automatic registration when every required field is present and field confidence
    is adequate.
    """
    qr = decode_qr(file_path)
    ocr = extract_ocr(file_path)
    parsed = qr.get("parsed_data") or {}
    if not isinstance(parsed, dict):
        parsed = {}
    ocr_fields = ocr.get("fields", {}) or {}
    field_confidence = ocr.get("field_confidence", {}) or {}

    qr_values = {
        "certificate_id": _value(parsed, "certificate_id", "credential_id", "id") or str(qr.get("certificate_id") or "").strip(),
        "recipient_name": _value(parsed, "recipient_name", "student_name", "name"),
        "institution_name": _value(parsed, "institution_name", "college_name", "college", "university", "school"),
        "student_id": _value(parsed, "student_id", "registration_number", "enrollment_number"),
        "course_name": _value(parsed, "course_name", "course", "program", "programme"),
        "issuer": _value(parsed, "issuer", "issued_by", "provider"),
        "issue_date": _value(parsed, "issue_date", "issued_at", "date_issued"),
        "internship_period": _value(parsed, "internship_period", "duration", "training_period"),
        "grade": _value(parsed, "grade", "awarded_grade", "final_grade"),
        "supporting_organization": _value(parsed, "supporting_organization", "supported_by", "sponsor"),
        "signatories": _value(parsed, "signatories", "signatory"),
        "credential_url": _value(parsed, "credential_url", "verification_url"),
    }

    ocr_aliases = {
        "certificate_id": ("certificate_id",),
        "recipient_name": ("recipient_name", "student_name"),
        "student_id": ("student_id",),
        "institution_name": ("institution_name",),
        "course_name": ("course_name",),
        "issuer": ("issuer",),
        "issue_date": ("issue_date",),
        "internship_period": ("internship_period", "duration"),
        "grade": ("grade", "awarded_grade"),
        "supporting_organization": ("supporting_organization",),
        "signatories": ("signatories",),
    }
    fields = {}
    for field, aliases in ocr_aliases.items():
        fields[field] = qr_values.get(field) or _value(ocr_fields, *aliases)
    fields["credential_url"] = qr_values["credential_url"] or (qr.get("raw_data", "") if qr.get("payload_type") == "url" else "")
    fields["student_name"] = fields["recipient_name"]
    # Optional metadata is preserved when detected; absence does not block a
    # certificate whose four registry identity fields are reliable.

    review_reasons = []
    required = ("certificate_id", "recipient_name", "institution_name", "course_name")
    field_labels = {
        "certificate_id": "Certificate ID",
        "recipient_name": "Student/recipient name",
        "institution_name": "College/institution",
        "course_name": "Course/program",
    }
    for field in required:
        value = fields.get(field, "")
        label = field_labels[field]
        if not value:
            review_reasons.append(f"{label} was not detected.")
        elif field != "certificate_id" and not _valid_core_value(value, field):
            review_reasons.append(f"{label} needs checking because the detected value may be incomplete or mismatched.")
        elif not qr_values.get(field):
            # A value sourced from OCR must have reasonable evidence. Older/custom
            # OCR providers may omit per-field confidence, so use overall confidence.
            score = field_confidence.get(field, ocr.get("confidence", 0))
            try:
                score = float(score)
            except (TypeError, ValueError):
                score = 0
            if score < 60:
                review_reasons.append(f"{label} has low OCR confidence ({score:.1f}%).")

    # Keep a genuine QR/OCR conflict in review; don't silently choose one.
    for field in ("recipient_name", "institution_name", "course_name"):
        qr_value = qr_values.get(field, "")
        ocr_value = _value(ocr_fields, *ocr_aliases[field])
        if qr_value and ocr_value and norm(qr_value) != norm(ocr_value):
            review_reasons.append(f"QR and OCR disagree about {field.replace('_', ' ')}.")

    if fields.get("institution_name") and fields.get("course_name"):
        if norm(fields["institution_name"]) == norm(fields["course_name"]):
            review_reasons.append("College/institution and course were detected as the same value.")

    auto_approve = not review_reasons
    present_count = sum(bool(fields.get(key)) for key in required)
    confidence = 100.0 if auto_approve else round(present_count * 25.0, 1)
    return {
        "fields": fields,
        "confidence": confidence,
        "auto_approve": auto_approve,
        "review_reasons": list(dict.fromkeys(review_reasons)),
        "qr": qr,
        "ocr": ocr,
    }


def certificate_hash(fields):
    return hashlib.sha256(json.dumps(fields, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def file_hash(file_path):
    h = hashlib.sha256()
    with open(file_path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()
