"""
Comprehensive End-to-End Route, Link, and Template Auditor
Gynaecological Oncology Database - Kidwai Memorial Institute of Oncology
"""

import os
import sys
import django

os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'gynae_oncology.settings')
django.setup()

from django.test import Client
from django.contrib.auth.models import User
from django.urls import reverse

from patients.models import Patient
from clinical.models import Encounter, EncounterType, ClinicalHistory, Diagnosis
from radiotherapy.models import EBRTCourse, BrachyCourse
from systemic.models import NACTCourse, ConcurrentChemoCourse, AdjuvantChemoCourse
from investigations.models import BloodInvestigation, PathologyInvestigation, ImagingInvestigation, MolecularInvestigation
from followup.models import FollowUpStatus
from core.models import Role, AppSetting
import core.backup_service as bs


def run_full_audit():
    print("=" * 80)
    print("STARTING FULL APPLICATION ROUTE & LINK VERIFICATION AUDIT")
    print("=" * 80)

    # 1. Setup Test Users
    admin_user = User.objects.filter(is_superuser=True).first()
    if not admin_user:
        admin_user = User.objects.create_superuser('audit_admin', 'audit@example.com', 'auditpass123')

    # Fetch Representative Clinical Fixtures from the Database (seed inside isolated DB if empty)
    from datetime import date
    pt = Patient.objects.filter(soft_deleted=False).first()
    if not pt:
        pt = Patient.objects.create(mr_no="ROUTE-ISO-001", pt_name="Route Audit Test", sex="Female", date_of_registration=date(2026, 1, 1), phone="9999999999")
    mr_no = pt.mr_no
    print(f"Using baseline patient MR No: {mr_no} ({pt.pt_name})")

    enc = Encounter.objects.filter(soft_deleted=False).first()
    if not enc:
        enc = Encounter.objects.create(
            patient=pt,
            encounter_type=EncounterType.objects.first(),
            encounter_date=date(2026, 1, 2),
        )
    encounter_id = enc.clinical_id
    enc_mr_no = enc.patient.mr_no

    ebrt = EBRTCourse.objects.filter(soft_deleted=False).first()
    if not ebrt:
        ebrt = EBRTCourse.objects.create(patient=pt)
    ebrt_id = ebrt.ebrt_course_id
    ebrt_mr_no = ebrt.patient.mr_no

    brachy = BrachyCourse.objects.filter(soft_deleted=False).first()
    if not brachy:
        brachy = BrachyCourse.objects.create(patient=pt, linked_ebrt_course=ebrt)
    brachy_id = brachy.brachy_course_id
    brachy_mr_no = brachy.patient.mr_no

    nact = NACTCourse.objects.filter(soft_deleted=False).first()
    if not nact:
        nact = NACTCourse.objects.create(patient=pt)
    nact_id = nact.nact_course_id
    nact_mr_no = nact.patient.mr_no

    conc = ConcurrentChemoCourse.objects.filter(soft_deleted=False).first()
    if not conc:
        conc = ConcurrentChemoCourse.objects.create(patient=pt, linked_ebrt_course=ebrt)
    conc_id = conc.conc_chemo_course_id
    conc_mr_no = conc.patient.mr_no

    adj = AdjuvantChemoCourse.objects.filter(soft_deleted=False).first()
    if not adj:
        adj = AdjuvantChemoCourse.objects.create(patient=pt)
    adj_id = adj.adjuvant_course_id
    adj_mr_no = adj.patient.mr_no

    blood = BloodInvestigation.objects.first()
    if not blood:
        blood = BloodInvestigation.objects.create(patient=pt, test_date=date(2026, 1, 2))
    blood_id = blood.blood_id
    blood_mr_no = blood.patient.mr_no

    path = PathologyInvestigation.objects.first()
    if not path:
        path = PathologyInvestigation.objects.create(patient=pt, path_date=date(2026, 1, 2))
    path_id = path.path_id
    path_mr_no = path.patient.mr_no

    img = ImagingInvestigation.objects.first()
    if not img:
        from investigations.models import ImagingType
        img = ImagingInvestigation.objects.create(
            patient=pt,
            imaging_date=date(2026, 1, 2),
            imaging_type=ImagingType.objects.first(),
        )
    img_id = img.imaging_id
    img_mr_no = img.patient.mr_no

    fu = FollowUpStatus.objects.first()
    if not fu:
        fu = FollowUpStatus.objects.create(patient=pt, follow_up_date=date(2026, 2, 1))
    fu_id = fu.follow_up_status_id
    fu_mr_no = fu.patient.mr_no

    role = Role.objects.first()
    role_id = role.role_id if role else 1

    # Ensure at least one backup exists for download route test
    backups = bs.list_backups()
    if not backups:
        b_res = bs.create_backup(notes="Audit verification backup")
        backup_filename = b_res['filename']
    else:
        backup_filename = backups[0]['filename']

    # 2. Comprehensive Route Matrix (Route Name, args, kwargs, expected_statuses, label)
    routes_to_test = [
        # --- Authentication & Dashboard ---
        ('dashboard', [], {}, [200], "Home Dashboard"),
        ('patient_dashboard', [mr_no], {}, [200], "Patient Dashboard (specific)"),
        ('patient_dashboard_alt', [mr_no], {}, [200], "Patient Dashboard Alt"),
        ('login', [], {}, [200, 302], "Login View"),

        # --- Patient Demographics ---
        ('patient_register', [], {}, [200], "Patient Registration Form"),
        ('patient_search', [], {}, [200], "Patient Search View"),
        ('patient_edit', [mr_no], {}, [200], "Patient Edit Demographics"),
        ('patient_summary', [mr_no], {}, [200], "Patient Summary View"),
        ('patient_summary_pdf', [mr_no], {}, [200], "Patient Summary PDF Export"),

        # --- Clinical Examinations & IBS Diagram ---
        ('history_detail', [mr_no], {}, [200], "Clinical History Detail Form"),
        ('examination_detail', [mr_no, 'baseline'], {}, [200], "Baseline Physical Examination"),
        ('examination_detail', [mr_no, 'pre-brachy'], {}, [200], "Pre-Brachy Physical Examination"),
        ('examination_detail', [mr_no, 'post-nact'], {}, [200], "Post-NACT Physical Examination"),
        ('examination_pdf', [enc_mr_no, 'baseline'], {}, [200], "Clinical Examination PDF Export"),
        ('ibs_diagram', [encounter_id], {}, [200], "Interactive Pelvic IBS SVG Diagram"),

        # --- Radiotherapy ---
        ('radiotherapy_hub', [mr_no], {}, [200], "Radiotherapy Hub"),
        ('ebrt_add', [mr_no], {}, [200], "EBRT Course Add Form"),
        ('ebrt_edit', [ebrt_mr_no, ebrt_id], {}, [200, 302], "EBRT Course Edit Form"),
        ('brachy_add', [mr_no], {}, [200], "Brachytherapy Course Add Form"),
        ('brachy_edit', [brachy_mr_no, brachy_id], {}, [200, 302], "Brachytherapy Course Edit Form"),
        ('ebrt_router', [mr_no], {}, [302], "EBRT Router (Smart Direct)"),
        ('brachy_router', [mr_no], {}, [302], "Brachytherapy Router (Smart Direct)"),
        ('api_applicator_rules_all', [], {}, [200], "API Applicator Rules (All)"),
        ('applicator_rules_admin', [], {}, [200], "Applicator Rules Admin Dashboard"),

        # --- Systemic Chemotherapy ---
        ('systemic_hub', [mr_no], {}, [200], "Systemic Chemotherapy Hub"),
        ('nact_add', [mr_no], {}, [200], "NACT Course Add Form"),
        ('nact_edit', [nact_mr_no, nact_id], {}, [200, 302], "NACT Course Edit Form"),
        ('concurrent_add', [mr_no], {}, [200], "Concurrent Chemo Add Form"),
        ('concurrent_edit', [conc_mr_no, conc_id], {}, [200, 302], "Concurrent Chemo Edit Form"),
        ('adjuvant_add', [mr_no], {}, [200], "Adjuvant Chemo Add Form"),
        ('adjuvant_edit', [adj_mr_no, adj_id], {}, [200, 302], "Adjuvant Chemo Edit Form"),
        ('nact_router', [mr_no], {}, [302], "NACT Router (Smart Direct)"),
        ('adjuvant_router', [mr_no], {}, [302], "Adjuvant Router (Smart Direct)"),

        # --- Investigations ---
        ('investigations_hub', [mr_no], {}, [200], "Investigations Hub"),
        ('blood_add', [mr_no], {}, [200], "Blood Investigation Add Form"),
        ('blood_edit', [blood_mr_no, blood_id], {}, [200, 302], "Blood Investigation Edit Form"),
        ('pathology_add', [mr_no], {}, [200], "Pathology Investigation Add Form"),
        ('pathology_edit', [path_mr_no, path_id], {}, [200, 302], "Pathology Investigation Edit Form"),
        ('imaging_add', [mr_no], {}, [200], "Imaging Investigation Add Form"),
        ('imaging_edit', [img_mr_no, img_id], {}, [200, 302], "Imaging Investigation Edit Form"),
        ('molecular_add', [mr_no], {}, [200], "Molecular Investigation Add Form"),

        # --- Follow-Up ---
        ('followup_list', [mr_no], {}, [200], "Follow-Up Visits List"),
        ('followup_add', [mr_no], {}, [200], "Follow-Up Visit Add Form"),
        ('followup_edit', [fu_mr_no, fu_id], {}, [200, 302], "Follow-Up Visit Edit Form"),

        # --- Analytical Export Engine ---
        ('export_data', [], {}, [200], "Export Center Dialog"),

        # --- Administration & RBAC ---
        ('user_list', [], {}, [200], "User Accounts Directory"),
        ('user_create', [], {}, [200], "Create User Account Form"),
        ('user_edit', [admin_user.id], {}, [200], "Edit User Account Form"),
        ('role_dashboard', [], {}, [200], "Roles & Privileges Dashboard"),
        ('role_create', [], {}, [200], "Create Role Form"),
        ('role_edit', [role_id], {}, [200], "Edit Role Form"),

        # --- Dropdown & Lookup Tables Manager ---
        ('lookup_manager_default', [], {}, [200], "Lookup Manager Default"),
        ('lookup_manager', ['primary_site'], {}, [200], "Lookup Manager: Primary Site"),
        ('lookup_manager', ['histology'], {}, [200], "Lookup Manager: Histology"),
        ('lookup_manager', ['ecog'], {}, [200], "Lookup Manager: ECOG Scores"),
        ('lookup_manager', ['ebrt_technique'], {}, [200], "Lookup Manager: EBRT Techniques"),
        ('lookup_manager', ['treatment_centres'], {}, [200], "Lookup Manager: Treatment Centres"),
        ('lookup_manager', ['chemo_agents'], {}, [200], "Lookup Manager: Chemo Agents"),
        ('lookup_manager', ['chemo_regimens'], {}, [200], "Lookup Manager: Chemo Regimens"),
        ('lookup_manager', ['imaging_types'], {}, [200], "Lookup Manager: Imaging Types"),

        # --- Backup & Non-Destructive Restore Engine ---
        ('backup_manager', [], {}, [200], "Backup & Restore Manager Dashboard"),
        ('backup_download', [backup_filename], {}, [200], "Backup Download Archive Attachment"),
    ]

    client = Client()
    client.force_login(admin_user)

    print(f"\nAuditing {len(routes_to_test)} critical views and reverse routes...")
    passed = 0
    failed = 0

    for route_name, args, kwargs, expected_statuses, label in routes_to_test:
        try:
            url = reverse(route_name, args=args, kwargs=kwargs)
        except Exception as e:
            print(f"  ❌ FAIL: Reverse failed for '{route_name}' ({label}): {e}")
            failed += 1
            continue

        try:
            response = client.get(url, follow=False)
            if response.status_code in expected_statuses:
                print(f"  ✓ PASS: [{response.status_code}] {label} ({url})")
                passed += 1
            else:
                print(f"  ❌ FAIL: [{response.status_code}] {label} ({url}) - Expected {expected_statuses}")
                failed += 1
        except Exception as e:
            print(f"  ❌ EXCEPTION: {label} ({url}) -> {type(e).__name__}: {e}")
            failed += 1

    print("\n" + "=" * 80)
    print(f"AUDIT SUMMARY: {passed} PASSED, {failed} FAILED (Total tested: {len(routes_to_test)})")
    print("=" * 80)

    assert failed == 0, f"Audit failed with {failed} errors!"
    print("ALL ROUTES, VIEWS, TEMPLATES, AND REVERSE LINKS VERIFIED CLEAN! ✓✓✓")


if __name__ == '__main__':
    from core.isolated_test_env import isolated_test_database
    with isolated_test_database(load_lookups=True) as tmp_backup_dir:
        bs.set_backup_destination_folder(tmp_backup_dir)
        run_full_audit()
