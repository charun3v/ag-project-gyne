from django.shortcuts import render, redirect, get_object_or_404
from django.contrib.auth.decorators import login_required
from django.contrib import messages
from django.http import JsonResponse
from django.utils import timezone
from datetime import date

from patients.models import Patient
from core.models import AuditLog
from core.permissions import can_view_patients, can_enter_clinical, can_delete_records, can_view_reports
from core.validation import parse_tristate_bool, parse_float_field
from core.audit import snapshot_fields, log_field_changes
from clinical.models import (
    ClinicalHistory, Diagnosis, Encounter, EncounterType, ECOGScore,
    PrimarySite, Histology, Grade, StagingSystem, BasisOfDiagnosis,
    SVGRegion, ClinicalSVGFinding, SurgeryRecord
)

def _parse_two_digit_int(raw_val, label):
    """Parses a required-whole-number double-digit field (0..99, no decimals)."""
    s = (raw_val or '').strip()
    if s == '':
        return None, None
    if '.' in s:
        return None, f"{label} must be a whole number (0–99) without decimals."
    try:
        val = int(s)
    except ValueError:
        return None, f"{label} must be a whole number (0–99)."
    if val < 0 or val > 99:
        return None, f"{label} must be between 0 and 99."
    return val, None


@login_required
def history_detail_view(request, mr_no):
    """Replicates frmHistory - Medical, surgical, comorbidities and habits history."""
    if not can_view_patients(request.user):
        messages.error(request, "Permission denied.")
        return redirect('dashboard')
    patient = get_object_or_404(Patient, mr_no=mr_no, soft_deleted=False)
    history = patient.histories.filter(soft_deleted=False).first()

    if request.method == 'POST':
        if not can_enter_clinical(request.user):
            messages.error(request, "Permission denied: Your role does not allow entering or editing clinical history.")
            return redirect('patient_dashboard', mr_no=mr_no)
        if not history:
            history = ClinicalHistory(patient=patient, entered_by=request.user.username)

        history.snapshot_date = request.POST.get('snapshot_date') or patient.date_of_registration or date.today()
        history.lmp_date = request.POST.get('lmp_date') or None

        g_val, g_err = _parse_two_digit_int(request.POST.get('gravida'), 'G (Gravida)')
        p_val, p_err = _parse_two_digit_int(request.POST.get('para'), 'P (Para)')
        l_val, l_err = _parse_two_digit_int(request.POST.get('live_births'), 'L (Live)')
        a_val, a_err = _parse_two_digit_int(request.POST.get('abortions'), 'A (Abortions)')

        obs_errors = [err for err in (g_err, p_err, l_err, a_err) if err]
        if obs_errors:
            for err in obs_errors:
                messages.error(request, err)
            return render(request, 'clinical/history_form.html', {
                'patient': patient,
                'history': history,
                'posted_g': request.POST.get('gravida', ''),
                'posted_p': request.POST.get('para', ''),
                'posted_l': request.POST.get('live_births', ''),
                'posted_a': request.POST.get('abortions', ''),
                'posted_lmp': request.POST.get('lmp_date', ''),
            })

        tracked_hist = [
            'snapshot_date', 'lmp_date', 'gravida', 'para', 'live_births', 'abortions',
            'hypertension', 'hypothyroidism', 'seizures', 'diabetic', 'comorbidity_others',
            'smoking', 'alcohol', 'tobacco_chewing', 'habits_others',
            'bleeding_pv', 'water_discharge_pv', 'dyspareunia', 'loin_pain',
            'prior_radiation', 'previous_surgery',
        ]
        old_hist_snap = snapshot_fields(history, tracked_hist)

        history.gravida = g_val
        history.para = p_val
        history.live_births = l_val
        history.abortions = a_val

        history.hpi = request.POST.get('hpi', '')
        history.past_med_surg = request.POST.get('past_med_surg', '')

        # Comorbidities (tri-state Yes/No/Not Recorded)
        history.hypertension = parse_tristate_bool(request.POST.get('hypertension'))
        history.hypothyroidism = parse_tristate_bool(request.POST.get('hypothyroidism'))
        history.seizures = parse_tristate_bool(request.POST.get('seizures'))
        history.diabetic = parse_tristate_bool(request.POST.get('diabetic'))
        history.comorbidity_others = parse_tristate_bool(request.POST.get('comorbidity_others'))
        history.comorbidity_notes = request.POST.get('comorbidity_notes', '')

        # Habits (tri-state Yes/No/Not Recorded)
        history.smoking = parse_tristate_bool(request.POST.get('smoking'))
        history.alcohol = parse_tristate_bool(request.POST.get('alcohol'))
        history.tobacco_chewing = parse_tristate_bool(request.POST.get('tobacco_chewing'))
        history.habits_others = parse_tristate_bool(request.POST.get('habits_others'))
        history.habits_notes = request.POST.get('habits_notes', '')

        # Presenting Symptoms (tri-state Yes/No/Not Recorded)
        history.bleeding_pv = parse_tristate_bool(request.POST.get('bleeding_pv'))
        history.water_discharge_pv = parse_tristate_bool(request.POST.get('water_discharge_pv'))
        history.dyspareunia = parse_tristate_bool(request.POST.get('dyspareunia'))
        history.loin_pain = parse_tristate_bool(request.POST.get('loin_pain'))

        # Prior Treatments (tri-state Yes/No/Not Recorded)
        history.prior_radiation = parse_tristate_bool(request.POST.get('prior_radiation'))
        history.prior_radiation_details = request.POST.get('prior_radiation_details', '')
        history.previous_surgery = parse_tristate_bool(request.POST.get('previous_surgery'))
        history.previous_surgery_details = request.POST.get('previous_surgery_details', '')

        history.last_modified_by = request.user.username
        history.save()

        log_field_changes(
            request.user,
            'tblHistory',
            f"{patient.mr_no}-Hist#{history.history_id}",
            old_hist_snap,
            history,
            tracked_hist,
            action="UPDATE" if old_hist_snap else "INSERT",
            notes="Saved clinical history record",
        )

        messages.success(request, f"Clinical history for {patient.pt_name} saved successfully.")
        if 'save_next' in request.POST:
            return redirect('examination_detail', mr_no=patient.mr_no, enc_type='baseline')
        return redirect('dashboard')

    return render(request, 'clinical/history_form.html', {
        'patient': patient,
        'history': history,
    })


def detect_grade_from_text(text):
    """Auto-detects WHO/FIGO tumour grade from pathology impression or description."""
    if not text:
        return None
    t = text.lower()
    import re
    if re.search(r'\b(g4|grade\s*4|undifferentiated)\b', t):
        return 5  # G4 - Undifferentiated
    if re.search(r'\b(g3|grade\s*3|poorly\s+diff|poorly\s+differentiated|high\s+grade)\b', t):
        return 4  # G3 - Poorly differentiated
    if re.search(r'\b(g2|grade\s*2|mod(erately)?\s+diff|moderately\s+differentiated|intermediate\s+grade)\b', t):
        return 3  # G2 - Moderately differentiated
    if re.search(r'\b(g1|grade\s*1|well\s+diff|well\s+differentiated|low\s+grade)\b', t):
        return 2  # G1 - Well differentiated
    return None


@login_required
def diagnosis_detail_view(request, mr_no, diagnosis_id=None):
    """
    Replicates frmDiagnosis - Primary tumor site, histology, grade, stage and full diagnosis.
    Supports multiple diagnoses per patient, with histologic type and grade auto-populated
    from pathology and molecular investigation reports.
    """
    patient = get_object_or_404(Patient, mr_no=mr_no, soft_deleted=False)
    all_diagnoses = patient.diagnoses.filter(soft_deleted=False).order_by('-is_current', 'diagnosis_sequence', '-date_of_diagnosis')

    is_new = (request.GET.get('action') == 'new')
    selected_diag_id = diagnosis_id or request.GET.get('diag_id')

    if is_new:
        diagnosis = None
    elif selected_diag_id:
        diagnosis = patient.diagnoses.filter(pk=selected_diag_id, soft_deleted=False).first()
    else:
        diagnosis = all_diagnoses.first()

    sites = PrimarySite.objects.filter(is_active=True)
    histologies = Histology.objects.filter(is_active=True)
    grades = Grade.objects.filter(is_active=True)
    bases = BasisOfDiagnosis.objects.filter(is_active=True)
    staging_systems = StagingSystem.objects.filter(is_active=True)

    # 1. Gather all diagnosis choices from Pathology (Histopathology & Cytology) and Molecular reports
    pathology_choices = []
    seen_texts = set()
    latest_detected_grade_id = None

    for p in patient.pathology_reports.filter(soft_deleted=False).select_related('histology', 'grade').order_by('-path_date'):
        # Direct Histology from Pathology Form dropdown
        if p.histology:
            hname = p.histology.histology_name
            if hname not in seen_texts:
                seen_texts.add(hname)
                gid = p.grade_id or detect_grade_from_text(p.impression or '')
                if not latest_detected_grade_id and gid:
                    latest_detected_grade_id = gid
                gname = p.grade.grade_name if p.grade else (Grade.objects.filter(grade_id=gid).first().grade_name if gid else '')
                pathology_choices.append({
                    'source': 'Biopsy Histology',
                    'date': p.path_date,
                    'text': hname,
                    'standard_histology_id': p.histology_id,
                    'detected_grade_id': gid or '',
                    'detected_grade_name': gname,
                })

        if p.impression and p.impression.strip():
            txt = p.impression.strip()
            if txt not in seen_texts:
                seen_texts.add(txt)
                gid = p.grade_id or detect_grade_from_text(txt) or detect_grade_from_text(p.details or '')
                if not latest_detected_grade_id and gid:
                    latest_detected_grade_id = gid
                gname = p.grade.grade_name if p.grade else (Grade.objects.filter(grade_id=gid).first().grade_name if gid else '')
                pathology_choices.append({
                    'source': 'Histopathology',
                    'date': p.path_date,
                    'text': txt,
                    'detected_grade_id': gid or '',
                    'detected_grade_name': gname,
                })
        if p.details and p.details.strip():
            for line in p.details.splitlines():
                line = line.strip()
                if line and len(line) < 120 and any(k in line.lower() for k in ['carcinoma', 'sarcoma', 'neoplasm', 'tumor', 'differentiat', 'grade']):
                    if line not in seen_texts:
                        seen_texts.add(line)
                        gid = detect_grade_from_text(line)
                        if not latest_detected_grade_id and gid:
                            latest_detected_grade_id = gid
                        gname = Grade.objects.filter(grade_id=gid).first().grade_name if gid else ''
                        pathology_choices.append({
                            'source': 'Pathology Detail',
                            'date': p.path_date,
                            'text': line,
                            'detected_grade_id': gid or '',
                            'detected_grade_name': gname,
                        })

    for m in patient.molecular_tests.filter(soft_deleted=False).order_by('-test_date'):
        if m.impression and m.impression.strip():
            txt = m.impression.strip()
            if txt not in seen_texts:
                seen_texts.add(txt)
                pathology_choices.append({
                    'source': 'Molecular / IHC',
                    'date': m.test_date,
                    'text': txt,
                    'detected_grade_id': '',
                    'detected_grade_name': '',
                })
        for r in m.results.all():
            if r.result_value and r.result_value.strip():
                txt = f"{r.marker.marker_name}: {r.result_value.strip()}"
                if txt not in seen_texts:
                    seen_texts.add(txt)
                    pathology_choices.append({
                        'source': 'Biomarker',
                        'date': m.test_date,
                        'text': txt,
                        'detected_grade_id': '',
                        'detected_grade_name': '',
                    })

    if request.method == 'POST':
        if not can_enter_clinical(request.user):
            messages.error(request, "Permission denied: Your role does not allow entering or editing diagnosis records.")
            return redirect('patient_dashboard', mr_no=mr_no)
        diag_id_post = request.POST.get('diagnosis_id')
        if diag_id_post:
            diagnosis = get_object_or_404(Diagnosis, pk=diag_id_post, patient=patient)
        elif not diagnosis or is_new:
            next_seq = all_diagnoses.count() + 1
            diagnosis = Diagnosis(patient=patient, diagnosis_sequence=next_seq, entered_by=request.user.username)

        had_diag_pk = bool(diagnosis.pk)
        tracked_diag = [
            'date_of_diagnosis', 'primary_site_id', 'diagnosis_description',
            'histology_id', 'histology_other', 'grade_id', 'basis_id',
            'staging_system_id', 'stage_text', 't_status', 'n_status', 'm_status',
            'laterality', 'is_current',
        ]
        old_diag_snap = snapshot_fields(diagnosis, tracked_diag)

        diagnosis.date_of_diagnosis = request.POST.get('date_of_diagnosis') or date.today()
        diagnosis.primary_site_id = request.POST.get('primary_site_id') or None
        
        # Full Diagnosis (manually entered)
        diagnosis.diagnosis_description = request.POST.get('diagnosis_description', '').strip()
        
        # Histological type from dropdown
        choice = request.POST.get('histology_choice', '').strip()
        histology_other_manual = request.POST.get('histology_other', '').strip()
        
        if choice.startswith('standard:'):
            try:
                diagnosis.histology_id = int(choice.split(':')[1])
            except (ValueError, IndexError):
                diagnosis.histology_id = None
            diagnosis.histology_other = histology_other_manual
        elif choice.startswith('custom:'):
            custom_val = choice[7:].strip()
            if custom_val == 'OTHER':
                diagnosis.histology_id = None
                diagnosis.histology_other = histology_other_manual
            else:
                diagnosis.histology_other = custom_val
                # Attempt heuristic match with standard histology list
                matched_h = None
                for h in histologies:
                    if h.histology_name.lower() in custom_val.lower():
                        matched_h = h
                        break
                diagnosis.histology_id = matched_h.histology_id if matched_h else None
        else:
            diagnosis.histology_id = request.POST.get('histology_id') or None
            diagnosis.histology_other = histology_other_manual

        # Grade (auto-populated or selected)
        grade_id_val = request.POST.get('grade_id')
        if not grade_id_val and not diagnosis.grade_id and latest_detected_grade_id:
            grade_id_val = latest_detected_grade_id
        diagnosis.grade_id = grade_id_val or None

        diagnosis.basis_id = request.POST.get('basis_id') or None

        # Stage (manually entered)
        diagnosis.staging_system_id = request.POST.get('staging_system_id') or None
        diagnosis.stage_text = request.POST.get('stage_text', '').strip()
        diagnosis.t_status = request.POST.get('t_status', '').strip()
        diagnosis.n_status = request.POST.get('n_status', '').strip()
        diagnosis.m_status = request.POST.get('m_status', '').strip()
        diagnosis.laterality = request.POST.get('laterality', '')

        diagnosis.pathology_text = request.POST.get('pathology_text', '')
        diagnosis.comments = request.POST.get('comments', '')
        diagnosis.last_modified_by = request.user.username

        # Set Primary status
        make_primary = bool(request.POST.get('is_current')) or (all_diagnoses.count() == 0)
        if make_primary:
            patient.diagnoses.exclude(pk=diagnosis.pk).update(is_current=False)
            diagnosis.is_current = True
        else:
            diagnosis.is_current = False

        # Auto-assemble full diagnosis description if left blank
        if not diagnosis.diagnosis_description:
            import re
            site_obj = diagnosis.primary_site
            site_raw = site_obj.site if site_obj else ''
            if site_raw and not site_raw.lower().startswith('ca') and not site_raw.lower().startswith('cancer'):
                site_str = f"Ca {site_raw}"
            else:
                site_str = site_raw

            hist_raw = diagnosis.histology_other or (diagnosis.histology.histology_name if diagnosis.histology else '')
            if hist_raw:
                hist_str = re.sub(r'\bcell\s+carcinoma\b', 'cell Ca', hist_raw, flags=re.I)
                hist_str = re.sub(r'\bcarcinoma\b', 'Ca', hist_str, flags=re.I)
                hist_str = re.sub(r'\badenocarcinoma\b', 'Adeno Ca', hist_str, flags=re.I)
            else:
                hist_str = ''

            grade_str = ''
            if diagnosis.grade and diagnosis.grade.grade_name:
                g_match = re.search(r'G([1-4])', diagnosis.grade.grade_name, re.I)
                if g_match:
                    grade_str = f"Grade {g_match.group(1)}"
                elif 'cannot' not in diagnosis.grade.grade_name.lower() and 'gx' not in diagnosis.grade.grade_name.lower():
                    grade_str = diagnosis.grade.grade_name.split(' - ')[0]

            parts = [p for p in [site_str, hist_str, grade_str] if p]
            if parts:
                diagnosis.diagnosis_description = ", ".join(parts)

        diagnosis.save()

        log_field_changes(
            request.user,
            'tblDiagnosis',
            f"{patient.mr_no}-Diag#{diagnosis.diagnosis_id}",
            old_diag_snap,
            diagnosis,
            tracked_diag,
            action="UPDATE" if had_diag_pk else "INSERT",
            notes=f"Saved diagnosis: {diagnosis.diagnosis_description or diagnosis.primary_site} ({diagnosis.stage_text})",
        )

        messages.success(request, f"Diagnosis for {patient.pt_name} saved successfully.")
        if 'save_patient_dashboard' in request.POST:
            return redirect('patient_dashboard', mr_no=patient.mr_no)
        if 'save_next' in request.POST:
            return redirect('nact_router', mr_no=patient.mr_no)
        return redirect('diagnosis_detail', mr_no=patient.mr_no)

    # Auto-detect default grade for form if new diagnosis
    default_grade_id = None
    if not diagnosis or not diagnosis.grade_id:
        default_grade_id = latest_detected_grade_id

    from core.lookup_defaults import get_default_lookup_id
    default_site_id = get_default_lookup_id('site')
    default_staging_id = get_default_lookup_id('staging_system')

    return render(request, 'clinical/diagnosis_form.html', {
        'patient': patient,
        'diagnosis': diagnosis,
        'all_diagnoses': all_diagnoses,
        'is_new': is_new,
        'sites': sites,
        'histologies': histologies,
        'grades': grades,
        'default_grade_id': default_grade_id,
        'default_site_id': default_site_id,
        'default_staging_id': default_staging_id,
        'bases': bases,
        'staging_systems': staging_systems,
        'pathology_choices': pathology_choices,
    })


@login_required
def diagnosis_delete_view(request, mr_no, diagnosis_id):
    """Deletes (soft delete) a diagnosis record."""
    if not can_delete_records(request.user):
        messages.error(request, "Permission denied: Record deletion privileges required.")
        return redirect('diagnosis_detail', mr_no=mr_no)
    patient = get_object_or_404(Patient, mr_no=mr_no, soft_deleted=False)
    diag = get_object_or_404(Diagnosis, pk=diagnosis_id, patient=patient)
    was_primary = diag.is_current
    diag.soft_deleted = True
    diag.save()

    if was_primary:
        remaining = patient.diagnoses.filter(soft_deleted=False).first()
        if remaining:
            remaining.is_current = True
            remaining.save()

    AuditLog.objects.create(
        username=request.user.username,
        full_name=request.user.first_name,
        action="DELETE",
        table_affected="tblDiagnosis",
        record_ref=f"{patient.mr_no}-Diag#{diag.diagnosis_id}",
        notes=f"Deleted diagnosis #{diag.diagnosis_id}: {diag.diagnosis_description or diag.primary_site}"
    )
    messages.success(request, f"Diagnosis record #{diagnosis_id} removed.")
    return redirect('diagnosis_detail', mr_no=patient.mr_no)


@login_required
def diagnosis_set_primary_view(request, mr_no, diagnosis_id):
    """Sets the chosen diagnosis as the patient's primary diagnosis."""
    if not can_enter_clinical(request.user):
        messages.error(request, "Permission denied: Clinical entry privileges required.")
        return redirect('diagnosis_detail', mr_no=mr_no)
    patient = get_object_or_404(Patient, mr_no=mr_no, soft_deleted=False)
    patient.diagnoses.exclude(pk=diagnosis_id).update(is_current=False)
    diag = get_object_or_404(Diagnosis, pk=diagnosis_id, patient=patient)
    diag.is_current = True
    diag.save()
    messages.success(request, f"Diagnosis '{diag.diagnosis_description or diag.primary_site}' set as Primary.")
    return redirect('diagnosis_detail', mr_no=patient.mr_no)


def get_patient_baseline_height(patient, current_encounter=None):
    """
    Returns the known height (cm) for a patient from any recorded clinical encounter.
    In adult oncology, height is a fixed anthropometric parameter and must autopopulate
    in all subsequent examination forms once recorded.
    """
    if current_encounter and current_encounter.height and current_encounter.height > 0:
        return current_encounter.height

    enc_with_ht = patient.encounters.filter(
        soft_deleted=False,
        height__isnull=False,
        height__gt=0
    )
    if current_encounter and current_encounter.clinical_id:
        enc_with_ht = enc_with_ht.exclude(clinical_id=current_encounter.clinical_id)

    last_ht = enc_with_ht.order_by('-encounter_date', '-clinical_id').first()
    if last_ht and last_ht.height and last_ht.height > 0:
        return last_ht.height

    any_ht = patient.encounters.filter(soft_deleted=False, height__isnull=False, height__gt=0).order_by('-clinical_id').first()
    return any_ht.height if any_ht else None


def get_patient_latest_weight(patient, current_encounter=None):
    """
    Returns the most recently recorded weight (kg) for a patient.
    """
    if current_encounter and current_encounter.weight and current_encounter.weight > 0:
        return current_encounter.weight

    enc_with_wt = patient.encounters.filter(
        soft_deleted=False,
        weight__isnull=False,
        weight__gt=0
    )
    if current_encounter and current_encounter.clinical_id:
        enc_with_wt = enc_with_wt.exclude(clinical_id=current_encounter.clinical_id)

    last_wt = enc_with_wt.order_by('-encounter_date', '-clinical_id').first()
    if last_wt and last_wt.weight and last_wt.weight > 0:
        return last_wt.weight

    any_wt = patient.encounters.filter(soft_deleted=False, weight__isnull=False, weight__gt=0).order_by('-clinical_id').first()
    return any_wt.weight if any_wt else None


@login_required
def examination_detail_view(request, mr_no, enc_type='baseline'):
    """Replicates frmEncounter / frmExamination - Physical and pelvic exam."""
    patient = get_object_or_404(Patient, mr_no=mr_no, soft_deleted=False)

    # Determine encounter type
    enc_type_lower = enc_type.lower()
    if 'post-nact' in enc_type_lower or 'nact' in enc_type_lower:
        match_query = 'Post-NACT'
    elif 'brachy' in enc_type_lower:
        match_query = 'Pre-Brachy'
    elif 'follow' in enc_type_lower:
        match_query = 'Follow-up'
    else:
        match_query = 'Baseline'

    encounter_type_obj = EncounterType.objects.filter(encounter_type_name__icontains=match_query).first()
    if not encounter_type_obj:
        encounter_type_obj = EncounterType.objects.first()

    if 'post-nact' in enc_type_lower or (encounter_type_obj and 'nact' in encounter_type_obj.encounter_type_name.lower()):
        enc_slug = 'post-nact'
    elif 'brachy' in enc_type_lower or (encounter_type_obj and 'brachy' in encounter_type_obj.encounter_type_name.lower()):
        enc_slug = 'pre-brachy'
    else:
        enc_slug = 'baseline'

    encounter = patient.encounters.filter(
        encounter_type=encounter_type_obj,
        soft_deleted=False,
        brachy_session__isnull=True,
    ).first()
    ecog_scores = ECOGScore.objects.filter(is_active=True)

    # Pre-populate height and weight across all encounters for this patient
    initial_height = get_patient_baseline_height(patient, encounter)
    initial_weight = get_patient_latest_weight(patient, encounter)
    latest_history = patient.histories.filter(soft_deleted=False).order_by('-snapshot_date', '-history_id').first()

    if request.method == 'POST':
        if not can_enter_clinical(request.user):
            messages.error(request, "Permission denied: Your role does not allow entering or editing clinical examinations.")
            return redirect('patient_dashboard', mr_no=mr_no)
        tracked_enc = [
            'encounter_date', 'height', 'weight', 'ecog_id',
            'parametrial_invasion', 'para_left', 'para_right',
            'rectal_invasion', 'vaginal_invasion', 'vaginal_extent', 'bladder_invasion',
            'tumour_size_cm', 'tumour_size_2_cm', 'tumour_size_3_cm', 'tandem_length_cm',
        ]
        old_enc_snap = snapshot_fields(encounter, tracked_enc)
        if not encounter:
            encounter = Encounter(
                patient=patient,
                encounter_type=encounter_type_obj,
                entered_by=request.user.username
            )

        if enc_slug == 'baseline' or 'baseline' in enc_type_lower:
            default_enc_date = patient.date_of_registration or date.today()
        else:
            default_enc_date = date.today()
        encounter.encounter_date = request.POST.get('encounter_date') or default_enc_date

        ht_val = request.POST.get('height')
        if ht_val:
            try:
                encounter.height = float(ht_val)
            except (ValueError, TypeError):
                encounter.height = initial_height
        elif initial_height:
            encounter.height = initial_height
        else:
            encounter.height = None

        wt_val = request.POST.get('weight')
        if wt_val:
            try:
                encounter.weight = float(wt_val)
            except (ValueError, TypeError):
                encounter.weight = initial_weight
        elif initial_weight:
            encounter.weight = initial_weight
        else:
            encounter.weight = None

        encounter.ecog_id = request.POST.get('ecog_id') or None

        encounter.presenting_complaints = request.POST.get('presenting_complaints', '')
        encounter.examination_findings = request.POST.get('examination_findings', '')

        # Pelvic Examination (tri-state: True / False / None=Not Recorded)
        encounter.parametrial_invasion = parse_tristate_bool(request.POST.get('parametrial_invasion'))
        if encounter.parametrial_invasion is True:
            encounter.para_left = bool(request.POST.get('para_left'))
            encounter.para_right = bool(request.POST.get('para_right'))
            encounter.para_extent_left_cm, _ = parse_float_field(request.POST.get('para_extent_left_cm'), 'Left Parametrium (cm)', min_val=0.0, max_val=20.0)
            encounter.para_extent_right_cm, _ = parse_float_field(request.POST.get('para_extent_right_cm'), 'Right Parametrium (cm)', min_val=0.0, max_val=20.0)
        elif encounter.parametrial_invasion is False:
            encounter.para_left = False
            encounter.para_right = False
            encounter.para_extent_left_cm = None
            encounter.para_extent_right_cm = None
        else:
            encounter.para_left = None
            encounter.para_right = None
            encounter.para_extent_left_cm = None
            encounter.para_extent_right_cm = None

        encounter.rectal_invasion = parse_tristate_bool(request.POST.get('rectal_invasion'))
        encounter.vaginal_invasion = parse_tristate_bool(request.POST.get('vaginal_invasion'))
        if encounter.vaginal_invasion is True:
            encounter.vaginal_extent = (request.POST.get('vaginal_extent') or '').strip() or None
            dist_raw = (request.POST.get('vaginal_distal_introitus_cm') or '').strip()
            encounter.vaginal_distal_introitus_cm, _ = parse_float_field(dist_raw, 'Vaginal Distal Introitus (cm)', min_val=0.0, max_val=20.0)
        else:
            encounter.vaginal_extent = None
            encounter.vaginal_distal_introitus_cm = None
        encounter.bladder_invasion = parse_tristate_bool(request.POST.get('bladder_invasion'))

        encounter.tumour_size_cm, _ = parse_float_field(request.POST.get('tumour_size_cm'), 'Tumour Size D1 (cm)', min_val=0.0, max_val=30.0)
        encounter.tumour_size_2_cm, _ = parse_float_field(request.POST.get('tumour_size_2_cm'), 'Tumour Size D2 (cm)', min_val=0.0, max_val=30.0)
        encounter.tumour_size_3_cm, _ = parse_float_field(request.POST.get('tumour_size_3_cm'), 'Tumour Size D3 (cm)', min_val=0.0, max_val=30.0)

        # Pre-Brachy Uterine Sounding validation (mandatory, 0 allowed for unable to sound)
        if enc_slug == 'pre-brachy' or 'brachy' in enc_type_lower:
            tandem_raw = request.POST.get('tandem_length_cm')
            if tandem_raw is None or str(tandem_raw).strip() == '':
                messages.error(request, "Uterine sound length is mandatory for Pre-Brachytherapy examination (Enter 0 if uterus cannot be sounded).")
                svg_findings = encounter.svg_findings.filter(soft_deleted=False) if encounter and encounter.clinical_id else []
                return render(request, 'clinical/examination_form.html', {
                    'patient': patient,
                    'encounter': encounter,
                    'encounter_type': encounter_type_obj,
                    'ecog_scores': ecog_scores,
                    'svg_findings': svg_findings,
                    'enc_slug': enc_slug,
                    'initial_height': initial_height,
                    'initial_weight': initial_weight,
                    'latest_history': latest_history,
                })
            try:
                t_val = float(tandem_raw)
                encounter.tandem_length_cm = t_val
                encounter.tandem_sounded = (t_val > 0)
            except (ValueError, TypeError):
                messages.error(request, "Please enter a valid numeric value for uterine sound length (or 0).")
                svg_findings = encounter.svg_findings.filter(soft_deleted=False) if encounter and encounter.clinical_id else []
                return render(request, 'clinical/examination_form.html', {
                    'patient': patient,
                    'encounter': encounter,
                    'encounter_type': encounter_type_obj,
                    'ecog_scores': ecog_scores,
                    'svg_findings': svg_findings,
                    'enc_slug': enc_slug,
                    'initial_height': initial_height,
                    'initial_weight': initial_weight,
                    'latest_history': latest_history,
                })
        else:
            encounter.tandem_sounded = bool(request.POST.get('tandem_sounded'))
            encounter.tandem_length_cm = float(request.POST.get('tandem_length_cm')) if request.POST.get('tandem_length_cm') else None

        encounter.last_modified_by = request.user.username
        encounter.save()

        # Auto-populate SVG if requested or if diagram has never been initialized/modified
        from clinical.svg_generator import auto_populate_svg_from_encounter
        if bool(request.POST.get('auto_populate_svg')) or not encounter.svg_findings.exists():
            auto_populate_svg_from_encounter(encounter, user_username=request.user.username, force_overwrite=bool(request.POST.get('auto_populate_svg')))

        log_field_changes(
            request.user,
            'tblEncounter',
            f"{patient.mr_no}-Enc#{encounter.clinical_id}",
            old_enc_snap,
            encounter,
            tracked_enc,
            action="UPDATE" if old_enc_snap else "INSERT",
            notes=f"Saved examination ({encounter_type_obj.encounter_type_name})",
        )

        messages.success(request, f"{encounter_type_obj.encounter_type_name} examination for {patient.pt_name} saved.")
        if 'open_diagram' in request.POST:
            return redirect('ibs_diagram', encounter_id=encounter.clinical_id)
        if 'save_patient_dashboard' in request.POST:
            return redirect('patient_dashboard', mr_no=patient.mr_no)
        if 'save_next' in request.POST:
            if 'brachy' in enc_type_lower or (encounter_type_obj and 'brachy' in encounter_type_obj.encounter_type_name.lower()):
                return redirect('patient_dashboard', mr_no=patient.mr_no)
            return redirect('investigations_hub', mr_no=patient.mr_no)
        if 'save_stay' in request.POST:
            if 'post-nact' in enc_type_lower or (encounter_type_obj and 'nact' in encounter_type_obj.encounter_type_name.lower()):
                enc_slug = 'post-nact'
            elif 'brachy' in enc_type_lower or (encounter_type_obj and 'brachy' in encounter_type_obj.encounter_type_name.lower()):
                enc_slug = 'pre-brachy'
            else:
                enc_slug = 'baseline'
            return redirect('examination_detail', mr_no=patient.mr_no, enc_type=enc_slug)
        return redirect('dashboard')

    # Fetch marked SVG findings for display
    svg_findings = encounter.svg_findings.filter(soft_deleted=False) if encounter else []

    # Pre-populate height and weight across all encounters for this patient
    initial_height = get_patient_baseline_height(patient, encounter)
    initial_weight = get_patient_latest_weight(patient, encounter)

    if encounter:
        if not encounter.height and initial_height:
            encounter.height = initial_height
        if not encounter.weight and initial_weight:
            encounter.weight = initial_weight

    if 'post-nact' in enc_type_lower or (encounter_type_obj and 'nact' in encounter_type_obj.encounter_type_name.lower()):
        enc_slug = 'post-nact'
    elif 'brachy' in enc_type_lower or (encounter_type_obj and 'brachy' in encounter_type_obj.encounter_type_name.lower()):
        enc_slug = 'pre-brachy'
    else:
        enc_slug = 'baseline'

    return render(request, 'clinical/examination_form.html', {
        'patient': patient,
        'encounter': encounter,
        'encounter_type': encounter_type_obj,
        'ecog_scores': ecog_scores,
        'svg_findings': svg_findings,
        'enc_slug': enc_slug,
        'initial_height': initial_height,
        'initial_weight': initial_weight,
        'latest_history': latest_history,
    })


def _resolve_enc_slug(encounter):
    """Maps an Encounter's EncounterType to the examination URL slug without matching 'Pre-Treatment' as 'pre-brachy'."""
    enc_type_name = encounter.encounter_type.encounter_type_name.lower() if (encounter and encounter.encounter_type) else ""
    if 'post-nact' in enc_type_name or 'nact' in enc_type_name:
        return 'post-nact'
    if 'brachy' in enc_type_name:
        return 'pre-brachy'
    return 'baseline'


@login_required
def ibs_diagram_view(request, encounter_id):
    """Replicates IBS_Wrapper.html inside Access - Interactive pelvic diagram."""
    encounter = get_object_or_404(Encounter, clinical_id=encounter_id)
    patient = encounter.patient

    # Load existing findings
    findings = encounter.svg_findings.filter(soft_deleted=False).select_related('region')
    initial_marks = ",".join([f.region.region_code for f in findings if f.region])

    enc_slug = _resolve_enc_slug(encounter)

    return_to = request.GET.get('return_to', '')
    fu_id = request.GET.get('fu_id', '')
    course_id = request.GET.get('course_id', '')
    session_id = request.GET.get('session_id', '')

    return render(request, 'clinical/ibs_diagram.html', {
        'encounter': encounter,
        'patient': patient,
        'initial_marks': initial_marks,
        'enc_slug': enc_slug,
        'return_to': return_to,
        'fu_id': fu_id,
        'course_id': course_id,
        'session_id': session_id,
    })


@login_required
def save_diagram_findings_view(request, encounter_id):
    """Saves marked anatomical regions into tblClinicalSVGFindings."""
    encounter = get_object_or_404(Encounter, clinical_id=encounter_id)
    patient = encounter.patient

    if request.method == 'POST':
        if not can_enter_clinical(request.user):
            return JsonResponse({'status': 'error', 'message': 'Permission denied: Clinical entry privileges required.'}, status=403)
        marked_regions_str = request.POST.get('marked_regions', '').strip()
        marked_codes = list(dict.fromkeys(c.strip() for c in marked_regions_str.split(',') if c.strip()))

        # Deactivate previous findings not in the new list
        current_findings = {f.region.region_code: f for f in encounter.svg_findings.select_related('region')}
        
        # Soft delete deselected
        for code, f in current_findings.items():
            if code not in marked_codes and not f.soft_deleted:
                f.soft_deleted = True
                f.last_modified_by = request.user.username
                f.save()

        # Add or reactivate selected
        for code in marked_codes:
            region = SVGRegion.objects.filter(region_code=code).first()
            if not region:
                continue

            finding, created = ClinicalSVGFinding.objects.get_or_create(
                encounter=encounter,
                region=region,
                defaults={
                    'entered_by': request.user.username,
                    'soft_deleted': False
                }
            )
            if not created and finding.soft_deleted:
                finding.soft_deleted = False
                finding.last_modified_by = request.user.username
                finding.save()

        AuditLog.objects.create(
            username=request.user.username,
            full_name=request.user.first_name,
            action="UPDATE",
            table_affected="tblClinicalSVGFindings",
            record_ref=f"Encounter#{encounter.clinical_id}",
            notes=f"Updated anatomical diagram findings: {len(marked_codes)} regions marked"
        )

        messages.success(request, f"Saved {len(marked_codes)} marked anatomical region(s) for {patient.pt_name}.")
        return_to = request.GET.get('return_to') or request.POST.get('return_to')
        fu_id = request.GET.get('fu_id') or request.POST.get('fu_id')
        course_id = request.GET.get('course_id') or request.POST.get('course_id')
        session_id = request.GET.get('session_id') or request.POST.get('session_id')
        if return_to == 'brachy_session':
            if course_id and session_id:
                return redirect('brachy_session_edit', mr_no=patient.mr_no, course_id=course_id, session_id=session_id)
            linked_sess = getattr(encounter, 'brachy_session', None)
            if linked_sess:
                return redirect('brachy_session_edit', mr_no=patient.mr_no, course_id=linked_sess.brachy_course_id, session_id=linked_sess.brachy_session_id)
        if return_to == 'followup':
            if fu_id:
                return redirect('followup_edit', mr_no=patient.mr_no, followup_id=fu_id)
            fu = getattr(encounter, 'followup_records', None) or getattr(encounter, 'follow_up_records', None) or getattr(encounter, 'followupstatus_set', None)
            if fu and fu.filter(soft_deleted=False).exists():
                return redirect('followup_edit', mr_no=patient.mr_no, followup_id=fu.filter(soft_deleted=False).first().follow_up_status_id)
            return redirect('followup_list', mr_no=patient.mr_no)

        enc_slug = _resolve_enc_slug(encounter)
        return redirect('examination_detail', mr_no=patient.mr_no, enc_type=enc_slug)

    return redirect('ibs_diagram', encounter_id=encounter.clinical_id)


@login_required
def auto_populate_svg_view(request, encounter_id):
    """Explicitly auto-populates the SVG anatomical diagram from the encounter's examination findings."""
    encounter = get_object_or_404(Encounter, clinical_id=encounter_id)
    if not can_enter_clinical(request.user):
        messages.error(request, "Permission denied: Clinical entry privileges required.")
        return redirect('ibs_diagram', encounter_id=encounter_id)
    from clinical.svg_generator import auto_populate_svg_from_encounter
    codes = auto_populate_svg_from_encounter(encounter, user_username=request.user.username, force_overwrite=True)
    messages.success(request, f"Successfully auto-populated {len(codes)} anatomical pelvic zone(s) on the IBS diagram from examination findings.")
    return_to = request.GET.get('return_to')
    fu_id = request.GET.get('fu_id')
    course_id = request.GET.get('course_id')
    session_id = request.GET.get('session_id')
    if request.GET.get('redirect') == 'diagram':
        params = []
        if return_to:
            params.append(f"return_to={return_to}")
        if fu_id:
            params.append(f"fu_id={fu_id}")
        if course_id:
            params.append(f"course_id={course_id}")
        if session_id:
            params.append(f"session_id={session_id}")
        query = ("?" + "&".join(params)) if params else ""
        return redirect(f"/clinical/encounter/{encounter.clinical_id}/diagram/{query}")
    if return_to == 'brachy_session':
        if course_id and session_id:
            return redirect('brachy_session_edit', mr_no=encounter.patient.mr_no, course_id=course_id, session_id=session_id)
        linked_sess = getattr(encounter, 'brachy_session', None)
        if linked_sess:
            return redirect('brachy_session_edit', mr_no=encounter.patient.mr_no, course_id=linked_sess.brachy_course_id, session_id=linked_sess.brachy_session_id)
    if return_to == 'followup':
        if fu_id:
            return redirect('followup_edit', mr_no=encounter.patient.mr_no, followup_id=fu_id)
        return redirect('followup_list', mr_no=encounter.patient.mr_no)

    enc_slug = _resolve_enc_slug(encounter)
    return redirect('examination_detail', mr_no=encounter.patient.mr_no, enc_type=enc_slug)


@login_required
def auto_populate_previous_diagram_view(request, encounter_id):
    """
    Auto-populates the SVG clinical diagram with examination findings from the previous encounter.
    For Pre-Brachy: Looks for Post-NACT first, then Baseline.
    For Post-NACT: Looks for Baseline.
    If no previous encounter or no previous findings recorded (e.g. outside EBRT / brachy-only):
        Displays message 'No previous findings recorded'.
    """
    if not can_enter_clinical(request.user):
        messages.error(request, "Permission denied: Clinical entry privileges required.")
        return redirect('ibs_diagram', encounter_id=encounter_id)
    encounter = get_object_or_404(Encounter, clinical_id=encounter_id)
    patient = encounter.patient
    current_type_name = encounter.encounter_type.encounter_type_name.lower() if encounter.encounter_type else ""

    prior_encounter = None
    linked_sess = getattr(encounter, 'brachy_session', None)
    return_to = request.GET.get('return_to', '')
    course_id = request.GET.get('course_id', '')
    session_id = request.GET.get('session_id', '')

    if linked_sess:
        # Look for previous application's clinical encounter in the same brachy course
        prev_sessions = linked_sess.brachy_course.sessions.filter(
            session_number__lt=linked_sess.session_number,
            clinical_encounter__isnull=False
        ).select_related('clinical_encounter').order_by('-session_number')
        for ps in prev_sessions:
            if ps.clinical_encounter and ps.clinical_encounter.svg_findings.filter(soft_deleted=False).exists():
                prior_encounter = ps.clinical_encounter
                break
        if not prior_encounter:
            prior_preb = patient.encounters.filter(
                soft_deleted=False,
                brachy_session__isnull=True,
                encounter_type__encounter_type_name__icontains='Pre-Brachy'
            ).exclude(clinical_id=encounter.clinical_id).order_by('-encounter_date').first()
            if prior_preb and prior_preb.svg_findings.filter(soft_deleted=False).exists():
                prior_encounter = prior_preb
        if not prior_encounter:
            prior_encounter = patient.encounters.filter(
                soft_deleted=False,
                brachy_session__isnull=True,
                encounter_type__encounter_type_name__icontains='Baseline'
            ).exclude(clinical_id=encounter.clinical_id).order_by('-encounter_date').first()
    elif 'brachy' in current_type_name:
        # Check Post-NACT first
        prior_nact = patient.encounters.filter(
            soft_deleted=False,
            encounter_type__encounter_type_name__icontains='Post-NACT'
        ).exclude(clinical_id=encounter.clinical_id).order_by('-encounter_date').first()

        if prior_nact and prior_nact.svg_findings.filter(soft_deleted=False).exists():
            prior_encounter = prior_nact
        else:
            # Check Baseline
            prior_base = patient.encounters.filter(
                soft_deleted=False,
                encounter_type__encounter_type_name__icontains='Baseline'
            ).exclude(clinical_id=encounter.clinical_id).order_by('-encounter_date').first()
            if prior_base and prior_base.svg_findings.filter(soft_deleted=False).exists():
                prior_encounter = prior_base
            elif prior_nact:
                prior_encounter = prior_nact
            elif prior_base:
                prior_encounter = prior_base
    elif 'post-nact' in current_type_name or 'nact' in current_type_name:
        # Check Baseline
        prior_base = patient.encounters.filter(
            soft_deleted=False,
            encounter_type__encounter_type_name__icontains='Baseline'
        ).exclude(clinical_id=encounter.clinical_id).order_by('-encounter_date').first()
        prior_encounter = prior_base
    else:
        # Other or Baseline: look for any earlier encounter
        prior_encounter = patient.encounters.filter(
            soft_deleted=False,
            encounter_date__lt=encounter.encounter_date
        ).exclude(clinical_id=encounter.clinical_id).order_by('-encounter_date').first()

    # Determine enc_slug
    enc_slug = _resolve_enc_slug(encounter)

    # Check if prior encounter has any SVG findings
    prior_findings = prior_encounter.svg_findings.filter(soft_deleted=False) if prior_encounter else None

    if not prior_findings or not prior_findings.exists():
        messages.info(request, "No previous findings recorded")
        if request.GET.get('redirect') == 'exam':
            if return_to == 'brachy_session' and course_id and session_id:
                return redirect('brachy_session_edit', mr_no=patient.mr_no, course_id=course_id, session_id=session_id)
            return redirect('examination_detail', mr_no=patient.mr_no, enc_type=enc_slug)
        params = []
        if return_to:
            params.append(f"return_to={return_to}")
        if course_id:
            params.append(f"course_id={course_id}")
        if session_id:
            params.append(f"session_id={session_id}")
        query = ("?" + "&".join(params)) if params else ""
        return redirect(f"/clinical/encounter/{encounter.clinical_id}/diagram/{query}")

    # Copy findings from prior_encounter to current encounter
    copied_count = 0
    for pf in prior_findings:
        finding, created = ClinicalSVGFinding.objects.get_or_create(
            encounter=encounter,
            region=pf.region,
            defaults={
                'involvement_type': pf.involvement_type,
                'lesion_type': pf.lesion_type,
                'depth_of_invasion': pf.depth_of_invasion,
                'bleeds_on_touch': pf.bleeds_on_touch,
                'necrotic': pf.necrotic,
                'region_notes': pf.region_notes,
                'entered_by': request.user.username,
                'soft_deleted': False
            }
        )
        if not created and finding.soft_deleted:
            finding.soft_deleted = False
            finding.involvement_type = pf.involvement_type
            finding.lesion_type = pf.lesion_type
            finding.depth_of_invasion = pf.depth_of_invasion
            finding.bleeds_on_touch = pf.bleeds_on_touch
            finding.necrotic = pf.necrotic
            finding.region_notes = pf.region_notes
            finding.last_modified_by = request.user.username
            finding.save()
        copied_count += 1

    encounter.autopopulated_from_clinical_id = prior_encounter.clinical_id
    encounter.save()

    source_label = prior_encounter.encounter_type.encounter_type_name if prior_encounter.encounter_type else "previous examination"
    messages.success(request, f"Previous examination findings successfully auto-populated from {source_label} ({copied_count} anatomical zone(s) mapped).")

    if request.GET.get('redirect') == 'exam':
        if return_to == 'brachy_session' and course_id and session_id:
            return redirect('brachy_session_edit', mr_no=patient.mr_no, course_id=course_id, session_id=session_id)
        return redirect('examination_detail', mr_no=patient.mr_no, enc_type=enc_slug)
    params = []
    if return_to:
        params.append(f"return_to={return_to}")
    if course_id:
        params.append(f"course_id={course_id}")
    if session_id:
        params.append(f"session_id={session_id}")
    query = ("?" + "&".join(params)) if params else ""
    return redirect(f"/clinical/encounter/{encounter.clinical_id}/diagram/{query}")


@login_required
def examination_pdf_view(request, mr_no, enc_type='baseline'):
    """Generates and serves A4 PDF report of Clinical Examination, Populated IBS Diagrams and Chronological Imaging."""
    if not can_view_reports(request.user):
        messages.error(request, "Permission denied: Your role does not allow generating reports.")
        return redirect('patient_dashboard', mr_no=mr_no)
    from django.http import HttpResponse
    patient = get_object_or_404(Patient, mr_no=mr_no, soft_deleted=False)

    from clinical.pdf_examination import build_examination_investigation_pdf
    buf = build_examination_investigation_pdf(patient)
    response = HttpResponse(buf.getvalue(), content_type='application/pdf')
    filename = f"Examination_Imaging_Report_{patient.mr_no}.pdf"
    response['Content-Disposition'] = f'inline; filename="{filename}"'
    return response


@login_required
def surgery_detail_view(request, mr_no, surgery_id=None):
    """Add or edit Definitive Oncology Surgery & Structured Surgical Pathology."""
    if not can_view_patients(request.user):
        messages.error(request, "Permission denied.")
        return redirect('dashboard')
    patient = get_object_or_404(Patient, mr_no=mr_no, soft_deleted=False)
    surgeries = patient.surgeries.filter(soft_deleted=False).order_by('-surgery_date', '-surgery_id')
    surgery = get_object_or_404(SurgeryRecord, surgery_id=surgery_id, patient=patient) if surgery_id else None

    if request.method == 'POST':
        if not can_enter_clinical(request.user):
            messages.error(request, "Permission denied: Clinical entry privileges required.")
            return redirect('patient_dashboard', mr_no=mr_no)
        from core.validation import parse_int_field
        from datetime import datetime
        proc_name = (request.POST.get('procedure_name') or '').strip()
        if not proc_name:
            messages.error(request, "Validation Failed: Surgical procedure name is required.")
            return redirect('surgery_detail', mr_no=mr_no)

        s_date_raw = (request.POST.get('surgery_date') or '').strip()
        s_date = None
        if s_date_raw:
            try:
                s_date = datetime.strptime(s_date_raw, '%Y-%m-%d').date()
                if s_date > date.today():
                    messages.error(request, "Validation Failed: Surgery Date cannot be in the future.")
                    return redirect('surgery_detail', mr_no=mr_no)
            except ValueError:
                messages.error(request, "Validation Failed: Surgery Date must be YYYY-MM-DD.")
                return redirect('surgery_detail', mr_no=mr_no)

        n_exam, err_ne = parse_int_field(request.POST.get('nodes_examined'), 'Nodes Examined', min_val=0, max_val=200)
        n_pos, err_np = parse_int_field(request.POST.get('nodes_positive'), 'Positive Nodes', min_val=0, max_val=200)
        if err_ne or err_np:
            messages.error(request, f"Validation Failed: {err_ne or err_np}")
            return redirect('surgery_detail', mr_no=mr_no)
        if n_exam is not None and n_pos is not None and n_pos > n_exam:
            messages.error(request, "Validation Failed: Positive nodes cannot exceed examined nodes.")
            return redirect('surgery_detail', mr_no=mr_no)

        if not surgery:
            surgery = SurgeryRecord(patient=patient, entered_by=request.user.username)
        tracked_s = [
            'surgery_date', 'procedure_name', 'surgical_intent', 'lvsi',
            'margin_status', 'myometrial_invasion', 'nodes_examined',
            'nodes_positive', 'nodal_status', 'parametrial_involvement_path',
        ]
        old_snap = snapshot_fields(surgery, tracked_s)
        surgery.surgery_date = s_date
        surgery.procedure_name = proc_name
        surgery.surgical_intent = (request.POST.get('surgical_intent') or '').strip() or None
        surgery.lvsi = parse_tristate_bool(request.POST.get('lvsi'))
        surgery.margin_status = (request.POST.get('margin_status') or '').strip() or None
        surgery.myometrial_invasion = (request.POST.get('myometrial_invasion') or '').strip() or None
        surgery.nodes_examined = n_exam
        surgery.nodes_positive = n_pos
        surgery.nodal_status = (request.POST.get('nodal_status') or '').strip() or None
        surgery.parametrial_involvement_path = parse_tristate_bool(request.POST.get('parametrial_involvement_path'))
        surgery.pathology_notes = request.POST.get('pathology_notes', '')
        surgery.last_modified_by = request.user.username
        surgery.save()

        log_field_changes(
            request.user, 'tblSurgeryRecord', f"{patient.mr_no}-Surg#{surgery.surgery_id}",
            old_snap, surgery, tracked_s, action="UPDATE" if surgery_id else "INSERT",
            notes=f"Saved surgery record: {surgery.procedure_name}",
        )
        messages.success(request, f"Surgery record '{surgery.procedure_name}' saved.")
        if 'save_patient_dashboard' in request.POST:
            return redirect('patient_dashboard', mr_no=patient.mr_no)
        return redirect('surgery_detail', mr_no=patient.mr_no)

    return render(request, 'clinical/surgery_form.html', {
        'patient': patient,
        'surgery': surgery,
        'surgeries': surgeries,
        'intent_choices': SurgeryRecord.SURGICAL_INTENT_CHOICES,
        'margin_choices': SurgeryRecord.MARGIN_STATUS_CHOICES,
        'myo_choices': SurgeryRecord.MYOMETRIAL_INVASION_CHOICES,
        'nodal_choices': SurgeryRecord.NODAL_STATUS_CHOICES,
    })


@login_required
def surgery_delete_view(request, mr_no, surgery_id):
    if not can_delete_records(request.user):
        messages.error(request, "Permission denied: Record deletion privileges required.")
        return redirect('surgery_detail', mr_no=mr_no)
    if request.method == 'POST':
        patient = get_object_or_404(Patient, mr_no=mr_no, soft_deleted=False)
        surgery = get_object_or_404(SurgeryRecord, surgery_id=surgery_id, patient=patient)
        surgery.soft_deleted = True
        surgery.save(update_fields=['soft_deleted'])
        AuditLog.objects.create(
            username=request.user.username, full_name=request.user.first_name,
            action='DELETE', table_affected='tblSurgeryRecord',
            record_ref=f"{patient.mr_no}-Surg#{surgery.surgery_id}",
            notes=f"Soft-deleted surgery: {surgery.procedure_name}",
        )
        messages.success(request, "Surgery record removed.")
    return redirect('surgery_detail', mr_no=mr_no)
