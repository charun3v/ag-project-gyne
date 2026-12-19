from datetime import date, timedelta
from io import BytesIO
import os
import subprocess
import sys

from django.contrib.auth.models import User
from django.test import TestCase, Client, override_settings
from django.urls import reverse
from pypdf import PdfReader

from clinical.models import (
    ClinicalHistory, ClinicalSVGFinding, ECOGScore, Encounter, EncounterType, SVGRegion,
)
from clinical.svg_generator import auto_populate_svg_from_encounter
from investigations.models import EchocardiogramInvestigation, ImagingInvestigation, ImagingSite, ImagingType
from patients.models import Patient
from patients.pdf_summary import build_patient_summary_pdf
from radiotherapy.models import (
    AnaesthesiaType, ApplicatorType, BrachyCourse, BrachyImageGuidance, BrachySession, BrachySessionStatus, EBRTCourse, TreatmentCentre,
)
from systemic.models import (
    ChemoAgent, ConcurrentChemoCourse, ConcurrentChemoCycle, ConcurrentChemoDrug, DoseUnit,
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
        # 5. Pre-Brachy findings & investigations populated cleanly without SVG zone names
        self.assertIn("tumour 1.5 × 1.5 cm, no para, no rectal, no vaginal, no bladder involvement, tandem sounded 6 cm.", text)
        self.assertIn("Marked regression after EBRT", text)
        self.assertIn("Good partial response pre-brachy", text)
        # 6. Application #2 clinical notes populated, SVG zone names omitted everywhere
        self.assertIn("Further shrinkage at Application 2", text)
        self.assertNotIn("Vag Cor Upper 1/3", text)
        self.assertNotIn("Mapped IBS Zones", text)
        self.assertNotIn("IBS SVG Zones", text)
        # EBRT compact + no Sim date + Conc Chemo NO + full dd-mmm-yyyy dates + no invented defaults
        self.assertNotIn("Sim:", text)
        self.assertIn("Not recorded, Not recorded: 45 Gy / 25 # from 10-Nov-2026 to 10-Dec-2026", text)
        self.assertIn("Conc Chemo: NO", text)
        self.assertIn("(13-Dec-2026 to 16-Dec-2026)", text)

    def test_pdf_summary_compact_ebrt_conc_chemo_and_prebrachy_zero_sound(self):
        outside = TreatmentCentre.objects.create(centre_id=2, centre_code="OUT", centre_name="Apollo Cancer Centre")
        ebrt = EBRTCourse.objects.create(
            patient=self.patient,
            course_sequence=1,
            total_dose_gy=45.0,
            total_fractions=25,
            dose_per_fraction_gy=1.8,
            simulation_date=date(2026, 11, 5),
            ebrt_start_date=date(2026, 11, 10),
            ebrt_end_date=date(2026, 12, 10),
            treatment_centre=outside,
        )
        cisplatin = ChemoAgent.objects.create(agent_id=1, agent_name="Cisplatin")
        mg = DoseUnit.objects.create(unit_id=1, unit_name="mg")
        conc = ConcurrentChemoCourse.objects.create(
            patient=self.patient,
            linked_ebrt_course=ebrt,
            concurrent_received=True,
            planned_cycles=5,
            received_cycles=2,
        )
        c1 = ConcurrentChemoCycle.objects.create(course=conc, cycle_number=1, cycle_date=date(2026, 11, 12))
        c2 = ConcurrentChemoCycle.objects.create(course=conc, cycle_number=2, cycle_date=date(2026, 11, 19))
        ConcurrentChemoDrug.objects.create(cycle=c1, chemo_agent=cisplatin, dose=50.0, dose_unit=mg)
        ConcurrentChemoDrug.objects.create(cycle=c2, chemo_agent=cisplatin, dose=45.0, dose_unit=mg)

        preb = Encounter.objects.create(
            patient=self.patient,
            encounter_type=self.et_prebrachy,
            encounter_date=date(2026, 12, 12),
            tumour_size_cm=2.0,
            tumour_size_2_cm=2.0,
            tumour_size_3_cm=2.0,
            parametrial_invasion=True,
            para_left=True,
            para_extent_left_cm=2.0,
            rectal_invasion=False,
            vaginal_invasion=False,
            bladder_invasion=False,
            tandem_sounded=False,
            tandem_length_cm=0.0,
            examination_findings="OS stenosed, difficult sounding",
        )
        ClinicalSVGFinding.objects.create(encounter=preb, region=SVGRegion.objects.get(region_code="Rectum"))

        # Add enough imaging rows to ensure multi-page PDF output and verify header on every page
        ct_type, _ = ImagingType.objects.get_or_create(imaging_type_id=2, defaults={"imaging_type_name": "CT"})
        abd_site, _ = ImagingSite.objects.get_or_create(imaging_site_id=2, defaults={"imaging_site_name": "Abdomen"})
        for idx in range(1, 14):
            ImagingInvestigation.objects.create(
                patient=self.patient,
                imaging_date=date(2026, 10, min(28, idx)),
                imaging_type=ct_type,
                imaging_site=abd_site,
                details=f"Serial baseline staging scan #{idx} with detailed nodal evaluation",
                impression=f"Impression line #{idx}: Pelvic disease documented",
            )

        pdf_buf = build_patient_summary_pdf(self.patient)
        reader = PdfReader(BytesIO(pdf_buf.getvalue()))
        self.assertGreaterEqual(len(reader.pages), 2)
        for pg in reader.pages:
            pg_text = " ".join((pg.extract_text() or "").split())
            self.assertIn(self.patient.mr_no, pg_text)
            self.assertIn(self.patient.pt_name, pg_text)
            self.assertIn("Female", pg_text)
            self.assertIn(self.patient.phone, pg_text)
        text = " ".join(_extract_pdf_text(pdf_buf.getvalue()).split())

        self.assertNotIn("Sim:", text)
        self.assertIn("Centre: Apollo Cancer Centre", text)
        self.assertIn("1. Cisplatin 12-Nov-2026 - 50 mg", text)
        self.assertIn("2. Cisplatin 19-Nov-2026 - 45 mg", text)
        self.assertIn(
            "tumour 2 × 2 × 2 cm, para left 2 cm, no rectal, no vaginal, no bladder involvement, tandem could not be sounded.",
            text,
        )
        self.assertIn("Notes: OS stenosed, difficult sounding", text)
        self.assertNotIn("Mapped IBS Zones", text)

    def test_baseline_svg_multiple_saves_and_clear(self):
        encounter = Encounter.objects.create(
            patient=self.patient,
            encounter_type=self.et_baseline,
            encounter_date=date(2026, 11, 1),
            ecog=self.ecog1,
            tumour_size_cm=4.0,
            rectal_invasion=True,
            vaginal_invasion=True,
            vaginal_extent="Upper 1/3",
        )
        save_url = reverse("save_diagram_findings", args=[encounter.clinical_id])
        baseline_exam_url = reverse("examination_detail", args=[self.patient.mr_no, "baseline"])

        # 1st save: Baseline must redirect back to /examination/baseline/, NOT pre-brachy
        resp1 = self.client.post(save_url, {"marked_regions": "Rectum,Vag_Cor_U3"})
        self.assertRedirects(resp1, baseline_exam_url)
        self.assertEqual(
            set(encounter.active_svg_findings.values_list("region__region_code", flat=True)),
            {"Rectum", "Vag_Cor_U3"},
        )

        # 2nd save: add Vag_Sag_U3 and unmark Rectum; check duplicate input is deduplicated
        resp2 = self.client.post(save_url, {"marked_regions": "Vag_Cor_U3,Vag_Sag_U3,Vag_Sag_U3"})
        self.assertRedirects(resp2, baseline_exam_url)
        self.assertEqual(
            set(encounter.active_svg_findings.values_list("region__region_code", flat=True)),
            {"Vag_Cor_U3", "Vag_Sag_U3"},
        )
        self.assertTrue(
            encounter.svg_findings.filter(region__region_code="Rectum", soft_deleted=True).exists()
        )

        # 3rd save: clear all marks -> must stay cleared even after re-saving examination_detail
        resp3 = self.client.post(save_url, {"marked_regions": ""})
        self.assertRedirects(resp3, baseline_exam_url)
        self.assertEqual(encounter.active_svg_findings.count(), 0)

        resp_exam = self.client.post(baseline_exam_url, {
            "encounter_date": "2026-11-01",
            "ecog_id": str(self.ecog1.ecog_id),
            "tumour_size_cm": "3.5",
            "vaginal_invasion": "1",
            "vaginal_extent": "Lower 2/3",
            "rectal_invasion": "0",
        })
        self.assertEqual(resp_exam.status_code, 302)
        self.assertEqual(encounter.active_svg_findings.count(), 0)

        # Auto-populate with force_overwrite=True clears stale active marks and applies new ones
        ClinicalSVGFinding.objects.filter(
            encounter=encounter, region__region_code="Rectum"
        ).update(soft_deleted=False)
        encounter.refresh_from_db()
        auto_populate_svg_from_encounter(encounter, force_overwrite=True)
        active_codes = set(encounter.active_svg_findings.values_list("region__region_code", flat=True))
        self.assertNotIn("Rectum", active_codes)
        self.assertIn("Vag_Cor_L3", active_codes)

    def test_return_to_patient_dashboard_button_across_pages(self):
        encounter = Encounter.objects.create(
            patient=self.patient,
            encounter_type=self.et_baseline,
            encounter_date=date(2026, 11, 1),
        )
        patient_dash_url = reverse("patient_dashboard", args=[self.patient.mr_no])

        # On the patient dashboard itself, do not show "Return to Patient Dashboard"
        dash_resp = self.client.get(patient_dash_url)
        self.assertEqual(dash_resp.status_code, 200)
        self.assertNotContains(dash_resp, "Return to Patient Dashboard")

        # Across patient pages, show the button linking back to patient_dashboard
        for url in [
            reverse("history_detail", args=[self.patient.mr_no]),
            reverse("examination_detail", args=[self.patient.mr_no, "baseline"]),
            reverse("ibs_diagram", args=[encounter.clinical_id]),
            reverse("investigations_hub", args=[self.patient.mr_no]),
            reverse("radiotherapy_hub", args=[self.patient.mr_no]),
        ]:
            resp = self.client.get(url)
            self.assertEqual(resp.status_code, 200, url)
            self.assertContains(resp, "Return to Patient Dashboard")
            self.assertContains(resp, patient_dash_url)

    def test_https_proxy_settings_and_csrf_post(self):
        env = os.environ.copy()
        env["DJANGO_HTTPS"] = "True"
        env["LAN_HTTPS_PORT"] = "8002"
        env["DJANGO_DEBUG"] = "False"
        proc = subprocess.run(
            [
                sys.executable,
                "-c",
                (
                    "import gynae_oncology.settings as s; "
                    "assert s.DEBUG is False; "
                    "assert s.SESSION_COOKIE_SECURE is True; "
                    "assert s.CSRF_COOKIE_SECURE is True; "
                    "assert s.SECURE_PROXY_SSL_HEADER == ('HTTP_X_FORWARDED_PROTO', 'https'); "
                    "assert s.USE_X_FORWARDED_HOST is True; "
                    "assert 'https://192.168.5.99:8002' in s.CSRF_TRUSTED_ORIGINS; "
                    "assert not hasattr(s, 'SECURE_HSTS_SECONDS')"
                ),
            ],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)

        with override_settings(
            SECURE_PROXY_SSL_HEADER=("HTTP_X_FORWARDED_PROTO", "https"),
            USE_X_FORWARDED_HOST=True,
            CSRF_TRUSTED_ORIGINS=["https://192.168.5.99:8002"],
        ):
            csrf_client = Client(enforce_csrf_checks=True)
            csrf_client.force_login(self.user)
            get_resp = csrf_client.get(
                reverse("history_detail", args=[self.patient.mr_no]),
                HTTP_X_FORWARDED_PROTO="https",
                HTTP_HOST="192.168.5.99:8002",
            )
            csrf_token = get_resp.cookies["csrftoken"].value
            post_resp = csrf_client.post(
                reverse("history_detail", args=[self.patient.mr_no]),
                {
                    "csrfmiddlewaretoken": csrf_token,
                    "snapshot_date": "2026-11-01",
                    "save_stay": "1",
                },
                HTTP_X_FORWARDED_PROTO="https",
                HTTP_HOST="192.168.5.99:8002",
                HTTP_ORIGIN="https://192.168.5.99:8002",
            )
            self.assertEqual(post_resp.status_code, 302)
