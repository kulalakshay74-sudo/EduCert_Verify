import hashlib
import json
import re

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
        if not any(word in low for word in ("college", "university", "institute", "school", "academy")):
            return False
    elif field == "course_name":
        if len(value) < 3 or len(value) > 180:
            return False
        if any(word in low for word in ("this is to certify", "certificate of", "supported by", "issued by")):
            return False
    return True


def extract_certificate(file_path):
    """Extract fields, but auto-register only complete, consistent structured QR records.

    OCR-only results are suggestions and always go to administrator review. This
    prevents a plausible-looking but mismatched OCR field from entering the registry.
    """
    qr = decode_qr(file_path)
    ocr = extract_ocr(file_path)
    parsed = qr.get("parsed_data") or {}
    if not isinstance(parsed, dict):
        parsed = {}
    ocr_fields = ocr.get("fields", {}) or {}

    qr_values = {
        "certificate_id": _value(parsed, "certificate_id", "credential_id", "id") or str(qr.get("certificate_id") or "").strip(),
        "recipient_name": _value(parsed, "recipient_name", "student_name", "name"),
        "institution_name": _value(parsed, "institution_name", "college_name", "college", "university", "school"),
        "student_id": _value(parsed, "student_id", "registration_number", "enrollment_number"),
        "course_name": _value(parsed, "course_name", "course", "program", "programme"),
        "issuer": _value(parsed, "issuer", "issued_by", "provider"),
        "issue_date": _value(parsed, "issue_date", "issued_at", "date_issued"),
        "credential_url": _value(parsed, "credential_url", "verification_url"),
    }

    fields = {
        "certificate_id": qr_values["certificate_id"] or _value(ocr_fields, "certificate_id"),
        "recipient_name": qr_values["recipient_name"] or _value(ocr_fields, "recipient_name", "student_name"),
        "student_id": qr_values["student_id"] or _value(ocr_fields, "student_id"),
        "institution_name": qr_values["institution_name"] or _value(ocr_fields, "institution_name"),
        "course_name": qr_values["course_name"] or _value(ocr_fields, "course_name"),
        "issuer": qr_values["issuer"] or _value(ocr_fields, "issuer"),
        "issue_date": qr_values["issue_date"] or _value(ocr_fields, "issue_date"),
        "credential_url": qr_values["credential_url"] or (qr.get("raw_data", "") if qr.get("payload_type") == "url" else ""),
    }
    fields["student_name"] = fields["recipient_name"]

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

    # Only trust structured JSON QR payloads for unattended registration.
    # Plain QR URLs generally identify a certificate but do not prove its other fields.
    if not qr.get("found") or qr.get("payload_type") != "json" or not parsed:
        review_reasons.append("No structured QR data containing the certificate details; OCR results require administrator confirmation.")

    # A disagreement between QR data and OCR is a hard stop, not an invitation to guess.
    for field in ("recipient_name", "institution_name", "course_name"):
        qr_value = qr_values.get(field, "")
        ocr_value = _value(ocr_fields, field, "student_name" if field == "recipient_name" else field)
        if qr_value and ocr_value and norm(qr_value) != norm(ocr_value):
            review_reasons.append(f"QR and OCR disagree about {field.replace('_', ' ')}.")

    # Do not allow values which resemble another field to pass as a core field.
    if fields.get("institution_name") and fields.get("course_name"):
        if norm(fields["institution_name"]) == norm(fields["course_name"]):
            review_reasons.append("College/institution and course were detected as the same value.")

    auto_approve = not review_reasons
    confidence = 100.0 if auto_approve else 0.0
    if not auto_approve:
        # This is a routing score, not a claim that OCR is accurate.
        confidence = round(sum(bool(fields.get(k)) for k in required) * 25.0, 1)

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
