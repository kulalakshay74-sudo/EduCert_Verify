"""Layout-independent certificate field extraction.

Uses Tesseract word boxes, label proximity and approved local corrections.
This is a deterministic local learner; it does not call an external AI service.
"""
import re
from collections import defaultdict

FIELD_LABELS = {
    "certificate_id": ("certificate id", "certificate no", "certificate number", "credential id", "credential no", "serial number"),
    "student_id": ("student id", "registration number", "registration no", "enrollment number", "enrolment number", "roll number"),
    "recipient_name": ("student name", "recipient name", "name of student", "awarded to", "presented to", "this is to certify that"),
    "institution_name": ("institution", "institution name", "college", "college name", "university", "school", "academy"),
    "course_name": ("course", "course name", "program", "programme", "certification", "training", "internship"),
    "issuer": ("issued by", "issuer", "issuing authority", "supported by", "organized by", "organised by"),
    "issue_date": ("issue date", "date of issue", "date issued", "issued on", "completion date"),
}
FIELD_KEYS = tuple(FIELD_LABELS)
NOISE = ("certificate of", "this is to certify", "successfully completed", "supported by", "issued by", "student id", "certificate id")


def _norm(value):
    return re.sub(r"[^a-z0-9]+", " ", str(value or "").lower()).strip()


def _valid(field, value):
    value = re.sub(r"\s+", " ", str(value or "")).strip(" :|,;.-")
    low = value.lower()
    if len(value) < 2 or len(value) > 180 or any(x in low for x in NOISE):
        return False
    if field in {"certificate_id", "student_id"}:
        return bool(re.search(r"[A-Za-z0-9]", value)) and len(value) >= (5 if field == "student_id" else 6)
    if field == "issue_date":
        return bool(re.search(r"(?:\d{1,4}[-/. ]\d{1,2}[-/. ]\d{2,4}|\b20\d{2}\b|\b(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec))", low))
    if field == "recipient_name":
        return 1 <= len(value.split()) <= 8 and not any(x in low for x in ("course", "internship", "certificate"))
    if field == "institution_name":
        return len(value.split()) <= 14
    return len(value.split()) <= 18


def _group_lines(words):
    pages = defaultdict(list)
    for w in words or []:
        if not str(w.get("text", "")).strip():
            continue
        pages[int(w.get("page", 1))].append(w)
    result = []
    for page, items in pages.items():
        items.sort(key=lambda x: (int(x.get("top", 0)), int(x.get("left", 0))))
        lines = []
        for word in items:
            cy = int(word.get("top", 0)) + int(word.get("height", 1)) / 2
            target = next((line for line in lines if abs(line["cy"] - cy) <= max(8, int(word.get("height", 12)) * 0.7)), None)
            if target is None:
                target = {"page": page, "cy": cy, "words": []}
                lines.append(target)
            target["words"].append(word)
            target["cy"] = sum(int(x.get("top", 0)) + int(x.get("height", 1)) / 2 for x in target["words"]) / len(target["words"])
        for line in lines:
            line["words"].sort(key=lambda x: int(x.get("left", 0)))
            line["text"] = " ".join(str(x.get("text", "")) for x in line["words"])
        result.extend(lines)
    return sorted(result, key=lambda x: (x["page"], x["cy"]))


def _learned_labels(examples, learned_patterns=None):
    """Learn short label phrases immediately preceding approved corrected values."""
    learned = defaultdict(set)
    for example in examples or []:
        raw = str(example.get("raw_ocr") or "")
        try:
            corrected = example.get("corrected_fields") or {}
        except Exception:
            corrected = {}
        raw_norm = _norm(raw)
        for field, value in corrected.items():
            if field not in FIELD_LABELS or not value:
                continue
            value_norm = _norm(value)
            if len(value_norm) < 3:
                continue
            pos = raw_norm.find(value_norm)
            if pos < 0:
                continue
            prefix = raw_norm[max(0, pos - 48):pos].strip()
            tokens = prefix.split()
            phrase = " ".join(tokens[-3:])
            if 1 <= len(phrase.split()) <= 3 and phrase not in {"this is to", "successfully completed"}:
                learned[field].add(phrase)
    return learned


def extract_adaptive_fields(words, text="", examples=None, learned_patterns=None):
    """Return best field candidates and explainable confidence metadata."""
    lines = _group_lines(words)
    learned = _learned_labels(examples, learned_patterns)
    labels = {field: tuple(dict.fromkeys(tuple(FIELD_LABELS[field]) + tuple(learned.get(field, ())))) for field in FIELD_KEYS}
    candidates = defaultdict(list)

    for li, line in enumerate(lines):
        line_words = line["words"]
        line_text = line["text"]
        low = _norm(line_text)
        for field, aliases in labels.items():
            for alias in aliases:
                alias_norm = _norm(alias)
                if not alias_norm or alias_norm not in low:
                    continue
                # Locate the anchor's last matching word, then collect text to its right.
                tokens = low.split()
                alias_tokens = alias_norm.split()
                start = next((i for i in range(len(tokens) - len(alias_tokens) + 1) if tokens[i:i + len(alias_tokens)] == alias_tokens), None)
                if start is None:
                    continue
                anchor_right = int(line_words[min(start + len(alias_tokens) - 1, len(line_words)-1)].get("left", 0)) + int(line_words[min(start + len(alias_tokens) - 1, len(line_words)-1)].get("width", 0))
                right_words = [w for w in line_words if int(w.get("left", 0)) >= anchor_right - 2]
                right_text = " ".join(str(w.get("text", "")) for w in right_words)
                value = re.sub(re.escape(alias), "", line_text, flags=re.I).strip(" :|#-")
                if not value and right_text:
                    value = right_text
                source = "same_line_label"
                geometry = 1.0
                if not value and li + 1 < len(lines):
                    nxt = lines[li + 1]
                    gap = nxt["cy"] - line["cy"]
                    if nxt["page"] == line["page"] and 0 < gap <= 90:
                        value = nxt["text"]
                        source = "below_label"
                        geometry = max(0.45, 1 - gap / 180)
                value = re.split(r"\s{2,}|[|]{1,}", value)[0].strip(" :|#-")
                if _valid(field, value):
                    scores = [float(w.get("confidence", 0)) for w in (right_words or line_words) if float(w.get("confidence", -1)) >= 0]
                    ocr_score = sum(scores) / len(scores) if scores else 45.0
                    label_score = 1.0 if alias in FIELD_LABELS[field] else 0.82
                    score = min(99.0, max(0.0, ocr_score * 0.62 + label_score * 25 + geometry * 13))
                    candidates[field].append({"value": value, "score": round(score, 1), "source": source, "label": alias})

        # Layout cues for unlabeled certificate designs.
        if "certify that" in low and li + 1 < len(lines):
            value = lines[li + 1]["text"]
            if _valid("recipient_name", value):
                candidates["recipient_name"].append({"value": value, "score": 58.0, "source": "certificate_statement", "label": "certify that"})
        if any(x in low for x in ("successfully completed", "has completed", "completed the")):
            for nxt in lines[li + 1:li + 4]:
                value = nxt["text"]
                if any(k in value.lower() for k in ("course", "training", "internship", "program", "certification")) and _valid("course_name", value):
                    candidates["course_name"].append({"value": value, "score": 60.0, "source": "completion_context", "label": "completion wording"})
                    break

    # Generic date and ID patterns are lower-priority fallbacks.
    for line in lines:
        value = line["text"]
        if "issue_date" not in candidates and _valid("issue_date", value):
            if re.search(r"\b(?:19|20)\d{2}\b", value):
                candidates["issue_date"].append({"value": value, "score": 48.0, "source": "date_pattern", "label": ""})
        if "certificate_id" not in candidates:
            m = re.search(r"\b[A-Z0-9][A-Z0-9_-]{7,}\b", value, re.I)
            if m and _valid("certificate_id", m.group(0)):
                candidates["certificate_id"].append({"value": m.group(0), "score": 42.0, "source": "identifier_pattern", "label": ""})

    fields, confidence, details = {}, {}, {}
    for field, options in candidates.items():
        # Prefer score, then the candidate with the most informative value.
        best = sorted(options, key=lambda x: (x["score"], len(x["value"])), reverse=True)[0]
        fields[field] = best["value"]
        confidence[field] = best["score"]
        details[field] = {"selected": best, "candidates": sorted(options, key=lambda x: x["score"], reverse=True)[:5]}
    if fields.get("recipient_name") and not fields.get("student_name"):
        fields["student_name"] = fields["recipient_name"]
        confidence["student_name"] = confidence.get("recipient_name", 0)
        details["student_name"] = details.get("recipient_name", {})
    return {"fields": fields, "field_confidence": confidence, "field_details": details,
            "layout": "learned-label" if learned else "label-and-spatial", "approved_examples_used": len(examples or []), "learned_patterns_used": len(learned_patterns or [])}
