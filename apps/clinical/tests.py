from datetime import date, timedelta
from io import BytesIO

from django.contrib.auth.models import User
from django.test import TestCase, Client
from django.urls import reverse
from pypdf import PdfReader

from clinical.models import (
    ClinicalHistory, ClinicalSVGFinding, ECOGScore, Encounter, EncounterType, SVGRegion,
)
from investigations.models import EchocardiogramInvestigation, ImagingInvestigation, ImagingSite, ImagingType
from patients.models import Patient
from patients.pdf_summary import build_patient_summary_pdf
from radiotherapy.models import (
    AnaesthesiaType, ApplicatorType, BrachyCourse, BrachyImageGuidance, BrachySession, BrachySessionStatus, EBRTCourse,
)


def _extract_pdf_text(pdf_bytes):
    reader = PdfReader(BytesIO(pdf_bytes))
    return "\n".join(page.extract_text() or "" for page in reader.pages)


class ClinicalAndPdfUpdatesTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_superuser("testadmin", "admin@example.com", "Admin@123")
        self.client = Client()
        self.client.force_login(self.user)

        self.patient = Patient.objects.create(
            mr_no="KMIO-TEST-001",
            pt_name="Test Patient",
            sex="Female",
            date_of_birth=date(1978, 5, 1),
            phone="9999999999",
            date_of_registration=date(2026, 11, 1),
        )
        self.et_baseline = EncounterType.objects.create(
            encounter_type_id=1, encounter_type_name="Baseline / Pre-Treatment", display_order=1
        )
        self.et_prebrachy = EncounterType.objects.create(
            encounter_type_id=3, encounter_type_name="Pre-Brachy", display_order=3
        )
        self.et_ontreat = EncounterType.objects.create(
            encounter_type_id=2, encounter_type_name="On-Treatment (during RT)", display_order=2
        )
        self.ecog1 = ECOGScore.objects.create(
            ecog_id=2, score=1, description="Restricted in physically strenuous activity", display_order=2
        )
        for idx, (code, label) in enumerate([
            ("Rectum", "Rectum"),
            ("Vag_Cor_U3", "Vag Cor Upper 1/3"),
            ("Vag_Sag_U3", "Vag Sag Upper 1/3"),
            ("Vag_Cor_M3", "Vag Cor Middle 1/3"),
            ("Vag_Sag_M3", "Vag Sag Middle 1/3"),
            ("Vag_Cor_L3", "Vag Cor Lower 1/3"),
            ("Vag_Sag_L3", "Vag Sag Lower 1/3"),
        ], start=1):
            SVGRegion.objects.create(svg_region_id=idx, region_code=code, display_label=label, display_order=idx)

    def test_history_lmp_and_gpla_validation_and_save(self):
        url = reverse("history_detail", args=[self.patient.mr_no])
        # Reject decimal input for G
        resp = self.client.post(url, {
            "snapshot_date": "2026-11-01",
            "lmp_date": "2026-10-15",
            "gravida": "2.5",
            "para": "2",
            "live_births": "2",
            "abortions": "0",
        })
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(ClinicalHistory.objects.count(), 0)

        # Save valid double-digit whole numbers
        resp = self.client.post(url, {
            "snapshot_date": "2026-11-01",
            "lmp_date": "2026-10-15",
            "gravida": "12",
            "para": "10",
            "live_births": "9",
            "abortions": "2",
            "save_stay": "1",
        })
        self.assertEqual(resp.status_code, 302)
        hist = ClinicalHistory.objects.get(patient=self.patient)
        self.assertEqual(hist.lmp_date, date(2026, 10, 15))
        self.assertEqual((hist.gravida, hist.para, hist.live_births, hist.abortions), (12, 10, 9, 2))
        self.assertEqual(hist.obstetric_formula, "G12 P10 L9 A2")

    def test_examination_separate_rectal_and_vaginal_invasion_and_svg(self):
        url = reverse("examination_detail", args=[self.patient.mr_no, "baseline"])
        resp = self.client.post(url, {
            "encounter_date": "2026-11-02",
            "ecog_id": str(self.ecog1.ecog_id),
            "height": "155",
            "weight": "58",
            "parametrial_invasion": "0",
            "rectal_invasion": "0",
            "vaginal_invasion": "1",
            "vaginal_extent": "Upto middle half",
            "vaginal_distal_introitus_cm": "3.5",
            "bladder_invasion": "0",
            "tumour_size_cm": "4.5",
            "tumour_size_2_cm": "4.0",
            "tumour_size_3_cm": "3.0",
            "save_stay": "1",
        })
        self.assertEqual(resp.status_code, 302)
        enc = Encounter.objects.get(patient=self.patient, encounter_type=self.et_baseline)
        self.assertFalse(enc.rectal_invasion)
        self.assertTrue(enc.vaginal_invasion)
        self.assertEqual(enc.vaginal_extent, "Upto middle half")
        self.assertEqual(enc.vaginal_distal_introitus_cm, 3.5)

        marked_codes = set(enc.active_svg_findings.values_list("region__region_code", flat=True))
        self.assertIn("Vag_Cor_U3", marked_codes)
        self.assertIn("Vag_Cor_M3", marked_codes)
        self.assertNotIn("Rectum", marked_codes)

        # Toggling vaginal_invasion to NO clears vaginal_extent and distance
        self.client.post(url, {
            "encounter_date": "2026-11-02",
            "ecog_id": str(self.ecog1.ecog_id),
            "rectal_invasion": "1",
            "vaginal_invasion": "0",
            "vaginal_extent": "Lower 2/3",
            "vaginal_distal_introitus_cm": "1.5",
            "save_stay": "1",
        })
        enc.refresh_from_db()
        self.assertTrue(enc.rectal_invasion)
        self.assertFalse(enc.vaginal_invasion)
        self.assertIsNone(enc.vaginal_extent)
        self.assertIsNone(enc.vaginal_distal_introitus_cm)

    def test_echocardiogram_crud_and_hub_display(self):
        add_url = reverse("echo_add", args=[self.patient.mr_no])
        resp = self.client.post(add_url, {
            "echo_date": "2026-12-10",
            "ejection_fraction": "60",
            "lab_reference_no": "ECHO-99",
            "findings": "Normal LV systolic function, no RWMA",
        })
        self.assertEqual(resp.status_code, 302)
        echo = EchocardiogramInvestigation.objects.get(patient=self.patient)
        self.assertEqual(echo.ejection_fraction, 60.0)
        self.assertIn("Normal LV systolic function", echo.findings)

        hub_resp = self.client.get(reverse("investigations_hub", args=[self.patient.mr_no]) + "?tab=echo")
        self.assertEqual(hub_resp.status_code, 200)
        self.assertContains(hub_resp, "60%")
        self.assertContains(hub_resp, "Normal LV systolic function")

    def test_pdf_summary_populates_baseline_ecog_tumor_prebrachy_and_app2_clinical(self):
        ClinicalHistory.objects.create(
            patient=self.patient,
            snapshot_date=date(2026, 11, 1),
            lmp_date=date(2026, 10, 10),
            gravida=3,
            para=2,
            live_births=2,
            abortions=1,
        )
        Encounter.objects.create(
            patient=self.patient,
            encounter_type=self.et_baseline,
            encounter_date=date(2026, 11, 2),
            ecog=self.ecog1,
            height=156.0,
            weight=60.0,
            tumour_size_cm=4.5,
            tumour_size_2_cm=4.0,
            vaginal_invasion=True,
            vaginal_extent="Upper 1/3",
            vaginal_distal_introitus_cm=4.0,
        )
        Encounter.objects.create(
            patient=self.patient,
            encounter_type=self.et_prebrachy,
            encounter_date=date(2026, 12, 12),
            ecog=None,
            tumour_size_cm=1.5,
            tumour_size_2_cm=1.5,
            tandem_sounded=True,
            tandem_length_cm=6.0,
            examination_findings="Marked regression after EBRT",
        )
        EBRTCourse.objects.create(
            patient=self.patient,
            course_sequence=1,
            total_dose_gy=45.0,
            total_fractions=25,
            dose_per_fraction_gy=1.8,
            ebrt_start_date=date(2026, 11, 10),
            ebrt_end_date=date(2026, 12, 10),
        )
        mri_type = ImagingType.objects.create(imaging_type_id=1, imaging_type_name="MRI")
        pelvis_site = ImagingSite.objects.create(imaging_site_id=1, imaging_site_name="Pelvis")
        img = ImagingInvestigation.objects.create(
            patient=self.patient,
            imaging_date=date(2026, 12, 11),
            imaging_type=mri_type,
            imaging_site=pelvis_site,
            impression="Good partial response pre-brachy",
        )
        img.imaging_sites.add(pelvis_site)

        EchocardiogramInvestigation.objects.create(
            patient=self.patient,
            echo_date=date(2026, 12, 11),
            ejection_fraction=58.0,
            findings="Adequate cardiac reserve",
        )

        app_type, _ = ApplicatorType.objects.get_or_create(id=1, defaults={"name": "Tandem only"})
        guidance, _ = BrachyImageGuidance.objects.get_or_create(guidance_id=1, defaults={"guidance_name": "CT"})
        anaesthesia, _ = AnaesthesiaType.objects.get_or_create(anaesthesia_id=1, defaults={"anaesthesia_name": "Spinal"})
        sess_status, _ = BrachySessionStatus.objects.get_or_create(status_id=1, defaults={"status_name": "Completed"})
        bc = BrachyCourse.objects.create(patient=self.patient, course_sequence=1, total_applications_planned=2)
        BrachySession.objects.create(
            brachy_course=bc,
            session_number=1,
            session_date=date(2026, 12, 13),
            applicator=app_type,
            image_guidance=guidance,
        )

        # Save Application #2 with clinical notes + SVG via view
        sess2_url = reverse("brachy_session_add", args=[self.patient.mr_no, bc.brachy_course_id])
        resp = self.client.post(sess2_url, {
            "session_number": "2",
            "session_date": "2026-12-16",
            "applicator": str(app_type.id),
            "image_guidance": str(guidance.guidance_id),
            "anaesthesia_type": str(anaesthesia.anaesthesia_id),
            "session_status": str(sess_status.status_id),
            "fractions_planned": "1",
            "tandem_length_cm": "6.0",
            "dose_delivered_gy": "7.0",
            "clinical_notes": "Further shrinkage at Application 2",
            "clin_tumour_size_cm": "1.0",
            "clin_vaginal_invasion": "1",
            "clin_vaginal_extent": "Upper 1/3",
            "auto_populate_clinical_svg": "1",
        })
        self.assertEqual(resp.status_code, 302, resp.context["form"].errors if resp.context and "form" in resp.context else None)
        sess2 = BrachySession.objects.get(brachy_course=bc, session_number=2)
        self.assertIsNotNone(sess2.clinical_encounter)
        self.assertEqual(sess2.clinical_notes, "Further shrinkage at Application 2")
        self.assertTrue(sess2.clinical_encounter.active_svg_findings.exists())

        pdf_buf = build_patient_summary_pdf(self.patient)
        text = " ".join(_extract_pdf_text(pdf_buf.getvalue()).split())

        # 1. Baseline ECOG & Baseline Tumour Size populated (not overwritten by Pre-Brachy)
        self.assertIn("ECOG 1", text)
        self.assertIn("4.5 cm", text)
        # 2. History LMP & GPLA populated
        self.assertIn("10-Oct-2026", text)
        self.assertIn("G3 P2 L2 A1", text)
        # 3. Vaginal extent & distance populated
        self.assertIn("Upper 1/3", text)
        self.assertIn("4 cm from introitus", text)
        # 4. Echocardiogram populated
        self.assertIn("58%", text)
        self.assertIn("Adequate cardiac reserve", text)
        # 5. Pre-Brachy findings & investigations populated
        self.assertIn("Marked regression after EBRT", text)
        self.assertIn("Good partial response pre-brachy", text)
        # 6. Application #2 clinical notes & SVG zones populated
        self.assertIn("Further shrinkage at Application 2", text)
        self.assertIn("Vag Cor Upper 1/3", text)
