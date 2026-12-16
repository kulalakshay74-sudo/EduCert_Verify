import csv
import io
import json
import os
import secrets
import shutil
from pathlib import Path
from functools import wraps

from flask import Blueprint, render_template, request, redirect, url_for, flash, session, jsonify, send_file, current_app
from werkzeug.utils import secure_filename

from .extensions import db
from .models import Certificate, VerificationLog, ImportBatch, ImportItem, AdminActivityLog
from .services.verifier import verify_certificate
from .services.qr_service import decode_qr
from .services.ocr_service import extract_ocr
from .services.import_service import extract_certificate, certificate_hash, file_hash, norm

web = Blueprint("web", __name__)
api = Blueprint("api", __name__)
UPLOAD_DIR = Path(os.getenv("UPLOAD_DIR", str(Path(__file__).resolve().parent.parent / "data" / "uploads")))
UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
ALLOWED = {"png", "jpg", "jpeg", "webp", "bmp", "pdf"}


def admin_required(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        if not session.get("admin"):
            return redirect(url_for("web.admin_login"))
        return fn(*args, **kwargs)
    return wrapper


def _record_admin_action(action, target=None, details=None, category="ACTIVITY"):
    db.session.add(AdminActivityLog(category=category, actor=session.get("admin_user", "admin"), action=action, target=str(target)[:300] if target is not None else None, details=json.dumps(details, ensure_ascii=False, default=str) if details is not None else None))

def allowed_file(name):
    return "." in name and name.rsplit(".", 1)[1].lower() in ALLOWED


def _candidate_certificate_id(qr, ocr):
    return qr.get("certificate_id") or (qr.get("parsed_data") or {}).get("certificate_id") or ocr.get("fields", {}).get("certificate_id")


def _find_certificate(cid):
    if not cid:
        return None
    exact = Certificate.query.filter_by(certificate_id=cid).first()
    if exact:
        return exact
    key = norm(cid)
    return next((c for c in Certificate.query.all() if norm(c.certificate_id) == key), None)


def _verify_file(path):
    qr = decode_qr(path)
    ocr = extract_ocr(path)
    cid = _candidate_certificate_id(qr, ocr)
    record = _find_certificate(cid)
    if record:
        return cid, verify_certificate(path, record)
    return cid, {
        "result": "UNREGISTERED", "score": 0, "qr": qr, "ocr": ocr, "registry": {}, "checks": {},
        "reasons": ["No matching certificate exists in the local issuer registry.", "An administrator must import the certificate into the registry before it can be matched."]
    }


def _save_upload(file, prefix=""):
    filename = secure_filename(file.filename)
    path = UPLOAD_DIR / f"{prefix}{secrets.token_hex(8)}_{filename}"
    file.save(path)
    return path, filename


@web.get("/")
def index():
    return render_template("index.html")


@web.post("/verify")
def verify_page():
    file = request.files.get("certificate")
    if not file or not file.filename:
        flash("Please select a certificate PDF or image.", "error")
        return redirect(url_for("web.index"))
    if not allowed_file(file.filename):
        flash("Allowed files: PDF, PNG, JPG, JPEG, WEBP, BMP.", "error")
        return redirect(url_for("web.index"))
    path, _ = _save_upload(file)
    cid, result = _verify_file(path)
    db.session.add(VerificationLog(certificate_id=cid, result=result["result"], score=result["score"], details_json=json.dumps(result)))
    db.session.commit()
    return render_template("result.html", result=result)


@web.get("/admin/login")
def admin_login():
    return render_template("admin_login.html")


@web.post("/admin/login")
def admin_login_post():
    username = request.form.get("username", "")
    password = request.form.get("password", "")
    if secrets.compare_digest(username, os.getenv("ADMIN_USERNAME", "admin")) and secrets.compare_digest(password, os.getenv("ADMIN_PASSWORD", "admin123")):
        session["admin"] = True
        session["admin_user"] = username
        _record_admin_action("ADMIN_LOGIN", username, {"result": "success"}, "CONTROL")
        db.session.commit()
        return redirect(url_for("web.admin"))
    _record_admin_action("ADMIN_LOGIN_FAILED", username or "unknown", {"result": "failure"}, "CONTROL")
    db.session.commit()
    flash("Invalid admin credentials.", "error")
    return redirect(url_for("web.admin_login"))


@web.post("/admin/logout")
def admin_logout():
    if session.get("admin"):
        _record_admin_action("ADMIN_LOGOUT", session.get("admin_user", "admin"), {"result": "success"}, "CONTROL")
        db.session.commit()
    session.clear()
    return redirect(url_for("web.index"))


@web.route("/admin/ocr-studio", methods=["GET", "POST"])
@admin_required
def ocr_studio():
    result = None
    filename = None
    if request.method == "POST":
        file = request.files.get("certificate")
        if not file or not file.filename:
            flash("Choose a PDF or image to run OCR analysis.", "error")
            return redirect(url_for("web.ocr_studio"))
        if not allowed_file(file.filename):
            flash("Supported formats: PDF, PNG, JPG, JPEG, WEBP and BMP.", "error")
            return redirect(url_for("web.ocr_studio"))
        path, filename = _save_upload(file, prefix="ocrstudio_")
        result = extract_ocr(path)
        if not result.get("available"):
            flash(result.get("error", "OCR could not process this file."), "error")
    return render_template("ocr_studio.html", result=result, filename=filename)


@web.get("/admin")
@admin_required
def admin():
    query = request.args.get("q", "").strip()
    status = request.args.get("status", "ALL")
    base = Certificate.query
    if query:
        like = f"%{query}%"
        from sqlalchemy import or_
        base = base.filter(or_(Certificate.certificate_id.ilike(like), Certificate.student_name.ilike(like), Certificate.recipient_name.ilike(like), Certificate.institution_name.ilike(like), Certificate.course_name.ilike(like), Certificate.issuer.ilike(like)))
    if status in {"ACTIVE", "REVOKED"}:
        base = base.filter_by(status=status)
    certificates = base.order_by(Certificate.created_at.desc()).all()
    logs = VerificationLog.query.order_by(VerificationLog.created_at.desc()).limit(15).all()
    activity_logs = AdminActivityLog.query.order_by(AdminActivityLog.created_at.desc()).limit(10).all()
    batches = ImportBatch.query.order_by(ImportBatch.created_at.desc()).limit(8).all()
    session["review_count"] = ImportItem.query.filter_by(status="NEEDS_REVIEW").count()
    stats = {
        "review": session["review_count"],
        "total": Certificate.query.count(),
        "active": Certificate.query.filter_by(status="ACTIVE").count(),
        "revoked": Certificate.query.filter_by(status="REVOKED").count(),
        "verified": VerificationLog.query.filter_by(result="VERIFIED").count(),
    }
    return render_template("admin.html", certificates=certificates, logs=logs, activity_logs=activity_logs, batches=batches, stats=stats, query=query, status=status)


@web.post("/admin/clear-data")
@admin_required
def clear_data():
    """Clear the active database registry/history and configured uploaded files."""
    confirmation = request.form.get("confirmation", "").strip()
    password = request.form.get("delete_password", "")
    expected_password = os.getenv("ADMIN_DELETE_PASSWORD", "101010")
    if not secrets.compare_digest(password, expected_password):
        _record_admin_action("CLEAR_DATA_DENIED", "all application data", {"reason": "incorrect deletion password"}, "CONTROL")
        db.session.commit()
        flash("Incorrect deletion password. No data were deleted.", "error")
        return redirect(url_for("web.admin"))
    if confirmation != "DELETE ALL DATA":
        _record_admin_action("CLEAR_DATA_DENIED", "all application data", {"reason": "confirmation phrase mismatch"}, "CONTROL")
        db.session.commit()
        flash('Data were not deleted. Type DELETE ALL DATA exactly to confirm.', "error")
        return redirect(url_for("web.admin"))

    upload_dir = Path(current_app.config["UPLOAD_DIR"]).resolve()
    database_url = db.engine.url.render_as_string(hide_password=True)

    try:
        # Delete audit/child rows before parent rows. Keep the database schema intact.
        VerificationLog.query.delete(synchronize_session=False)
        ImportItem.query.delete(synchronize_session=False)
        ImportBatch.query.delete(synchronize_session=False)
        Certificate.query.delete(synchronize_session=False)
        _record_admin_action("CLEAR_ALL_DATA", "all application data", {"result": "success"}, "CONTROL")
        db.session.commit()

        upload_dir.mkdir(parents=True, exist_ok=True)
        for child in upload_dir.iterdir():
            if child.is_symlink() or child.is_file():
                child.unlink()
            elif child.is_dir():
                shutil.rmtree(child)

        flash(f"Cleared all records and uploaded files. Active database: {database_url}", "success")
    except Exception as exc:
        db.session.rollback()
        flash(f"Could not completely clear data: {str(exc)[:200]}. Active database: {database_url}", "error")
    return redirect(url_for("web.admin"))


@web.post("/admin/import/start")
@admin_required
def bulk_import_start():
    try:
        total = int(request.form.get("total_files", "0"))
    except ValueError:
        total = 0
    limit = int(os.getenv("MAX_BULK_FILES", "100"))
    if total < 1 or total > limit:
        return jsonify({"error": f"Select between 1 and {limit} files."}), 400
    batch = ImportBatch(total_files=total)
    db.session.add(batch)
    _record_admin_action("BULK_IMPORT_STARTED", "import batch", {"total_files": total}, "ACTIVITY")
    db.session.commit()
    return jsonify({"batch_id": batch.id, "total": total})

@web.post("/admin/import/<int:batch_id>/file")
@admin_required
def bulk_import_file(batch_id):
    batch = ImportBatch.query.get_or_404(batch_id)
    if ImportItem.query.filter_by(batch_id=batch.id).count() >= batch.total_files:
        return jsonify({"error": "Import batch is already complete."}), 409
    file = request.files.get("certificate")
    if not file or not file.filename:
        return jsonify({"error": "No certificate file supplied."}), 400
    status, message, fields, cid, score, path = "FAILED", "", {}, "", 0, None
    try:
        if not allowed_file(file.filename):
            raise ValueError("Unsupported file type")
        path, original_name = _save_upload(file, prefix="registry_")
        result = extract_certificate(path)
        fields = result.get("fields", {})
        cid = fields.get("certificate_id", "")
        score = result.get("ocr", {}).get("confidence", 0)
        review_reasons = result.get("review_reasons", [])
        if not cid:
            batch.needs_review += 1
            status, message = "NEEDS_REVIEW", "Certificate ID could not be extracted. " + " ".join(review_reasons)
        elif _find_certificate(cid):
            batch.duplicates += 1
            status, message = "DUPLICATE", "Certificate ID already exists in the registry."
        elif not result.get("auto_approve", bool(result.get("qr", {}).get("found") and fields.get("recipient_name") and fields.get("institution_name") and fields.get("course_name"))):
            batch.needs_review += 1
            status, message = "NEEDS_REVIEW", "Automatic registration blocked: " + (" ".join(review_reasons) or "field validation requires administrator review.")
        else:
            values = fields.copy()
            values["certificate_hash"] = certificate_hash(values)
            values["source_file_hash"] = file_hash(path)
            values.update({"source_filename": original_name, "source_path": str(path), "extraction_method": "QR+OCR", "extraction_confidence": result.get("confidence", 0), "ocr_confidence": score, "raw_ocr": result.get("ocr", {}).get("text", ""), "extraction_version": "3.0", "status": "ACTIVE"})
            db.session.add(Certificate(**values))
            batch.imported += 1
            status, message = "IMPORTED", "Validated structured QR certificate added to the registry."
    except Exception as exc:
        batch.failed += 1
        message = str(exc)[:490]
    db.session.add(ImportItem(batch_id=batch.id, filename=secure_filename(file.filename) or file.filename, certificate_id=cid or None, status=status, message=message, extracted_json=json.dumps(fields, ensure_ascii=False), ocr_confidence=score, source_path=str(path) if path else None))
    db.session.commit()
    processed = ImportItem.query.filter_by(batch_id=batch.id).count()
    return jsonify({"batch_id": batch.id, "total": batch.total_files, "processed": processed, "percent": round(processed * 100 / batch.total_files), "status": status, "filename": file.filename, "message": message, "counts": {"imported": batch.imported, "duplicates": batch.duplicates, "needs_review": batch.needs_review, "failed": batch.failed}})

@web.post("/admin/import")
@admin_required
def bulk_import():
    files = [f for f in request.files.getlist("certificates") if f and f.filename]
    max_files = int(os.getenv("MAX_BULK_FILES", "100"))
    if not files:
        flash("Select one or more certificate files.", "error")
        return redirect(url_for("web.admin"))
    if len(files) > max_files:
        flash(f"Maximum {max_files} certificates per batch.", "error")
        return redirect(url_for("web.admin"))

    batch = ImportBatch(total_files=len(files))
    db.session.add(batch)
    db.session.flush()

    for file in files:
        item_status = "FAILED"
        message = ""
        extracted = {}
        cid = ""
        ocr_score = 0
        path = None
        try:
            if not allowed_file(file.filename):
                raise ValueError("Unsupported file type")
            path, original_name = _save_upload(file, prefix="registry_")
            result = extract_certificate(path)
            ocr_score = result.get("ocr", {}).get("confidence", 0)
            extracted = result["fields"]
            cid = extracted.get("certificate_id", "")
            review_reasons = result.get("review_reasons", [])
            if not cid:
                batch.needs_review += 1
                item_status = "NEEDS_REVIEW"
                message = "Certificate ID could not be extracted. " + " ".join(review_reasons)
            else:
                existing = _find_certificate(cid)
                if existing:
                    batch.duplicates += 1
                    item_status = "DUPLICATE"
                    message = f"Already registered as {existing.certificate_id}."
                elif not result.get("auto_approve", bool(result.get("qr", {}).get("found") and extracted.get("recipient_name") and extracted.get("institution_name") and extracted.get("course_name"))):
                    batch.needs_review += 1
                    item_status = "NEEDS_REVIEW"
                    message = "Automatic registration blocked: " + (" ".join(review_reasons) or "field validation requires administrator review.")
                else:
                    values = extracted.copy()
                    values["certificate_hash"] = certificate_hash(values)
                    values["source_file_hash"] = file_hash(path)
                    values["extraction_version"] = "3.0"
                    values.update({
                        "source_filename": original_name,
                        "source_path": str(path),
                        "extraction_method": "QR+OCR",
                        "extraction_confidence": result["confidence"],
                        "ocr_confidence": result.get("ocr", {}).get("confidence", 0),
                        "raw_ocr": result.get("ocr", {}).get("text", ""),
                        "status": "ACTIVE",
                    })
                    db.session.add(Certificate(**values))
                    batch.imported += 1
                    item_status = "IMPORTED"
                    message = "Validated structured QR certificate added to the registry."
        except Exception as exc:
            batch.failed += 1
            message = str(exc)[:490]
        db.session.add(ImportItem(batch_id=batch.id, filename=file.filename, certificate_id=cid or None, status=item_status, message=message, extracted_json=json.dumps(extracted), ocr_confidence=ocr_score, source_path=str(path) if path else None))

    db.session.commit()
    flash(f"Bulk import complete: {batch.imported} imported, {batch.duplicates} duplicates, {batch.needs_review} need review, {batch.failed} failed.", "success")
    return redirect(url_for("web.admin"))


@web.get("/admin/certificates/<int:cert_id>/edit")
@admin_required
def edit_certificate(cert_id):
    cert = Certificate.query.get_or_404(cert_id)
    return render_template("edit_certificate.html", cert=cert)

@web.post("/admin/certificates/<int:cert_id>/edit")
@admin_required
def update_certificate(cert_id):
    cert = Certificate.query.get_or_404(cert_id)
    fields = ("certificate_id", "student_name", "recipient_name", "student_id", "institution_name", "course_name", "issuer", "issue_date", "internship_period", "grade", "supporting_organization", "signatories", "credential_url", "status")
    before = {field: getattr(cert, field) for field in fields}
    cid = request.form.get("certificate_id", "").strip()
    if not cid:
        flash("Certificate ID is required.", "error")
        return redirect(url_for("web.edit_certificate", cert_id=cert.id))
    duplicate = _find_certificate(cid)
    if duplicate and duplicate.id != cert.id:
        flash("That certificate ID is already used by another record.", "error")
        return redirect(url_for("web.edit_certificate", cert_id=cert.id))
    recipient = request.form.get("recipient_name", "").strip()
    cert.certificate_id = cid
    cert.recipient_name = recipient or None
    cert.student_name = recipient or "Unknown"
    for field in ("student_id", "institution_name", "issue_date", "internship_period", "grade", "supporting_organization", "signatories", "credential_url"):
        setattr(cert, field, request.form.get(field, "").strip() or None)
    for field in ("course_name", "issuer"):
        setattr(cert, field, request.form.get(field, "").strip() or "Unknown")
    requested_status = request.form.get("status", cert.status).strip()
    if requested_status in {"ACTIVE", "REVOKED"}: cert.status = requested_status
    cert.certificate_hash = certificate_hash({field: getattr(cert, field) for field in ("certificate_id", "student_name", "recipient_name", "student_id", "institution_name", "course_name", "issuer", "issue_date", "internship_period", "grade", "supporting_organization", "signatories", "credential_url")})
    after = {field: getattr(cert, field) for field in fields}
    changes = {field: {"from": before[field], "to": after[field]} for field in fields if before[field] != after[field]}
    _record_admin_action("CERTIFICATE_EDITED", cert.certificate_id, changes, "CONTROL")
    db.session.commit()
    flash("Certificate updated. Changes were recorded in the admin log.", "success")
    return redirect(url_for("web.admin"))

@web.get("/admin/activity")
@admin_required
def admin_activity():
    entries = AdminActivityLog.query.order_by(AdminActivityLog.created_at.desc()).limit(500).all()
    return render_template("activity_log.html", entries=entries)

@web.post("/admin/certificates/<int:cert_id>/reprocess")
@admin_required
def reprocess(cert_id):
    cert = Certificate.query.get_or_404(cert_id)
    if not cert.source_path or not Path(cert.source_path).exists():
        flash("Original uploaded file is no longer available. The persistent registry record was kept.", "error")
        return redirect(url_for("web.admin"))
    result = extract_certificate(cert.source_path)
    fields = result["fields"]
    if fields.get("certificate_id") and norm(fields["certificate_id"]) != norm(cert.certificate_id):
        flash("Re-extraction found a different certificate ID; record was not overwritten.", "error")
        return redirect(url_for("web.admin"))
    cert.student_name = fields.get("student_name") or cert.student_name
    cert.recipient_name = fields.get("recipient_name") or cert.recipient_name or cert.student_name
    cert.institution_name = fields.get("institution_name") or cert.institution_name
    cert.student_id = fields.get("student_id") or cert.student_id
    cert.course_name = fields.get("course_name") or cert.course_name
    cert.issuer = fields.get("issuer") or cert.issuer
    cert.issue_date = fields.get("issue_date") or cert.issue_date
    cert.credential_url = fields.get("credential_url") or cert.credential_url
    cert.extraction_confidence = result["confidence"]
    cert.ocr_confidence = result["ocr"].get("confidence", 0)
    cert.extraction_version = "2.0"
    cert.raw_ocr = result["ocr"].get("text", "")
    db.session.commit()
    flash(f"Re-extracted {cert.certificate_id}: recipient and institution fields refreshed.", "success")
    return redirect(url_for("web.admin"))

@web.post("/admin/certificates/<int:cert_id>/revoke")
@admin_required
def revoke(cert_id):
    c = Certificate.query.get_or_404(cert_id)
    c.status = "REVOKED"
    _record_admin_action("CERTIFICATE_REVOKED", c.certificate_id, {"status": "REVOKED"}, "CONTROL")
    db.session.commit()
    flash(f"Certificate {c.certificate_id} revoked.", "success")
    return redirect(url_for("web.admin"))


@web.post("/admin/certificates/<int:cert_id>/activate")
@admin_required
def activate(cert_id):
    c = Certificate.query.get_or_404(cert_id)
    c.status = "ACTIVE"
    _record_admin_action("CERTIFICATE_ACTIVATED", c.certificate_id, {"status": "ACTIVE"}, "CONTROL")
    db.session.commit()
    flash(f"Certificate {c.certificate_id} activated.", "success")
    return redirect(url_for("web.admin"))


@web.post("/admin/review/reprocess-all")
@admin_required
def review_reprocess_all():
    """Re-run the current extraction rules against pending items and import only reliable results."""
    pending = ImportItem.query.filter_by(status="NEEDS_REVIEW").order_by(ImportItem.id.asc()).all()
    imported = duplicates = still_review = unavailable = 0

    for item in pending:
        if not item.source_path or not Path(item.source_path).exists():
            unavailable += 1
            still_review += 1
            continue
        try:
            result = extract_certificate(item.source_path)
            fields = result.get("fields", {})
            cid = (fields.get("certificate_id") or "").strip()
            item.extracted_json = json.dumps({
                "fields": fields,
                "review_reasons": result.get("review_reasons", []),
                "raw_ocr": result.get("ocr", {}).get("text", ""),
            }, ensure_ascii=False)
            item.ocr_confidence = result.get("ocr", {}).get("confidence", 0)

            if not cid or not result.get("auto_approve"):
                item.message = "Still needs review: " + (" ".join(result.get("review_reasons", [])) or "required fields are incomplete or uncertain.")
                still_review += 1
                continue

            existing = _find_certificate(cid)
            if existing:
                item.status = "DUPLICATE"
                item.certificate_id = cid
                item.message = f"Already registered as {existing.certificate_id}."
                duplicates += 1
                batch = db.session.get(ImportBatch, item.batch_id)
                if batch and batch.needs_review:
                    batch.needs_review = max(0, batch.needs_review - 1)
                if batch:
                    batch.duplicates += 1
                continue

            values = fields.copy()
            values["certificate_hash"] = certificate_hash(values)
            values["source_file_hash"] = file_hash(item.source_path)
            values.update({
                "source_filename": item.filename,
                "source_path": item.source_path,
                "extraction_method": "QR+OCR" if result.get("qr", {}).get("found") else "OCR",
                "extraction_confidence": result.get("confidence", 0),
                "ocr_confidence": result.get("ocr", {}).get("confidence", 0),
                "raw_ocr": result.get("ocr", {}).get("text", ""),
                "extraction_version": "3.1",
                "status": "ACTIVE",
            })
            db.session.add(Certificate(**values))
            item.status = "IMPORTED"
            item.certificate_id = cid
            item.message = "Automatically registered after successful reprocessing with the updated extraction rules."
            batch = db.session.get(ImportBatch, item.batch_id)
            if batch:
                batch.needs_review = max(0, batch.needs_review - 1)
                batch.imported += 1
            imported += 1
        except Exception as exc:
            item.message = f"Reprocessing error: {str(exc)[:350]}"
            still_review += 1

    _record_admin_action("REVIEW_QUEUE_REPROCESSED", "pending review items", {
        "checked": len(pending), "imported": imported, "duplicates": duplicates,
        "still_review": still_review, "unavailable_files": unavailable,
    }, "ACTIVITY")
    db.session.commit()
    flash(
        f"Reprocessing complete: {imported} imported, {duplicates} duplicates, "
        f"{still_review} still need review ({unavailable} original files unavailable).",
        "success" if imported or duplicates else "error",
    )
    return redirect(url_for("web.review_dashboard"))


@web.get("/admin/review")
@admin_required
def review_dashboard():
    items = ImportItem.query.filter_by(status="NEEDS_REVIEW").order_by(ImportItem.created_at.desc()).all()
    stats = {
        "pending": len(items),
        "total": ImportItem.query.filter_by(status="NEEDS_REVIEW").count(),
        "imported": ImportItem.query.filter_by(status="IMPORTED").count(),
        "duplicates": ImportItem.query.filter_by(status="DUPLICATE").count(),
        "failed": ImportItem.query.filter_by(status="FAILED").count(),
    }
    return render_template("review.html", items=items, stats=stats)


@web.post("/admin/review/<int:item_id>/reextract")
@admin_required
def review_reextract(item_id):
    item = ImportItem.query.get_or_404(item_id)
    if item.status != "NEEDS_REVIEW":
        flash("This review item is no longer pending.", "error")
        return redirect(url_for("web.review_dashboard"))
    if not item.source_path or not Path(item.source_path).exists():
        flash("Original uploaded file is unavailable. Keep the item for manual follow-up.", "error")
        return redirect(url_for("web.review_dashboard"))
    result = extract_certificate(item.source_path)
    item.extracted_json = json.dumps({"fields": result.get("fields", {}), "review_reasons": result.get("review_reasons", []), "raw_ocr": result.get("ocr", {}).get("text", "")}, ensure_ascii=False)
    item.ocr_confidence = result.get("ocr", {}).get("confidence", 0)
    item.message = f"Re-extracted. OCR confidence {item.ocr_confidence:.1f}%; extraction confidence {result['confidence']}%."
    if result["fields"].get("certificate_id"):
        item.certificate_id = result["fields"]["certificate_id"]
        flash("Certificate ID was found. Review it and approve/register.", "success")
    else:
        item.message = "Certificate ID is still missing after re-extraction."
        flash("Still needs review: certificate ID could not be extracted.", "error")
    db.session.commit()
    return redirect(url_for("web.review_dashboard"))


@web.post("/admin/review/<int:item_id>/approve")
@admin_required
def review_approve(item_id):
    item = ImportItem.query.get_or_404(item_id)
    if item.status != "NEEDS_REVIEW":
        flash("This review item is no longer pending.", "error")
        return redirect(url_for("web.review_dashboard"))

    try:
        stored = json.loads(item.extracted_json or "{}")
        if not isinstance(stored, dict): stored = {}
    except (TypeError, ValueError):
        stored = {}
    extracted = stored.get("fields", stored)
    if not isinstance(extracted, dict): extracted = {}

    cid = request.form.get("certificate_id", "").strip() or str(extracted.get("certificate_id") or item.certificate_id or "").strip()
    recipient = request.form.get("recipient_name", "").strip() or str(extracted.get("recipient_name") or extracted.get("student_name") or "").strip()
    student_id = request.form.get("student_id", "").strip() or str(extracted.get("student_id") or "").strip()
    institution = request.form.get("institution_name", "").strip() or str(extracted.get("institution_name") or "").strip()
    course = request.form.get("course_name", "").strip() or str(extracted.get("course_name") or "").strip()
    issuer = request.form.get("issuer", "").strip() or str(extracted.get("issuer") or "").strip()
    issue_date = request.form.get("issue_date", "").strip() or str(extracted.get("issue_date") or "").strip()
    internship_period = request.form.get("internship_period", "").strip() or str(extracted.get("internship_period") or "").strip()
    grade = request.form.get("grade", "").strip() or str(extracted.get("grade") or "").strip()
    supporting_organization = request.form.get("supporting_organization", "").strip() or str(extracted.get("supporting_organization") or "").strip()
    signatories = request.form.get("signatories", "").strip() or str(extracted.get("signatories") or "").strip()
    credential_url = request.form.get("credential_url", "").strip() or str(extracted.get("credential_url") or "").strip()
    missing = [label for label, value in (("student/recipient name", recipient), ("college/institution", institution), ("course/program", course)) if not value or value.lower() in {"unknown", "n/a", "none", "null", "-"}]
    if missing:
        flash("Please correct these required fields before accepting: " + ", ".join(missing) + ".", "error")
        return redirect(url_for("web.review_dashboard"))

    if not cid:
        flash("Certificate ID is required before registration.", "error")
        return redirect(url_for("web.review_dashboard"))
    if not item.source_path or not Path(item.source_path).exists():
        flash("Original uploaded file is unavailable; cannot safely register it.", "error")
        return redirect(url_for("web.review_dashboard"))

    existing = _find_certificate(cid)
    if existing:
        flash(f"Certificate ID {cid} is already registered as {existing.certificate_id}.", "error")
        return redirect(url_for("web.review_dashboard"))

    # Keep both name fields aligned so existing registry views remain compatible.
    values = dict(extracted)
    values.update({
        "certificate_id": cid,
        "student_name": recipient,
        "recipient_name": recipient,
        "student_id": student_id or None,
        "institution_name": institution or None,
        "course_name": course,
        "issuer": issuer or "Unknown",
        "issue_date": issue_date or None,
        "internship_period": internship_period or None,
        "grade": grade or None,
        "supporting_organization": supporting_organization or None,
        "signatories": signatories or None,
        "credential_url": credential_url or None,
    })

    try:
        qr = decode_qr(item.source_path)
        values["certificate_hash"] = certificate_hash(values)
        values["source_file_hash"] = file_hash(item.source_path)
        values.update({
            "source_filename": item.filename,
            "source_path": item.source_path,
            "extraction_method": "QR+OCR" if qr.get("found") else "OCR",
            "extraction_confidence": 100,
            "ocr_confidence": item.ocr_confidence or 0,
            "extraction_version": "3.1",
            "raw_ocr": stored.get("raw_ocr", "") if isinstance(stored, dict) else "",
            "status": "ACTIVE",
        })
        db.session.add(Certificate(**values))
        _record_admin_action("REVIEW_APPROVED", cid, {"recipient_name": recipient, "student_id": student_id, "institution_name": institution}, "ACTIVITY")
        item.certificate_id = cid
        item.extracted_json = json.dumps(values, ensure_ascii=False)
        item.status = "IMPORTED"
        item.message = "Reviewed, corrected and approved by administrator."
        db.session.commit()
        flash(f"{cid} corrected and registered successfully.", "success")
    except Exception as exc:
        db.session.rollback()
        flash(f"Registration failed: {str(exc)[:250]}", "error")
    return redirect(url_for("web.review_dashboard"))


@web.post("/admin/review/<int:item_id>/dismiss")
@admin_required
def review_dismiss(item_id):
    item = ImportItem.query.get_or_404(item_id)
    item.status = "DISMISSED"
    item.message = "Dismissed by administrator."
    _record_admin_action("REVIEW_DISMISSED", item.filename, {"item_id": item.id}, "CONTROL")
    db.session.commit()
    flash(f"{item.filename} removed from the active review queue.", "success")
    return redirect(url_for("web.review_dashboard"))


@web.get("/admin/imports/<int:batch_id>")
@admin_required
def import_details(batch_id):
    batch = ImportBatch.query.get_or_404(batch_id)
    items = ImportItem.query.filter_by(batch_id=batch.id).order_by(ImportItem.id.desc()).all()
    return render_template("import_details.html", batch=batch, items=items)


@web.get("/admin/export.csv")
@admin_required
def export_csv():
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(["Certificate ID", "Recipient Name", "College / Institution", "Student ID", "Course", "Issuer", "Supporting Organization", "Signatories", "Issue Date", "Internship / Course Duration", "Awarded Grade", "Credential URL", "Status", "OCR Confidence", "Extraction Confidence", "Source File", "Created At"])
    for c in Certificate.query.order_by(Certificate.created_at.desc()).all():
        writer.writerow([c.certificate_id, c.recipient_name or c.student_name, c.institution_name or "", c.student_id or "", c.course_name, c.issuer, c.supporting_organization or "", c.signatories or "", c.issue_date or "", c.internship_period or "", c.grade or "", c.credential_url or "", c.status, c.ocr_confidence or 0, c.extraction_confidence, c.source_filename or "", c.created_at])
    return send_file(io.BytesIO(output.getvalue().encode("utf-8-sig")), mimetype="text/csv", as_attachment=True, download_name="educert_registry.csv")


@api.get("/health")
def health():
    return jsonify({"status": "ok", "service": "EduCert Verify API"})


@api.post("/verify")
def api_verify():
    file = request.files.get("certificate")
    if not file or not file.filename:
        return jsonify({"error": "multipart field 'certificate' is required"}), 400
    if not allowed_file(file.filename):
        return jsonify({"error": "unsupported file type; use PDF/PNG/JPG/JPEG/WEBP/BMP"}), 400
    path, _ = _save_upload(file, prefix="api_")
    cid, result = _verify_file(path)
    db.session.add(VerificationLog(certificate_id=cid, result=result["result"], score=result["score"], details_json=json.dumps(result)))
    db.session.commit()
    return jsonify(result)


@api.get("/certificates/<certificate_id>")
def certificate_lookup(certificate_id):
    c = _find_certificate(certificate_id)
    if not c:
        return jsonify({"found": False}), 404
    return jsonify({"found": True, "certificate": {
        "certificate_id": c.certificate_id, "student_name": c.student_name, "recipient_name": c.recipient_name or c.student_name, "institution_name": c.institution_name, "student_id": c.student_id,
        "course_name": c.course_name, "issuer": c.issuer, "issue_date": c.issue_date,
        "internship_period": c.internship_period, "grade": c.grade,
        "supporting_organization": c.supporting_organization, "signatories": c.signatories,
        "credential_url": c.credential_url, "status": c.status, "certificate_hash": c.certificate_hash,
        "extraction_confidence": c.extraction_confidence, "ocr_confidence": c.ocr_confidence,
    }})
