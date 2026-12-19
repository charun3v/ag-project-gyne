"""
Comprehensive Form POST Workflows and End-to-End Submission Verifier
Kidwai Memorial Institute of Oncology - Gynaecological Oncology Database
"""

import os
import sys
import django
from datetime import date

os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'gynae_oncology.settings')
django.setup()

from django.test import Client
from django.contrib.auth.models import User
from django.urls import reverse

from patients.models import Patient
from clinical.models import Encounter, EncounterType, ClinicalHistory, ECOGScore, SVGRegion
from radiotherapy.models import EBRTCourse, BrachyCourse, TreatmentCentre
from systemic.models import NACTCourse, ConcurrentChemoCourse, AdjuvantChemoCourse, ChemoRegimen
from investigations.models import BloodInvestigation, PathologyInvestigation, ImagingInvestigation, ImagingType
from followup.models import FollowUpStatus, DiseaseStatus


def run_post_verification():
    print("=" * 80)
    print("STARTING COMPREHENSIVE FORM POST WORKFLOW VERIFICATION")
    print("=" * 80)

    admin_user = User.objects.filter(is_superuser=True).first()
    if not admin_user:
        admin_user = User.objects.create_superuser('post_admin', 'admin@example.com', 'pass123')

    client = Client()
    client.force_login(admin_user)

    test_mr = "TEST-POST-VERIFY-001"
    # Clean up any leftover test patient
    Patient.objects.filter(mr_no=test_mr).delete()

    # 1. Patient Registration POST
    print("\n[1] Testing Patient Registration POST...")
    reg_url = reverse('patient_register')
    reg_data = {
        'mr_no': test_mr,
        'pt_name': 'Comprehensive Audit Patient',
        'sex': 'Female',
        'date_of_birth': '1975-06-15',
        'date_of_registration': '2026-11-20',
        'phone': '9876543210',
        'address': 'Kidwai Oncology Ward 3B',
        'country': 'India',
        'notes': 'Form post verification test record',
        'primary_consultant_id': '1'
    }
    resp = client.post(reg_url, reg_data)
    assert resp.status_code in [302, 200], f"Registration failed with code {resp.status_code}"
    pt = Patient.objects.filter(mr_no=test_mr).first()
    assert pt is not None, "Patient was not saved in DB!"
    print(f"  ✓ Patient {pt.mr_no} ({pt.pt_name}) successfully registered.")

    # 2. History POST
    print("\n[2] Testing Clinical History POST...")
    hist_url = reverse('history_detail', args=[test_mr])
    hist_data = {
        'snapshot_date': '2026-11-20',
        'hpi': 'Bleeding per vaginam for 3 months.',
        'past_med_surg': 'No prior surgical history.',
        'hypertension': '1',
        'diabetic': '1',
        'bleeding_pv': '1',
        'notes': 'Audited clinical history entry'
    }
    resp = client.post(hist_url, hist_data)
    assert resp.status_code in [302, 200], f"History POST failed with {resp.status_code}"
    hist = pt.histories.first()
    assert hist is not None and hist.hypertension and hist.diabetic
    print(f"  ✓ Clinical history saved with co-morbidities.")

    # 3. Baseline Examination POST
    print("\n[3] Testing Baseline Examination POST...")
    enc_url = reverse('examination_detail', args=[test_mr, 'baseline'])
    ecog = ECOGScore.objects.first()
    enc_data = {
        'encounter_date': '2026-11-20',
        'height': '158.0',
        'weight': '55.5',
        'ecog_id': str(ecog.pk) if ecog else '1',
        'presenting_complaints': 'Lower abdominal pain and bleeding',
        'examination_findings': 'Ulceroproliferative growth over cervix',
        'parametrial_invasion': '1',
        'para_left': '1',
        'para_right': '0',
        'para_extent_left_cm': '1.5',
        'tumour_size_cm': '4.0',
        'tandem_sounded': '1',
        'tandem_length_cm': '6.5'
    }
    resp = client.post(enc_url, enc_data)
    assert resp.status_code in [302, 200], f"Exam POST failed with {resp.status_code}"
    enc = pt.encounters.first()
    assert enc is not None and enc.height == 158.0 and enc.tumour_size_cm == 4.0
    print(f"  ✓ Physical examination saved with measurements (Ht: {enc.height}cm, Wt: {enc.weight}kg, Tumor: {enc.tumour_size_cm}cm).")

    # 4. Save SVG Findings POST
    print("\n[4] Testing Interactive Pelvic SVG Diagram POST...")
    svg_url = reverse('save_diagram_findings', args=[enc.clinical_id])
    region = SVGRegion.objects.first()
    svg_data = {
        'findings_json': f'[{{"region_id": {region.svg_region_id}, "involvement_type": "Gross Disease", "lesion_type": "Exophytic", "bleeds_on_touch": true, "necrotic": false}}]'
    }
    resp = client.post(svg_url, svg_data)
    assert resp.status_code in [200, 302], f"SVG Save POST failed with {resp.status_code}"
    print(f"  ✓ Pelvic SVG findings saved successfully via AJAX POST.")

    # 5. EBRT Course Add POST
    print("\n[5] Testing EBRT Radiotherapy POST...")
    ebrt_url = reverse('ebrt_add', args=[test_mr])
    tc = TreatmentCentre.objects.first()
    ebrt_data = {
        'course_sequence': '1',
        'treatment_centre_id': str(tc.pk) if tc else '1',
        'prescription_dose_gy': '50.0',
        'total_dose_gy': '50.0',
        'total_fractions': '25',
        'dose_per_fraction_gy': '2.0',
        'simulation_date': '2026-11-15',
        'contouring_date': '2026-11-16',
        'plan_approval_date': '2026-11-18',
        'ebrt_start_date': '2026-11-20',
        'ebrt_end_date': '2026-11-20',
        'concurrent_received': '0',
        'treatment_status': 'ONGOING'
    }
    resp = client.post(ebrt_url, ebrt_data)
    assert resp.status_code in [302, 200], f"EBRT POST failed with {resp.status_code}"
    ebrt_obj = pt.ebrt_courses.first()
    assert ebrt_obj is not None and ebrt_obj.total_dose_gy == 50.0
    print(f"  ✓ EBRT course saved (Dose: {ebrt_obj.total_dose_gy} Gy in {ebrt_obj.total_fractions} fx).")

    # 6. Brachytherapy Course Add POST
    print("\n[6] Testing Brachytherapy Course POST...")
    brachy_url = reverse('brachy_add', args=[test_mr])
    brachy_data = {
        'course_sequence': '1',
        'prescription_dose_gy': '28.0',
        'total_applications_planned': '2',
        'total_fractions_planned': '4',
        'brachy_start_date': '2026-11-20',
        'brachy_end_date': '2026-11-22',
        'alpha_beta_tumor': '10.0',
        'alpha_beta_bladder': '3.0',
        'alpha_beta_rectum': '3.0',
        'treatment_status': 'PLANNED'
    }
    resp = client.post(brachy_url, brachy_data)
    assert resp.status_code in [302, 200], f"Brachy POST failed with {resp.status_code}"
    brachy_obj = pt.brachy_courses.first()
    assert brachy_obj is not None and brachy_obj.prescription_dose_gy == 28.0
    print(f"  ✓ Brachytherapy course saved successfully (Prescription: {brachy_obj.prescription_dose_gy} Gy).")

    # 7. Systemic NACT Course Add POST
    print("\n[7] Testing NACT Chemotherapy Course POST...")
    nact_url = reverse('nact_add', args=[test_mr])
    regimen = ChemoRegimen.objects.first()
    nact_data = {
        'course_sequence': '1',
        'nact_received': '1',
        'chemo_regimen_id': str(regimen.pk) if regimen else '1',
        'planned_cycles': '3',
        'received_cycles': '1',
        'nact_start_date': '2026-11-10',
        'nact_end_date': '2026-11-12',
        'treatment_status': 'ONGOING'
    }
    resp = client.post(nact_url, nact_data)
    assert resp.status_code in [302, 200], f"NACT POST failed with {resp.status_code}"
    nact_obj = pt.nact_courses.first()
    assert nact_obj is not None
    print(f"  ✓ NACT course saved successfully (Planned: {nact_obj.planned_cycles} cycles).")

    # 8. Blood Investigation POST
    print("\n[8] Testing Blood Investigation POST...")
    b_url = reverse('blood_add', args=[test_mr])
    b_data = {
        'test_date': '2026-11-20',
        'hb': '11.8',
        'tc': '7200',
        'platelet': '2.4',
        'serum_creatinine': '0.9',
        'serum_urea': '22.0'
    }
    resp = client.post(b_url, b_data)
    assert resp.status_code in [302, 200], f"Blood POST failed with {resp.status_code}"
    b_obj = pt.blood_tests.first()
    assert b_obj is not None and b_obj.hb == 11.8
    print(f"  ✓ Blood investigation saved (Hb: {b_obj.hb} g/dL, Creatinine: {b_obj.serum_creatinine} mg/dL).")

    # 9. Imaging Investigation POST
    print("\n[9] Testing Imaging Investigation POST...")
    img_url = reverse('imaging_add', args=[test_mr])
    itype = ImagingType.objects.first()
    img_data = {
        'imaging_date': '2026-11-20',
        'imaging_type_id': str(itype.pk) if itype else '1',
        'impression': '4.2 cm primary cervix lesion. No hydronephrosis.',
        'details': 'Contrast enhanced study showing lesion confined to pelvis.'
    }
    resp = client.post(img_url, img_data)
    assert resp.status_code in [302, 200], f"Imaging POST failed with {resp.status_code}"
    img_obj = pt.imaging_studies.first()
    assert img_obj is not None
    print(f"  ✓ Imaging investigation saved successfully.")

    # 10. Follow-Up Visit POST
    print("\n[10] Testing Follow-Up Visit POST...")
    fu_url = reverse('followup_add', args=[test_mr])
    ds = DiseaseStatus.objects.first()
    fu_data = {
        'follow_up_date': '2026-11-24',
        'disease_status_id': str(ds.pk) if ds else '1',
        'recurrence_detected': '0',
        'death_reported': '0',
        'next_fu_date': '2027-02-24',
        'performance_notes': 'Patient in good general health. Normal appetite.'
    }
    resp = client.post(fu_url, fu_data)
    assert resp.status_code in [302, 200], f"Follow-Up POST failed with {resp.status_code}"
    fu_obj = pt.follow_up_records.first()
    assert fu_obj is not None
    print(f"  ✓ Follow-Up visit record saved successfully.")

    # Clean up test patient and related subrecords
    pt.delete()
    print("\n  ✓ Test patient and subrecords cleanly detached and purged.")

    print("\n" + "=" * 80)
    print("ALL 10 FORM POST WORKFLOWS EXECUTED AND VERIFIED CLEAN! ✓✓✓")
    print("=" * 80)


if __name__ == '__main__':
    from core.isolated_test_env import isolated_test_database
    with isolated_test_database(load_lookups=True):
        run_post_verification()
