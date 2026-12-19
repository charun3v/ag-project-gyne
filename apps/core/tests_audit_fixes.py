"""
Comprehensive Regression Test Suite for EQD2 Dosimetry Separation/Linking
and all 16 Clinical, Security, RBAC, Validation, SVG, Backup/Restore, and Export fixes.
"""

from datetime import date, timedelta
from io import BytesIO
import json
import os
import tempfile
import zipfile

from django.apps import apps as django_apps
from django.conf import settings
from django.contrib.auth.models import User
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client, TestCase
from django.urls import reverse
from pypdf import PdfReader

from clinical.models import (
    ClinicalHistory,
    Diagnosis,
    Encounter,
    EncounterType,
    PrimarySite,
    SVGRegion,
    SurgeryRecord,
)
from core import backup_service as bs
from core.exports import (
    get_long_data_dictionary,
    get_long_format_data,
    get_wide_data_dictionary,
    get_wide_format_data,
)
from core.models import AuditLog, Role, UserProfile
from core.recent_patients import get_user_recent_mr_nos, record_patient_opened
from documents.models import PatientDocument
from followup.apps import FollowupConfig
from followup.models import DiseaseStatus, FollowUpStatus
from investigations.models import ImagingInvestigation, ImagingSite, ImagingType
from patients.models import Patient
from patients.pdf_summary import build_patient_summary_pdf
from radiotherapy.dosimetry import (
    calculate_eqd2,
    compute_brachy_course_dosimetry,
    compute_ebrt_course_eqd2,
)
from radiotherapy.models import (
    ApplicatorType,
    BrachyCourse,
    BrachyFraction,
    BrachyImageGuidance,
    BrachySession,
    EBRTCourse,
)


def _extract_pdf_text(pdf_bytes):
    reader = PdfReader(BytesIO(pdf_bytes))
    return " ".join((" ".join(page.extract_text() or "" for page in reader.pages)).split())


class AuditFixesTestSuite(TestCase):
    def setUp(self):
        self.role_admin = Role.objects.create(
            role_id=1, role_name="Admin",
            cap_login=True, cap_view_patients=True, cap_register_patient=True,
            cap_edit_demographics=True, cap_enter_clinical=True, cap_enter_investigations=True,
            cap_enter_treatment=True, cap_enter_dosimetry=True, cap_enter_followup=True,
            cap_approve=True, cap_unlock_approved=True, cap_view_reports=True, cap_export_data=True,
            cap_manage_users=True, cap_manage_roles=True, cap_delete_records=True,
        )
        self.role_front = Role.objects.create(
            role_id=2, role_name="Front Office",
            cap_login=True, cap_view_patients=True, cap_register_patient=True,
            cap_edit_demographics=True, cap_enter_clinical=False, cap_enter_investigations=False,
            cap_enter_treatment=False, cap_enter_dosimetry=False, cap_enter_followup=False,
            cap_delete_records=False,
        )
        self.role_physics = Role.objects.create(
            role_id=3, role_name="Physics",
            cap_login=True, cap_view_patients=True, cap_enter_dosimetry=True,
            cap_view_reports=True, cap_delete_records=False,
        )
        self.role_subadmin = Role.objects.create(
            role_id=4, role_name="SubAdmin",
            cap_login=True, cap_view_patients=True, cap_enter_clinical=True,
            cap_enter_treatment=True, cap_enter_dosimetry=True, cap_delete_records=False,
        )

        self.admin_user = User.objects.create_superuser("audit_admin", "a@test.local", "StrongPass!99")
        UserProfile.objects.create(user=self.admin_user, role=self.role_admin, is_approved=True)

        self.front_user = User.objects.create_user("audit_front", "f@test.local", "FrontPass!99")
        UserProfile.objects.create(user=self.front_user, role=self.role_front, is_approved=True)

        self.physics_user = User.objects.create_user("audit_phys", "p@test.local", "PhysPass!99")
        UserProfile.objects.create(user=self.physics_user, role=self.role_physics, is_approved=True)

        self.subadmin_user = User.objects.create_user("audit_sub", "s@test.local", "SubPass!99", is_staff=True)
        UserProfile.objects.create(user=self.subadmin_user, role=self.role_subadmin, is_approved=True)

        self.patient = Patient.objects.create(
            mr_no="AUD-001",
            pt_name="Audit Test Patient",
            sex="Female",
            phone="9876543210",
            date_of_birth=date(1975, 4, 15),
            date_of_registration=date(2026, 1, 10),
        )
        self.et_base = EncounterType.objects.create(encounter_type_id=1, encounter_type_name="Baseline", display_order=1)
        self.et_postnact = EncounterType.objects.create(encounter_type_id=2, encounter_type_name="Post-NACT", display_order=2)
        self.site_cervix = PrimarySite.objects.create(site_id=1, site="Cervix", display_order=1)
        self.site_ovary = PrimarySite.objects.create(site_id=2, site="Ovary", display_order=2)
        self.applicator = ApplicatorType.objects.first() or ApplicatorType.objects.create(name="Tandem & Ovoids")
        self.guidance, _ = BrachyImageGuidance.objects.get_or_create(guidance_id=1, defaults={"guidance_name": "CT"})
        self.ds_alive_ned = DiseaseStatus.objects.create(disease_status_id=1, status_name="Alive - NED", display_order=1)
        self.ds_prog = DiseaseStatus.objects.create(disease_status_id=2, status_name="Progression / Residual Disease", display_order=2)

    # ------------------------------------------------------------------
    # Issues 1, 2, 3 & User Spec: Separate & Linked EQD2, No Fabricated Text
    # ------------------------------------------------------------------
    def test_eqd2_separate_linked_and_no_invented_text_or_zero_oars(self):
        ebrt1 = EBRTCourse.objects.create(
            patient=self.patient, course_sequence=1, total_dose_gy=50.0, total_fractions=25
        )
        ebrt2 = EBRTCourse.objects.create(
            patient=self.patient, course_sequence=2, total_dose_gy=10.0, total_fractions=5
        )
        ebrt1_dos = compute_ebrt_course_eqd2(ebrt1)
        self.assertEqual(ebrt1_dos['tumor_eqd2'], 50.0)
        self.assertEqual(ebrt1_dos['oar_eqd2'], 50.0)

        # Untagged Brachy course: Brachy EQD2 calculated, Combined MUST be None!
        bc_untagged = BrachyCourse.objects.create(
            patient=self.patient, course_sequence=1, total_fractions_planned=2, total_fractions_delivered=1
        )
        sess_u = BrachySession.objects.create(brachy_course=bc_untagged, session_number=1, session_date=date(2026, 2, 20), applicator=self.applicator, image_guidance=self.guidance)
        BrachyFraction.objects.create(
            brachy_session=sess_u, overall_fraction_number=1,
            dose_delivered_gy=7.0, hrctv_d90_gy=8.0,
            bladder_dose_2cc_gy=5.5, rectum_dose_2cc_gy=None, sigmoid_dose_2cc_gy=None,
        )
        dos_u = compute_brachy_course_dosimetry(bc_untagged)
        self.assertFalse(dos_u['is_linked'])
        self.assertIsNotNone(dos_u['brachy_tumor_eqd2'])
        self.assertIsNone(dos_u['combined_tumor_eqd2'])
        # Missing OARs stay None (not 0) and raise missing OAR warnings
        self.assertIsNone(dos_u['brachy_rectum_eqd2'])
        self.assertIsNone(dos_u['brachy_sigmoid_eqd2'])
        self.assertTrue(dos_u['has_missing_oar'])
        self.assertIn('Rectum 2cc missing', " | ".join(dos_u['oar_warnings']))

        # Tag Brachy course specifically to EBRT #1 -> combines ONLY EBRT #1 + Brachy (not EBRT #2!)
        bc_untagged.linked_ebrt_course = ebrt1
        bc_untagged.save()
        dos_linked = compute_brachy_course_dosimetry(bc_untagged)
        self.assertTrue(dos_linked['is_linked'])
        expected_brachy_t = round(calculate_eqd2(8.0, 1, 10.0), 1)
        self.assertEqual(dos_linked['brachy_tumor_eqd2'], expected_brachy_t)
        self.assertAlmostEqual(dos_linked['combined_tumor_eqd2'], round(50.0 + expected_brachy_t, 1), places=1)
        self.assertIsNone(dos_linked['combined_rectum_eqd2'])

        # Check Hub UI & PDF do NOT fabricate defaults when fields blank
        c = Client()
        c.force_login(self.admin_user)
        hub_resp = c.get(reverse('radiotherapy_hub', args=[self.patient.mr_no]))
        self.assertEqual(hub_resp.status_code, 200)
        self.assertContains(hub_resp, "Not recorded")
        self.assertNotContains(hub_resp, "45.0 Gy")

        pdf_text = _extract_pdf_text(build_patient_summary_pdf(self.patient).getvalue())
        self.assertIn("EBRT #1 (Alone): Tumour 50.0 Gy10", pdf_text)
        self.assertIn("Combined (EBRT #1 + Brachy #1)", pdf_text)
        self.assertNotIn("3DCRT", pdf_text)
        self.assertNotIn("Whole Pelvis", pdf_text)
        self.assertNotIn("HDR Ir-192", pdf_text)
        self.assertNotIn("Point A", pdf_text)
        # Rectum 2cc unrecorded must NOT display 0.0 Gy in Physical Totals
        self.assertIn("Rectum 2cc: Not recorded", pdf_text)

        # Ensure empty EBRT does not assume 45/25 in Brachy Form
        ebrt_blank = EBRTCourse.objects.create(patient=self.patient, course_sequence=3)
        self.assertFalse(compute_ebrt_course_eqd2(ebrt_blank)['has_dose'])

    # ------------------------------------------------------------------
    # Issue 4: Startup Death Data Preservation
    # ------------------------------------------------------------------
    def test_startup_does_not_erase_death_records(self):
        fu = FollowUpStatus.objects.create(
            patient=self.patient, follow_up_date=date(2026, 5, 1),
            disease_status=self.ds_alive_ned,
            death_reported=True, date_of_death=date(2026, 4, 25),
            performance_notes="Disease progression documented",
        )
        cfg = django_apps.get_app_config('followup')
        cfg.ready()
        fu.refresh_from_db()
        self.assertTrue(fu.death_reported)
        self.assertEqual(fu.date_of_death, date(2026, 4, 25))
        self.assertEqual(fu.performance_notes, "Disease progression documented")

    # ------------------------------------------------------------------
    # Issues 5 & 6: Backup & Non-Destructive Multi-Visit Restore / No Dupes
    # ------------------------------------------------------------------
    def test_backup_restore_multi_visit_merge_remapping_and_no_duplication(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            enc1 = Encounter.objects.create(patient=self.patient, encounter_type=self.et_base, encounter_date=date(2026, 1, 15))
            enc2 = Encounter.objects.create(patient=self.patient, encounter_type=self.et_postnact, encounter_date=date(2026, 2, 15), examination_findings="Visit 2")
            ClinicalHistory.objects.create(patient=self.patient, snapshot_date=date(2026, 1, 15), diabetic=True)
            ClinicalHistory.objects.create(patient=self.patient, snapshot_date=date(2026, 2, 15), hypertension=True)
            Diagnosis.objects.create(patient=self.patient, primary_site=self.site_cervix, date_of_diagnosis=date(2026, 1, 12), is_current=True, diagnosis_sequence=1)
            Diagnosis.objects.create(patient=self.patient, primary_site=self.site_ovary, date_of_diagnosis=date(2026, 2, 1), is_current=False, diagnosis_sequence=2)
            FollowUpStatus.objects.create(patient=self.patient, encounter=enc2, follow_up_date=date(2026, 6, 1), disease_status=self.ds_alive_ned)
            ebrt = EBRTCourse.objects.create(patient=self.patient, course_sequence=1, total_dose_gy=45.0, total_fractions=25)
            bc = BrachyCourse.objects.create(patient=self.patient, course_sequence=1, linked_ebrt_course=ebrt)
            sess = BrachySession.objects.create(brachy_course=bc, session_number=1, session_date=date(2026, 3, 1), applicator=self.applicator, image_guidance=self.guidance, clinical_encounter=enc2)
            BrachyFraction.objects.create(brachy_session=sess, overall_fraction_number=1, dose_delivered_gy=7.0)
            # Soft-deleted brachy course must NOT be dumped or re-imported
            BrachyCourse.objects.create(patient=self.patient, course_sequence=99, soft_deleted=True)

            bs.set_backup_destination_folder(tmpdir)
            res = bs.create_backup(notes="Test multi-visit")
            self.assertTrue(res['success'])

            with zipfile.ZipFile(res['filepath'], 'r') as zf:
                dump = json.loads(zf.read('data.json').decode('utf-8'))
            self.assertEqual(len(dump.get('radiotherapy.brachycourse', [])), 1)

            # Clear enc2 findings & verify re-import merges cleanly without duplicating any records
            enc2.examination_findings = ""
            enc2.save()
            imp = bs.import_backup_archive(res['filepath'], skip_safety_backup=True)
            self.assertTrue(imp['success'], imp['errors'])

            self.assertEqual(Patient.objects.filter(mr_no=self.patient.mr_no).count(), 1)
            self.assertEqual(Encounter.objects.filter(patient=self.patient).count(), 2)
            self.assertEqual(ClinicalHistory.objects.filter(patient=self.patient).count(), 2)
            self.assertEqual(Diagnosis.objects.filter(patient=self.patient).count(), 2)
            self.assertEqual(BrachyCourse.objects.filter(patient=self.patient, soft_deleted=False).count(), 1)
            self.assertEqual(BrachySession.objects.filter(brachy_course__patient=self.patient).count(), 1)
            self.assertEqual(BrachyFraction.objects.filter(brachy_session__brachy_course__patient=self.patient).count(), 1)

            enc2.refresh_from_db()
            self.assertEqual(enc2.examination_findings, "Visit 2")
            fu = FollowUpStatus.objects.get(patient=self.patient)
            self.assertEqual(fu.encounter_id, enc2.clinical_id)
            self.assertEqual(BrachyCourse.objects.get(patient=self.patient, soft_deleted=False).linked_ebrt_course_id, ebrt.ebrt_course_id)

            # Corrupt zip without data.json/sqlite -> reports failure
            bad_zip = os.path.join(tmpdir, "bad.zip")
            with zipfile.ZipFile(bad_zip, 'w') as zf:
                zf.writestr('dummy.txt', 'x')
            bad_imp = bs.import_backup_archive(bad_zip, skip_safety_backup=True)
            self.assertFalse(bad_imp['success'])

    # ------------------------------------------------------------------
    # Issue 7: RBAC Enforcement & Approval Locks
    # ------------------------------------------------------------------
    def test_rbac_and_approval_locks(self):
        bc = BrachyCourse.objects.create(patient=self.patient, course_sequence=1, is_approved=True, approval_locked=True)
        sess = BrachySession.objects.create(brachy_course=bc, session_number=1, session_date=date(2026, 3, 1), applicator=self.applicator, image_guidance=self.guidance)
        fx = BrachyFraction.objects.create(brachy_session=sess, overall_fraction_number=1, dose_delivered_gy=7.0)

        # Front Office cannot save a brachy application dose
        c_front = Client()
        c_front.force_login(self.front_user)
        resp = c_front.post(
            reverse('brachy_application_edit', args=[self.patient.mr_no, bc.brachy_course_id, sess.brachy_session_id, fx.brachy_fraction_id]),
            {'dose_delivered_gy': '70.0'}
        )
        self.assertEqual(resp.status_code, 302)
        fx.refresh_from_db()
        self.assertEqual(fx.dose_delivered_gy, 7.0)

        # Even Physics cannot edit an approved/locked brachy course
        c_phys = Client()
        c_phys.force_login(self.physics_user)
        resp2 = c_phys.post(
            reverse('brachy_application_edit', args=[self.patient.mr_no, bc.brachy_course_id, sess.brachy_session_id, fx.brachy_fraction_id]),
            {'dose_delivered_gy': '8.5'}
        )
        self.assertEqual(resp2.status_code, 302)
        fx.refresh_from_db()
        self.assertEqual(fx.dose_delivered_gy, 7.0)

        # SubAdmin (is_staff=True, cap_delete_records=False) cannot delete EBRT
        ebrt = EBRTCourse.objects.create(patient=self.patient, course_sequence=1)
        c_sub = Client()
        c_sub.force_login(self.subadmin_user)
        c_sub.post(reverse('ebrt_delete', args=[self.patient.mr_no, ebrt.ebrt_course_id]))
        ebrt.refresh_from_db()
        self.assertFalse(ebrt.soft_deleted)

    # ------------------------------------------------------------------
    # Issue 8: Pelvic Diagram Left/Right Posterior Mapping
    # ------------------------------------------------------------------
    def test_pelvic_svg_posterior_cervix_mapping(self):
        import importlib
        mig = importlib.import_module('clinical.migrations.0004_alter_clinicalhistory_alcohol_and_more')
        # Seed buggy pre-fix Lt row and verify migration fixes Lt and inserts Rt
        SVGRegion.objects.create(svg_region_id=1, region_code='Cx_Ax_Post_Lt', display_label='Cervix Axial - Post - Rt')
        mig.fix_svg_cervix_posterior_labels(django_apps, None)

        lt = SVGRegion.objects.filter(region_code='Cx_Ax_Post_Lt').first()
        rt = SVGRegion.objects.filter(region_code='Cx_Ax_Post_Rt').first()
        self.assertIsNotNone(lt)
        self.assertIsNotNone(rt)
        self.assertEqual(lt.display_label, 'Cervix Axial - Post - Lt')
        self.assertEqual(rt.display_label, 'Cervix Axial - Post - Rt')

        root_dir = os.path.dirname(os.path.dirname(os.path.dirname(__file__)))
        with open(os.path.join(root_dir, 'static', 'svg', 'ibs_clinical.svg'), 'r', encoding='utf-8') as f:
            svg_text = f.read()
        self.assertIn('inkscape:label="Cx_Ax_Post_Lt"', svg_text)
        self.assertIn('inkscape:label="Cx_Ax_Post_Rt"', svg_text)
        with open(os.path.join(root_dir, 'templates', 'clinical', 'svg_content.html'), 'r', encoding='utf-8') as f:
            html_svg_text = f.read()
        self.assertIn('inkscape:label="Cx_Ax_Post_Lt"', html_svg_text)
        self.assertIn('inkscape:label="Cx_Ax_Post_Rt"', html_svg_text)
        with open(os.path.join(root_dir, 'static', 'js', 'ibs_diagram.js'), 'r', encoding='utf-8') as f:
            js_text = f.read()
        self.assertIn('Cx_Ax_Post_Rt', js_text)
        with open(os.path.join(root_dir, 'apps', 'core', 'fixtures', 'reference_lookups.json'), 'r', encoding='utf-8') as f:
            fx_text = f.read()
        self.assertIn('Cervix Axial - Post - Lt', fx_text)
        self.assertIn('Cervix Axial - Post - Rt', fx_text)

    # ------------------------------------------------------------------
    # Issue 9: Validation (Future DOB, Extreme/Non-numeric Dose, Planned Future EBRT)
    # ------------------------------------------------------------------
    def test_clinical_validation_and_planned_ebrt_future_start(self):
        c = Client()
        c.force_login(self.admin_user)

        # Reject DOB in 2090
        r_dob = c.post(reverse('patient_register'), {
            'mr_no': 'FUT-001', 'pt_name': 'Future DOB', 'sex': 'Female', 'phone': '9876543210',
            'date_of_birth': '2090-01-01', 'date_of_registration': '2026-06-01',
        })
        self.assertEqual(r_dob.status_code, 200)
        self.assertFalse(Patient.objects.filter(mr_no='FUT-001').exists())

        # Reject case-variant duplicate MR No & non-digit phone "zz"
        r_dup = c.post(reverse('patient_register'), {
            'mr_no': 'aud-001', 'pt_name': 'Dup MR', 'sex': 'Female', 'phone': '9876543210',
        })
        self.assertEqual(r_dup.status_code, 200)
        self.assertEqual(Patient.objects.filter(mr_no__iexact='aud-001').count(), 1)

        r_zz = c.post(reverse('patient_register'), {
            'mr_no': 'ZZ-001', 'pt_name': 'Bad Phone', 'sex': 'Female', 'phone': 'zz',
        })
        self.assertEqual(r_zz.status_code, 200)
        self.assertFalse(Patient.objects.filter(mr_no='ZZ-001').exists())

        # Reject 4500 Gy, non-numeric 'abc', 'nan', 45/25#@9, and 120 Gy / 1# without 500
        for bad_dose, bad_fx, bad_dpf in [
            ('4500', '25', ''),
            ('abc', '25', ''),
            ('nan', '25', ''),
            ('45', '25', '9'),
            ('120', '1', ''),
        ]:
            resp = c.post(reverse('ebrt_add', args=[self.patient.mr_no]), {
                'total_dose_gy': bad_dose,
                'total_fractions': bad_fx,
                'dose_per_fraction_gy': bad_dpf,
                'simulation_date': '2026-02-01',
                'treatment_status': 'COMPLETED',
            })
            self.assertIn(resp.status_code, (200, 302))
            self.assertEqual(EBRTCourse.objects.filter(patient=self.patient).count(), 0)

        # Allow PLANNED EBRT with future simulation & start date
        fut_sim = (date.today() + timedelta(days=7)).isoformat()
        fut_start = (date.today() + timedelta(days=14)).isoformat()
        fut_end = (date.today() + timedelta(days=49)).isoformat()
        r_plan = c.post(reverse('ebrt_add', args=[self.patient.mr_no]), {
            'total_dose_gy': '50.0', 'total_fractions': '25',
            'treatment_status': 'PLANNED', 'simulation_date': fut_sim,
            'ebrt_start_date': fut_start, 'ebrt_end_date': fut_end,
        })
        self.assertEqual(r_plan.status_code, 302)
        self.assertEqual(EBRTCourse.objects.filter(patient=self.patient).count(), 1)

    # ------------------------------------------------------------------
    # Issue 10: Tri-state None vs No & FollowUp No Default NED
    # ------------------------------------------------------------------
    def test_tristate_none_vs_false_and_no_ned_preselect(self):
        c = Client()
        c.force_login(self.admin_user)

        c.post(reverse('history_detail', args=[self.patient.mr_no]), {
            'snapshot_date': '2026-01-20',
            'diabetic': '1',
            'hypertension': '0',
            # hypothyroidism omitted -> should be None (not False!)
        })
        hist = ClinicalHistory.objects.get(patient=self.patient)
        self.assertIs(hist.diabetic, True)
        self.assertIs(hist.hypertension, False)
        self.assertIsNone(hist.hypothyroidism)

        fu_get = c.get(reverse('followup_add', args=[self.patient.mr_no]))
        self.assertEqual(fu_get.status_code, 200)
        self.assertIsNone(fu_get.context['default_disease_status_id'])

    # ------------------------------------------------------------------
    # Issues 11 & 16: De-identified Survival Export, True DFS & Clinical Fields
    # ------------------------------------------------------------------
    def test_survival_export_dfs_deidentification_and_new_fields(self):
        c = Client()
        c.force_login(self.admin_user)

        # Persist SurgeryRecord, CTCAE toxicity, and Brachy Point A / TRAK via views
        c.post(reverse('surgery_detail', args=[self.patient.mr_no]), {
            'surgery_date': '2026-01-25', 'procedure_name': 'Wertheim Radical Hysterectomy',
            'surgical_intent': 'Primary', 'lvsi': '1',
            'margin_status': 'Negative (R0)', 'myometrial_invasion': '< 50% (Inner Half)',
            'nodes_examined': '18', 'nodes_positive': '2',
        })
        surg = SurgeryRecord.objects.get(patient=self.patient)
        self.assertIs(surg.lvsi, True)
        self.assertEqual(surg.nodes_positive, 2)

        ebrt = EBRTCourse.objects.create(
            patient=self.patient, course_sequence=1, total_dose_gy=45.0, total_fractions=25,
            ebrt_start_date=date(2026, 2, 1), ebrt_end_date=date(2026, 3, 5), treatment_status='COMPLETED',
        )
        Diagnosis.objects.create(patient=self.patient, primary_site=self.site_cervix, date_of_diagnosis=date(2026, 1, 10), is_current=True)
        bc = BrachyCourse.objects.create(patient=self.patient, course_sequence=1, linked_ebrt_course=ebrt, treatment_status='COMPLETED')
        sess = BrachySession.objects.create(brachy_course=bc, session_number=1, session_date=date(2026, 3, 15), applicator=self.applicator, image_guidance=self.guidance)
        BrachyFraction.objects.create(
            brachy_session=sess, overall_fraction_number=1, dose_delivered_gy=7.0,
            hrctv_d90_gy=7.5, point_a_dose_gy=6.8, trak_gy_m2=0.0041,
            bladder_dose_2cc_gy=5.0, rectum_dose_2cc_gy=4.0, sigmoid_dose_2cc_gy=3.5,
        )

        # Follow-up showing Progression/Residual at 2026-06-15 + CTCAE GI G3 / GU G2
        c.post(reverse('followup_add', args=[self.patient.mr_no]), {
            'follow_up_date': '2026-06-15',
            'disease_status_id': str(self.ds_prog.disease_status_id),
            'ctcae_gi_grade': '3', 'ctcae_gu_grade': '2',
        })
        fu = FollowUpStatus.objects.get(patient=self.patient)
        self.assertEqual((fu.ctcae_gi_grade, fu.ctcae_gu_grade), (3, 2))

        qs = Patient.objects.filter(mr_no=self.patient.mr_no)
        w_headers, w_rows = get_wide_format_data(qs)
        dw_headers, dw_rows = get_wide_data_dictionary()
        self.assertNotIn('patient_name', w_headers)
        self.assertNotIn('date_of_birth', w_headers)
        self.assertEqual(len(w_headers), len(dw_rows))

        row_map = dict(zip(w_headers, w_rows[0]))
        self.assertEqual(row_map['dfs_status'], 1)  # Progression counts as DFS failure
        self.assertEqual(row_map['residual_or_progressive_disease'], 1)
        self.assertEqual(row_map['recurrence_detected'], 0)  # Residual disease != recurrence
        # DFS index = brachy end (2026-03-15), NOT diagnosis (2026-01-10) -> (2026-06-15 - 2026-03-15) = 92 days!
        self.assertEqual(row_map['dfs_days'], 92)
        self.assertEqual(row_map['surgery_lvsi'], 1)
        self.assertEqual(row_map['surgery_nodes_positive'], 2)
        self.assertEqual(row_map['max_ctcae_gi_grade'], 3)
        self.assertEqual(row_map['max_ctcae_gu_grade'], 2)
        self.assertEqual(row_map['brachy_point_a_total_gy'], 6.8)
        self.assertEqual(row_map['brachy_trak_total'], 0.0041)

        # Salvage surgery AFTER relapse must NOT reset dfs_index_date to 0 days
        SurgeryRecord.objects.create(
            patient=self.patient, procedure_name='Salvage Exenteration',
            surgical_intent='Salvage', surgery_date=date(2026, 7, 1),
        )
        _, w_rows2 = get_wide_format_data(qs)
        row_map2 = dict(zip(w_headers, w_rows2[0]))
        self.assertEqual(row_map2['dfs_days'], 92)

        # Future planned-only patient must NOT export ebrt_given=1 or future survival dates
        fut_pt = Patient.objects.create(
            mr_no='PLAN-FUT-01', pt_name='Future Plan Only', sex='Female',
            phone='9876543211', date_of_registration=date(2026, 12, 1),
        )
        EBRTCourse.objects.create(
            patient=fut_pt, course_sequence=1, total_dose_gy=50.0, total_fractions=25,
            treatment_status='PLANNED', ebrt_start_date=date(2027, 2, 1), ebrt_end_date=date(2027, 3, 10),
        )
        _, fp_rows = get_wide_format_data(Patient.objects.filter(mr_no='PLAN-FUT-01'))
        fp_map = dict(zip(w_headers, fp_rows[0]))
        self.assertEqual(fp_map['ebrt_given'], 0)
        self.assertEqual(fp_map['os_days'], 0)
        self.assertEqual(fp_map['dfs_days'], 0)

        l_headers, _ = get_long_format_data(qs)
        _, dl_rows = get_long_data_dictionary()
        self.assertNotIn('patient_name', l_headers)
        self.assertEqual(len(l_headers), len(dl_rows))

        # With include_identifiers=True, identifiers appear & match dictionary
        w_id_h, _ = get_wide_format_data(qs, include_identifiers=True)
        _, dw_id_r = get_wide_data_dictionary(include_identifiers=True)
        self.assertIn('patient_name', w_id_h)
        self.assertIn('date_of_birth', w_id_h)
        self.assertEqual(len(w_id_h), len(dw_id_r))

    # ------------------------------------------------------------------
    # Issues 12 & 13: Field Diff Audit Trail & 5-Attempt Account Lockout
    # ------------------------------------------------------------------
    def test_audit_diffs_and_login_lockout(self):
        c = Client()
        c.force_login(self.admin_user)
        c.post(reverse('patient_edit', args=[self.patient.mr_no]), {
            'pt_name': 'Updated Audit Name', 'sex': 'Female', 'phone': '9876543210',
            'date_of_birth': '1975-04-15', 'date_of_registration': '2026-01-10',
        })
        diff_log = AuditLog.objects.filter(table_affected='tblPtDetails', field_name='pt_name').last()
        self.assertIsNotNone(diff_log)
        self.assertEqual(diff_log.old_value, 'Audit Test Patient')
        self.assertEqual(diff_log.new_value, 'Updated Audit Name')

        # Diagnosis & stage edits log field-level old/new values
        diag = Diagnosis.objects.create(patient=self.patient, primary_site=self.site_cervix, stage_text='IIB', date_of_diagnosis=date(2026, 1, 10), is_current=True)
        c.post(reverse('diagnosis_edit', args=[self.patient.mr_no, diag.diagnosis_id]), {
            'diagnosis_id': str(diag.diagnosis_id),
            'primary_site_id': str(self.site_cervix.site_id),
            'date_of_diagnosis': '2026-01-10',
            'stage_text': 'IIIB',
            'is_current': '1',
        })
        diag_log = AuditLog.objects.filter(table_affected='tblDiagnosis', field_name='stage_text').last()
        self.assertIsNotNone(diag_log)
        self.assertEqual(diag_log.old_value, 'IIB')
        self.assertEqual(diag_log.new_value, 'IIIB')

        # 5 wrong passwords lock out audit_front
        c_anon = Client()
        for _ in range(5):
            c_anon.post(reverse('login'), {'username': 'audit_front', 'password': 'WrongPassword'})
        self.assertTrue(AuditLog.objects.filter(username='audit_front', action='LOGIN_FAIL').count() >= 5)
        self.assertTrue(AuditLog.objects.filter(username='audit_front', action='LOCKOUT').exists())

        # 6th attempt with the RIGHT password must still be rejected while locked
        r_locked = c_anon.post(reverse('login'), {'username': 'audit_front', 'password': 'FrontPass!99'})
        self.assertEqual(r_locked.status_code, 200)
        self.assertNotIn('_auth_user_id', c_anon.session)

    # ------------------------------------------------------------------
    # Issue 14: Cross-DB Recent Patients Helper
    # ------------------------------------------------------------------
    def test_recent_patients_cross_db_helper(self):
        record_patient_opened(self.admin_user, self.patient.mr_no)
        mrs = get_user_recent_mr_nos(self.admin_user, limit=15)
        self.assertIn(self.patient.mr_no, mrs)

    # ------------------------------------------------------------------
    # Additional Security, Hub Read-Only, Session, Same-Day Dedup & Documents
    # ------------------------------------------------------------------
    def test_deleted_patient_404_hub_readonly_session_and_backup_sameday_docs(self):
        c = Client()
        c.force_login(self.admin_user)

        # 1. Soft-deleted patient blocked on direct links
        del_pt = Patient.objects.create(
            mr_no='DEL-001', pt_name='Deleted Pt', sex='Female',
            phone='9876543210', date_of_registration=date(2026, 1, 5), soft_deleted=True,
        )
        self.assertEqual(c.get(reverse('patient_edit', args=[del_pt.mr_no])).status_code, 404)
        self.assertEqual(c.get(reverse('patient_summary', args=[del_pt.mr_no])).status_code, 404)
        self.assertEqual(c.get(reverse('radiotherapy_hub', args=[del_pt.mr_no])).status_code, 404)

        # 2. Radiotherapy Hub GET must NOT mutate total_fractions_planned
        bc = BrachyCourse.objects.create(patient=self.patient, course_sequence=1, total_fractions_planned=3)
        sess = BrachySession.objects.create(brachy_course=bc, session_number=1, session_date=date(2026, 3, 1), applicator=self.applicator, image_guidance=self.guidance)
        for idx in range(1, 5):
            BrachyFraction.objects.create(brachy_session=sess, overall_fraction_number=idx, dose_delivered_gy=7.0)
        hub_r = c.get(reverse('radiotherapy_hub', args=[self.patient.mr_no]))
        self.assertEqual(hub_r.status_code, 200)
        bc.refresh_from_db()
        self.assertEqual(bc.total_fractions_planned, 3)
        self.assertContains(hub_r, 'Exceeds planned')

        # 3. Backup/restore preserves PatientDocument + same-day distinct Exams/Scans, and never re-deletes live patient
        Encounter.objects.create(patient=self.patient, encounter_type=self.et_base, encounter_date=date(2026, 2, 1), examination_findings='Morning Exam')
        Encounter.objects.create(patient=self.patient, encounter_type=self.et_base, encounter_date=date(2026, 2, 1), examination_findings='Afternoon Exam')
        mri_t = ImagingType.objects.create(imaging_type_id=1, imaging_type_name='MRI')
        s_pelvis = ImagingSite.objects.create(imaging_site_id=1, imaging_site_name='Pelvis')
        s_abd = ImagingSite.objects.create(imaging_site_id=2, imaging_site_name='Abdomen')
        ImagingInvestigation.objects.create(patient=self.patient, imaging_type=mri_t, imaging_site=s_pelvis, imaging_date=date(2026, 2, 2), impression='Pelvis MRI')
        ImagingInvestigation.objects.create(patient=self.patient, imaging_type=mri_t, imaging_site=s_abd, imaging_date=date(2026, 2, 2), impression='Abdomen MRI')
        doc = PatientDocument.objects.create(
            patient=self.patient, category='clinical_photo', title='Exam Photo',
            file=SimpleUploadedFile('photo.txt', b'img-bytes'), file_size_bytes=9,
        )

        with tempfile.TemporaryDirectory() as tmpdir:
            bs.set_backup_destination_folder(tmpdir)
            res = bs.create_backup(notes='Same-day and docs backup')
            self.assertTrue(res['success'])

            # Simulate importing backup that had soft_deleted=True on a now-live patient + delete one doc before re-import
            with zipfile.ZipFile(res['filepath'], 'r') as zf:
                dump = json.loads(zf.read('data.json').decode('utf-8'))
            # Add a second archive copy with stale soft_deleted=True on AUD-001 to verify live patient is protected
            stale_zip = os.path.join(tmpdir, 'stale.zip')
            dump_stale = json.loads(json.dumps(dump))
            dump_stale['patients.patient'][0]['fields']['soft_deleted'] = True
            with zipfile.ZipFile(stale_zip, 'w') as zf:
                zf.writestr('data.json', json.dumps(dump_stale))

            doc_id_before = doc.document_id
            doc.delete()
            imp = bs.import_backup_archive(res['filepath'], skip_safety_backup=True)
            self.assertTrue(imp['success'], imp['errors'])
            self.assertEqual(Encounter.objects.filter(patient=self.patient, soft_deleted=False).count(), 2)
            self.assertEqual(ImagingInvestigation.objects.filter(patient=self.patient, soft_deleted=False).count(), 2)
            self.assertTrue(PatientDocument.objects.filter(patient=self.patient, title='Exam Photo').exists())
            self.assertNotEqual(PatientDocument.objects.filter(patient=self.patient, title='Exam Photo').first().document_id, doc_id_before)

            bs.import_backup_archive(stale_zip, skip_safety_backup=True)
            self.patient.refresh_from_db()
            self.assertFalse(self.patient.soft_deleted)

        # 4. 10-minute session policy & setup_python.bat check & TRAK Gy.m^2 label
        self.assertEqual(settings.SESSION_COOKIE_AGE, 600)
        self.assertTrue(settings.SESSION_SAVE_EVERY_REQUEST)
        self.assertTrue(settings.SESSION_EXPIRE_AT_BROWSER_CLOSE)
        root_dir = os.path.dirname(os.path.dirname(os.path.dirname(__file__)))
        with open(os.path.join(root_dir, 'setup_python.bat'), 'r', encoding='utf-8') as f:
            bat_text = f.read()
        self.assertNotIn('Django>=4.2', bat_text)
        self.assertIn('requirements.txt', bat_text)
        self.assertIn('3.13', bat_text)
        _, dw_rows = get_wide_data_dictionary()
        trak_row = [r for r in dw_rows if r[0] == 'brachy_trak_total'][0]
        self.assertIn('Gy·m²', trak_row[2])
