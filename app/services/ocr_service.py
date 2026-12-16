import re
import cv2

try:
    import pytesseract
except Exception:
    pytesseract = None

from .document_service import get_image_paths

FIELD_PATTERNS = {
    "certificate_id": [
        r"certificate\s*(?:id|no|number)\s*[:#-]?\s*([A-Z0-9][A-Z0-9-]{7,})",
        r"credential\s*(?:id|no|number)\s*[:#-]?\s*([A-Z0-9][A-Z0-9-]{7,})",
    ],
    "student_id": [r"student\s*(?:id|no|number)\s*[:#-]?\s*([A-Z0-9][A-Z0-9-]{5,})"],
    "recipient_name": [
        r"(?:recipient|recipient\s*name|student\s*name)\s*[:\-]?\s*([A-Za-z][A-Za-z .'-]{2,})"
    ],
    "institution_name": [
        r"(?:institution|institution\s*name|college|college\s*name|university|school)\s*[:\-]?\s*([A-Za-z0-9][A-Za-z0-9 &.,'()\/-]{3,})"
    ],
    # Course names must follow an explicit field label on the same line.
    # "Internship" is document content/title wording, not a reliable field label.
    "course_name": [
        r"(?im)^\s*(?:course(?:\s*name)?|program(?:me)?(?:\s*name)?|certification)\s*[:\-]\s*([^\r\n]{4,})$"
    ],
    "issue_date": [
        r"(?:issue\s*date|date\s*of\s*issue|issued)\s*[:\-]?\s*([0-9]{1,4}[-/.][0-9]{1,2}[-/.][0-9]{1,4}|[A-Za-z]+\s+[0-9]{1,2},?\s+[0-9]{4})"
    ],
}


def _clean_line(line):
    return re.sub(r"\s+", " ", line).strip(" |:;,-")


def _extract_fields(text):
    fields = {}
    for field, patterns in FIELD_PATTERNS.items():
        for pattern in patterns:
            match = re.search(pattern, text, flags=re.I)
            if match:
                value = _clean_line(match.group(1))
                if value:
                    fields[field] = value
                    break

    lines = [_clean_line(x) for x in text.splitlines() if _clean_line(x)]
    lower_lines = [x.lower() for x in lines]

    # Issuer: prefer explicit issuer/supporting-organization wording.
    for line in lines:
        low = line.lower()
        if "supported by" in low:
            value = _clean_line(re.sub(r".*supported by", "", line, flags=re.I))
            if value:
                fields.setdefault("issuer", value)
        elif "issued by" in low:
            value = _clean_line(re.sub(r".*issued by", "", line, flags=re.I))
            if value:
                fields.setdefault("issuer", value)

    if "issuer" not in fields:
        hits = [line for line in lines if any(x in line.lower() for x in ["eduskills", "celonis", "microsoft", "aws", "google", "oracle"])]
        if hits:
            joined = " ".join(hits).lower()
            if "celonis" in joined and "eduskills" in joined:
                fields["issuer"] = "Celonis / EduSkills"
            elif "eduskills" in joined:
                fields["issuer"] = "EduSkills"
            elif "celonis" in joined:
                fields["issuer"] = "Celonis"

    # Certificate ID fallback.
    if "certificate_id" not in fields:
        m = re.search(r"certificate\s*id\s*[:#-]?\s*([A-Za-z0-9_-]{8,})", text, re.I)
        if m:
            fields["certificate_id"] = m.group(1).strip()

    # Structured certificate layout fallback used by many academic certificates:
    # "This is to certify that" -> recipient -> institution -> completion/course.
    for i, line in enumerate(lines):
        if "certify that" in line.lower():
            if i + 1 < len(lines):
                candidate = lines[i + 1]
                if 1 <= len(candidate.split()) <= 6 and not _is_noise(candidate):
                    fields.setdefault("recipient_name", candidate)
            if i + 2 < len(lines):
                candidate = lines[i + 2]
                if _looks_like_institution(candidate):
                    fields.setdefault("institution_name", candidate)

    # Alternative layout: certificate title followed directly by recipient and institution.
    # Search nearby lines rather than assuming a fixed number of subtitle lines.
    if "recipient_name" not in fields:
        for i, line in enumerate(lines):
            if "certificate of" not in line.lower():
                continue
            for candidate_index in range(i + 1, min(i + 5, len(lines))):
                candidate = lines[candidate_index]
                if _looks_like_institution(candidate) or _is_noise(candidate):
                    continue
                if 1 <= len(candidate.split()) <= 6 and re.search(r"[A-Za-z]", candidate):
                    fields["recipient_name"] = candidate
                    if candidate_index + 1 < len(lines) and _looks_like_institution(lines[candidate_index + 1]):
                        fields.setdefault("institution_name", lines[candidate_index + 1])
                    break
            if "recipient_name" in fields:
                break

    if "institution_name" not in fields:
        for line in lines:
            if _looks_like_institution(line):
                fields["institution_name"] = line
                break

    # A title containing "internship" is not itself a course field.
    if fields.get("course_name", "").lower() in {"this is to certify that", "certificate", "certificate of virtual internship", "internship certificate"}:
        fields.pop("course_name", None)

    # Prefer the first meaningful line after completion wording. Course names
    # often do not contain generic words such as "course" or "training".
    if "course_name" not in fields:
        for i, line in enumerate(lines):
            low = line.lower()
            if "successfully completed" in low:
                # Handle text appearing after the completion phrase on the same line.
                same_line = re.split(r"successfully completed(?: the)?(?: course| internship| program(?:me)?)?", line, flags=re.I)
                if len(same_line) > 1:
                    inline_candidate = _clean_line(same_line[-1])
                    # Ignore completion duration fragments such as "8-weeks";
                    # the actual course title is normally on the following line.
                    is_duration = bool(re.fullmatch(
                        r"(?:for\s+)?\d+\s*[- ]?\s*(?:weeks?|months?|days?)",
                        inline_candidate,
                        flags=re.I,
                    ))
                    if (
                        len(inline_candidate) >= 4
                        and not _is_noise(inline_candidate)
                        and not is_duration
                    ):
                        fields["course_name"] = inline_candidate
                if "course_name" not in fields:
                    for candidate in lines[i + 1:i + 8]:
                        candidate_low = candidate.lower()
                        if (
                            len(candidate) >= 4
                            and (not _is_noise(candidate) or "internship" in candidate_low)
                            and not any(k in candidate_low for k in ["during ", "duration", "supported by", "certificate id", "student id", "siemens", "eduskills"])
                            and not re.search(r"\b(?:20\d{2}|jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)\b", candidate_low)
                        ):
                            fields["course_name"] = candidate
                            break
                if "course_name" in fields:
                    break

    # A period such as "During June - August 2026" is not an issue date.
    for line in lines:
        if re.search(r"\b(?:during|duration|internship\s+period|training\s+period|from)\b", line, re.I):
            if re.search(r"\b20\d{2}\b", line):
                fields.setdefault("internship_period", line)
                break

    # Only explicit issue-date labels qualify as an issue date.
    if "issue_date" not in fields:
        for line in lines:
            match = re.search(r"(?:issue\s*date|date\s*of\s*issue|issued\s*on)\s*[:\-]?\s*(.+)$", line, re.I)
            if match:
                fields["issue_date"] = _clean_line(match.group(1))
                break

    # Do not mistake a printed grading legend (O/E/A/B/C...) for the
    # student's awarded grade. Accept only a single explicit awarded-grade label.
    for line in lines:
        match = re.search(r"\b(?:grade\s*(?:awarded)?|awarded\s*grade|final\s*grade)\s*[:\-]\s*([A-F][+\-]?|O|E)\b", line, re.I)
        if match and not re.search(r"\b(?:90\s*[-–]\s*100|80\s*[-–]\s*89|70\s*[-–]\s*79|60\s*[-–]\s*69)\b", line):
            fields["grade"] = match.group(1).upper()
            break

    # This certificate family places the provider branding/signatories in the
    # lower section. Keep issuer and supporting organization separate.
    joined_lower = "\n".join(lines).lower()
    if "eduskills" in joined_lower:
        fields.setdefault("issuer", "EduSkills")
    for line in lines:
        if re.search(r"siemens\s+industry\s+software", line, re.I):
            fields.setdefault("supporting_organization", _clean_line(line))
            break

    # Capture names adjacent to common signatory designations without treating
    # their employer/office titles as issuer names.
    signatories = []
    for i, line in enumerate(lines):
        low = line.lower()
        if any(term in low for term in ("head - strategy", "chief coordinating officer", "chief executive officer")) and i > 0:
            candidate = lines[i - 1]
            if len(candidate.split()) <= 5 and not _is_noise(candidate):
                signatories.append(candidate)
    if signatories:
        fields["signatories"] = "; ".join(dict.fromkeys(signatories))

    # Small OCR normalization for the common AI label where Tesseract reads capital I as l.
    if fields.get("course_name", "").startswith("Al "):
        fields["course_name"] = "AI " + fields["course_name"][3:]

    # Backward-compatible aliases.
    if fields.get("recipient_name") and not fields.get("student_name"):
        fields["student_name"] = fields["recipient_name"]
    return fields


def _is_noise(value):
    low = value.lower()
    return any(k in low for k in ["internship", "student id", "certificate id", "srinivas institute", "has successfully"])


def _looks_like_institution(value):
    low = value.lower()
    markers = ["institute", "institution", "college", "university", "school", "academy", "technical", "technology"]
    return 1 <= len(value.split()) <= 12 and any(m in low for m in markers)


def extract_ocr(file_path):
    """Extract certificate text with one Tesseract pass per page."""
    if pytesseract is None:
        return {"available": False, "text": "", "fields": {}, "error": "pytesseract is not installed."}
    try:
        image_paths = get_image_paths(file_path)
    except Exception as exc:
        return {"available": False, "text": "", "fields": {}, "error": str(exc)}

    page_results, all_text, combined_fields = [], [], {}
    for page_number, image_path in enumerate(image_paths, start=1):
        image = cv2.imread(str(image_path))
        if image is None:
            continue
        try:
            # Grayscale is much cheaper than denoising + adaptive thresholding.
            gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)
            height, width = gray.shape[:2]
            # Avoid feeding huge scans to Tesseract; keep enough pixels for small text.
            longest = max(height, width)
            if longest > 2200:
                scale = 2200 / longest
                gray = cv2.resize(gray, (max(1, int(width * scale)), max(1, int(height * scale))), interpolation=cv2.INTER_AREA)

            # image_to_data returns recognized words, positions and confidence in a single OCR run.
            data = pytesseract.image_to_data(
                gray,
                output_type=pytesseract.Output.DICT,
                config="--oem 1 --psm 6",
            )
        except Exception as exc:
            return {"available": False, "text": "", "fields": {}, "error": f"Tesseract unavailable: {exc}"}

        line_words = {}
        word_scores = []
        scored_words = []
        for index, (raw_word, raw_conf) in enumerate(zip(data.get("text", []), data.get("conf", []))):
            word = (raw_word or "").strip()
            try:
                score = float(raw_conf)
            except (TypeError, ValueError):
                score = -1
            if not word:
                continue
            line_key = (
                data.get("block_num", [0] * len(data.get("text", [])))[index],
                data.get("par_num", [0] * len(data.get("text", [])))[index],
                data.get("line_num", [index] * len(data.get("text", [])))[index],
            )
            line_words.setdefault(line_key, []).append(word)
            if score >= 0:
                word_scores.append(score)
                scored_words.append({"word": word, "confidence": round(score, 1)})

        text = "\n".join(" ".join(words) for words in line_words.values())
        page_confidence = round(sum(word_scores) / len(word_scores), 1) if word_scores else 0.0
        fields = _extract_fields(text)
        field_confidence = {}
        for key, value in fields.items():
            value_tokens = {token.lower() for token in re.findall(r"[A-Za-z0-9]+", str(value)) if len(token) > 1}
            matches = [item["confidence"] for item in scored_words if item["word"].lower().strip(".,:;()") in value_tokens]
            field_confidence[key] = round(sum(matches) / len(matches), 1) if matches else page_confidence
        all_text.append(text)
        combined_fields.update({k: v for k, v in fields.items() if v})
        page_results.append({
            "page": page_number, "fields": fields, "field_confidence": field_confidence,
            "confidence": page_confidence, "words_detected": len(word_scores),
            "word_count": len(text.split()),
        })

    if not all_text:
        return {"available": False, "text": "", "fields": {}, "error": "No readable certificate pages found."}
    total_words = sum(page["words_detected"] for page in page_results)
    overall_confidence = round(
        sum(page["confidence"] * page["words_detected"] for page in page_results) / total_words, 1
    ) if total_words else 0.0
    combined_field_confidence = {}
    for page in page_results:
        combined_field_confidence.update(page["field_confidence"])
    return {
        "available": True,
        "text": "\n\n--- PAGE BREAK ---\n\n".join(all_text),
        "fields": combined_fields,
        "pages": page_results,
        "confidence": overall_confidence,
        "field_confidence": combined_field_confidence,
        "words_detected": total_words,
        "pages_processed": len(page_results),
        "pipeline": [
            {"name": "Document loading", "status": "complete"},
            {"name": "Image preprocessing", "status": "complete"},
            {"name": "Text recognition", "status": "complete"},
            {"name": "Field extraction", "status": "complete"},
            {"name": "Confidence analysis", "status": "complete"},
        ],
    }
