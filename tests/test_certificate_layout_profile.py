from app.services.ocr_service import _extract_fields


def test_virtual_internship_layout_extracts_identity_and_duration_separately():
    text = """
    Certificate of Virtual Internship
    This is to certify that
    Omkar T
    Srinivas Institute of Technology
    has successfully completed the 8-weeks
    Data Science Master Virtual Internship
    During June - August 2026
    Supported By
    SIEMENS
    Siemens Industry Software (India) Pvt. Ltd
    EduSkills
    Gaurav Pai
    Head - Strategy and Operations
    Dr. Buddha Chandrasekhar
    Chief Coordinating Officer (CCO)
    Shubhajit Jagadev
    Chief Executive Officer (CEO)
    Certificate ID : 4d7fa7c4dbe2d97f99b6
    Student ID: STU697a10a3a14381769607331
    GRADE - O (Outstanding):90-100 | E (Excellent):80-89
    """
    fields = _extract_fields(text)

    assert fields["recipient_name"] == "Omkar T"
    assert fields["institution_name"] == "Srinivas Institute of Technology"
    assert fields["course_name"] == "Data Science Master Virtual Internship"
    assert fields["certificate_id"] == "4d7fa7c4dbe2d97f99b6"
    assert fields["student_id"] == "STU697a10a3a14381769607331"
    assert "June - August 2026" in fields["internship_period"]
    assert "issue_date" not in fields
    assert "grade" not in fields
    assert fields["issuer"] == "EduSkills"
    assert "siemens" in fields["supporting_organization"].lower()


def test_explicit_issue_date_and_awarded_grade_are_extracted():
    fields = _extract_fields("""
    Student Name: Asha Rao
    College: North Valley Institute
    Course: Python Programming
    Certificate ID: CERT-2026-001
    Issue Date: 16 December 2026
    Awarded Grade: A
    """)
    assert fields["issue_date"] == "16 December 2026"
    assert fields["grade"] == "A"


def test_internship_title_does_not_capture_student_name_as_course():
    fields = _extract_fields("""
    Certificate of Virtual Internship
    Akshay
    Srinivas Institute of Technology
    has successfully completed the 10-weeks
    Zero Trust Cloud Security Virtual Internship
    During January - March 2026
    Certificate ID: 44348b9019832ddb03f5
    Student ID: STU69748ed416d031769246420
    """)
    assert fields["recipient_name"] == "Akshay"
    assert fields["institution_name"] == "Srinivas Institute of Technology"
    assert fields["course_name"] == "Zero Trust Cloud Security Virtual Internship"


def test_internship_word_in_heading_does_not_capture_next_line():
    fields = _extract_fields("""
    Internship Certificate
    Riya Sharma
    Green Valley College
    Successfully completed the course
    Cloud Computing Fundamentals
    """)
    assert fields.get("course_name") == "Cloud Computing Fundamentals"


def test_explicit_course_label_still_works():
    fields = _extract_fields("""
    Student Name: Asha Rao
    College: North Valley Institute
    Course: Python Programming
    """)
    assert fields["course_name"] == "Python Programming"
