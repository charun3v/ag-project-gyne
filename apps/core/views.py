import csv
import json
import os
import shutil
from datetime import date
from django.shortcuts import render, redirect, get_object_or_404
from django.contrib.auth import authenticate, login, logout
from django.contrib.auth.models import User
from django.contrib.auth.decorators import login_required
from django.contrib import messages
from django.http import HttpResponse, HttpResponseBadRequest, FileResponse, Http404, JsonResponse
from django.utils import timezone
from django.db import transaction
from django.db.models import Count, Q

from core.models import ApprovalAudit, AuditLog
from core.permissions import (
    is_admin_user,
    can_delete_patient,
    can_manage_users,
    can_export_data,
    can_manage_roles,
    ROLE_CAPABILITY_CATEGORIES,
    ALL_CAPABILITY_FIELDS,
)
from patients.models import Patient
from clinical.models import Diagnosis, Encounter, ClinicalHistory
from radiotherapy.models import EBRTCourse, BrachyCourse
from systemic.models import NACTCourse, AdjuvantChemoCourse
from investigations.models import BloodInvestigation, ImagingInvestigation, PathologyInvestigation, MolecularInvestigation
from followup.models import FollowUpStatus
from documents.models import PatientDocument

def login_view(request):
    if request.user.is_authenticated:
        return redirect('dashboard')
    if request.method == 'POST':
        u = request.POST.get('username', '').strip()
        p = request.POST.get('password', '').strip()

        # Case-insensitive lookup to support 'Admin', 'admin', 'N3v', etc.
        user_match = User.objects.filter(username__iexact=u).first()
        lookup_username = user_match.username if user_match else u

        from core.audit import log_auth_event
        from datetime import timedelta

        match_profile = getattr(user_match, 'profile', None) if user_match else None
        if match_profile and match_profile.locked_until and match_profile.locked_until > timezone.now():
            remaining_mins = max(1, int((match_profile.locked_until - timezone.now()).total_seconds() // 60) + 1)
            log_auth_event(
                'LOCKOUT',
                lookup_username,
                full_name=user_match.first_name if user_match else '',
                notes=f"Blocked login attempt during active lockout ({remaining_mins} min remaining).",
            )
            messages.error(
                request,
                f"Account temporarily locked due to repeated failed login attempts. Try again in {remaining_mins} minute(s)."
            )
            return render(request, 'core/login.html')

        user = authenticate(request, username=lookup_username, password=p)
        if user is not None:
            profile = getattr(user, 'profile', None)
            if profile and not profile.is_approved:
                messages.warning(
                    request,
                    "Your account is awaiting Admin approval. Please wait for Admin approval before logging in."
                )
                return render(request, 'core/login.html')
            if profile and (profile.failed_login_count or profile.locked_until):
                profile.failed_login_count = 0
                profile.locked_until = None
                profile.save(update_fields=['failed_login_count', 'locked_until'])
            login(request, user)
            log_auth_event(
                'LOGIN',
                user.username,
                full_name=user.first_name,
                notes="User logged in successfully.",
            )
            messages.success(request, f"Welcome back, {user.first_name or user.username}!")
            return redirect('dashboard')
        else:
            # Distinguish pending-approval / inactive accounts from wrong password
            if user_match and user_match.check_password(p):
                profile = getattr(user_match, 'profile', None)
                if profile and not profile.is_approved:
                    messages.warning(
                        request,
                        "Your account is awaiting Admin approval. Please wait for Admin approval before logging in."
                    )
                    return render(request, 'core/login.html')
                elif not user_match.is_active:
                    messages.error(
                        request,
                        "Your account is deactivated. Please contact an Administrator."
                    )
                    return render(request, 'core/login.html')

            log_auth_event(
                'LOGIN_FAIL',
                lookup_username or u,
                full_name=user_match.first_name if user_match else '',
                notes="Failed login attempt (invalid credentials).",
            )
            if match_profile:
                match_profile.failed_login_count = (match_profile.failed_login_count or 0) + 1
                match_profile.last_failed_login = timezone.now()
                if match_profile.failed_login_count >= 5:
                    match_profile.locked_until = timezone.now() + timedelta(minutes=15)
                    match_profile.save(update_fields=['failed_login_count', 'last_failed_login', 'locked_until'])
                    log_auth_event(
                        'LOCKOUT',
                        lookup_username,
                        full_name=user_match.first_name if user_match else '',
                        notes=f"Account locked for 15 minutes after {match_profile.failed_login_count} failed login attempts.",
                    )
                    messages.error(
                        request,
                        "Too many failed login attempts. Account locked for 15 minutes."
                    )
                    return render(request, 'core/login.html')
                match_profile.save(update_fields=['failed_login_count', 'last_failed_login'])

            messages.error(request, "Invalid username or password. Please verify credentials.")
    return render(request, 'core/login.html')


def register_account_view(request):
    """
    Public registration page accessible from the Login screen.
    Creates an inactive, unapproved account (is_active=False, is_approved=False)
    requiring Administrator review & approval before the user can log in.
    """
    if request.user.is_authenticated:
        return redirect('dashboard')

    from core.models import Role, UserProfile, PREFIX_CHOICES

    prefixes = [p[0] for p in PREFIX_CHOICES]
    roles = Role.objects.filter(is_active=True).exclude(
        role_name__iexact='Admin'
    ).exclude(
        role_name__iexact='SubAdmin'
    ).order_by('display_order', 'role_name')

    if request.method == 'POST':
        prefix = request.POST.get('prefix', 'Dr.').strip()
        if prefix not in prefixes:
            prefix = 'Dr.'
        first_name = request.POST.get('first_name', '').strip()
        username = request.POST.get('username', '').strip()
        password = request.POST.get('password', '').strip()
        confirm_password = request.POST.get('confirm_password', '').strip()
        role_id = request.POST.get('role_id', '').strip()

        errors = []
        if not first_name:
            errors.append("Full Name is required.")
        if not username:
            errors.append("Username / Login ID is required.")
        elif ' ' in username:
            errors.append("Username cannot contain spaces.")
        if not password:
            errors.append("Password is required.")
        elif len(password) < 6:
            errors.append("Password must be at least 6 characters long.")
        if password != confirm_password:
            errors.append("Passwords do not match. Please retype carefully.")
        if username and User.objects.filter(username__iexact=username).exists():
            errors.append(f"Username '{username}' already exists. Please choose a different username.")

        if errors:
            for err in errors:
                messages.error(request, err)
            return render(request, 'core/register_account.html', {
                'prefixes': prefixes,
                'roles': roles,
                'selected_prefix': prefix,
                'first_name': first_name,
                'username': username,
                'selected_role_id': int(role_id) if role_id.isdigit() else None,
            })

        role_obj = Role.objects.filter(role_id=role_id, is_active=True).first() if role_id.isdigit() else None
        if not role_obj or role_obj.role_name.strip().lower() in ('admin', 'subadmin'):
            role_obj = Role.objects.filter(role_name__icontains='Resident', is_active=True).first() or roles.first()

        with transaction.atomic():
            new_user = User.objects.create_user(
                username=username,
                first_name=first_name,
                password=password,
                is_active=False,
                is_staff=False,
                is_superuser=False,
            )
            UserProfile.objects.create(
                user=new_user,
                prefix=prefix,
                role=role_obj,
                user_level=role_obj.role_name if role_obj else 'Standard',
                is_approved=False,
            )
            AuditLog.objects.create(
                username=new_user.username,
                full_name=f"{prefix} {first_name}".strip(),
                action="REGISTER",
                table_affected="tblUsers",
                record_ref=f"User:{new_user.username}",
                notes=f"Self-registered account for {prefix} {first_name} (Requested role: {role_obj.role_name if role_obj else 'None'}). Pending Admin approval."
            )

        messages.success(
            request,
            "Account registration submitted successfully! Please wait for Admin approval before logging in."
        )
        return redirect('login')

    return render(request, 'core/register_account.html', {
        'prefixes': prefixes,
        'roles': roles,
        'selected_prefix': 'Dr.',
    })

def logout_view(request):
    if request.user.is_authenticated:
        from core.audit import log_auth_event
        log_auth_event('LOGOUT', request.user.username, full_name=request.user.first_name, notes="User logged out.")
    logout(request)
    messages.info(request, "You have been logged out.")
    return redirect('login')

@login_required
def dashboard_view(request, mr_no=None):
    """
    Central clinical dashboard replicating frmDashboard and continuous frmDashboardPatientRow.
    Computes status badges for each of the 11 workflow tiles per patient.
    If mr_no is specified, serves the Patient-Specific Dashboard for that single patient.
    Otherwise, displays the 15 most recent patients opened by the logged-in user.
    """
    from core.recent_patients import get_user_recent_mr_nos, record_patient_opened

    if not mr_no:
        mr_no = request.GET.get('mr_no')

    single_patient = None
    is_single_patient = False

    if mr_no:
        single_patient = get_object_or_404(Patient, mr_no=mr_no, soft_deleted=False)
        is_single_patient = True
        record_patient_opened(request.user, mr_no)
        patients_list = [single_patient]
    else:
        recent_mr_nos = get_user_recent_mr_nos(request.user, limit=15)
        pts = Patient.objects.filter(mr_no__in=recent_mr_nos, soft_deleted=False).prefetch_related(
            'diagnoses__primary_site', 'encounters__encounter_type', 'histories',
            'ebrt_courses__course_status', 'brachy_courses__course_status',
            'nact_courses__nact_status', 'adjuvant_courses__chemo_status',
            'follow_up_records__disease_status', 'documents',
            'blood_tests', 'imaging_studies', 'pathology_reports', 'molecular_tests'
        )
        pts_by_mr = {p.mr_no: p for p in pts}
        # Maintain exact chronological order of recent user access
        patients_list = [pts_by_mr[m] for m in recent_mr_nos if m in pts_by_mr]

    patients_data = []
    for pt in patients_list:
        # Demographics: Complete if phone, age/dob, and address/district present
        demographics_completed = bool(pt.phone and (pt.date_of_birth or pt.age) and (pt.address or pt.district or pt.state))
        demographics_tile_class = 'tile-done' if demographics_completed else 'tile-partial'
        demographics_status_text = '✓ Done' if demographics_completed else 'Edit'

        # Diagnosis
        diag_list = list(pt.diagnoses.filter(soft_deleted=False).order_by('-is_current', 'diagnosis_sequence', '-date_of_diagnosis'))
        curr_diag = diag_list[0] if diag_list else None
        diag_count = len(diag_list)
        site_name = curr_diag.primary_site.site if (curr_diag and curr_diag.primary_site) else "Gynae Oncology"
        stage_text = curr_diag.stage_text if curr_diag else ""
        all_diag_desc = "; ".join([d.diagnosis_description or (f"{d.primary_site.site if d.primary_site else 'Cancer'} Stage {d.stage_text or '—'}") for d in diag_list])

        if not curr_diag:
            diagnosis_tile_class = ''
            diagnosis_status_text = '—'
        else:
            diagnosis_completed = bool(curr_diag.primary_site and curr_diag.stage_text and curr_diag.histology)
            diagnosis_tile_class = 'tile-done' if diagnosis_completed else 'tile-partial'
            if diagnosis_completed:
                diagnosis_status_text = f"✓ {diag_count} Diag" if diag_count > 1 else f"✓ Stage {stage_text or 'Done'}"
            else:
                diagnosis_status_text = 'Incomplete'

        # History
        hist_list = list(pt.histories.filter(soft_deleted=False).order_by('-snapshot_date'))
        curr_hist = hist_list[0] if hist_list else None
        if not curr_hist:
            history_tile_class = ''
            history_status_text = '—'
        else:
            history_completed = bool(
                curr_hist.bleeding_pv or curr_hist.water_discharge_pv or curr_hist.dyspareunia or curr_hist.loin_pain or
                curr_hist.hpi or curr_hist.hypertension or curr_hist.hypothyroidism or curr_hist.diabetic or
                curr_hist.seizures or curr_hist.past_med_surg or curr_hist.smoking or curr_hist.tobacco_chewing or
                curr_hist.prior_radiation or curr_hist.previous_surgery or curr_hist.comorbidity_notes
            )
            history_tile_class = 'tile-done' if history_completed else 'tile-partial'
            history_status_text = '✓ Done' if history_completed else 'Incomplete'

        # Baseline Exam
        base_enc = pt.encounters.filter(encounter_type__encounter_type_name__icontains='Baseline', soft_deleted=False).first()
        if not base_enc:
            baseline_exam_tile_class = ''
            baseline_exam_status_text = '—'
        else:
            base_completed = bool(base_enc.tumour_size_cm is not None or base_enc.examination_findings or base_enc.findings_locked or base_enc.parametrial_invasion)
            baseline_exam_tile_class = 'tile-done' if base_completed else 'tile-partial'
            baseline_exam_status_text = f"✓ {base_enc.encounter_date.strftime('%d %b')}" if base_completed else 'Incomplete'

        # Pre-Brachy Exam
        preb_enc = pt.encounters.filter(encounter_type__encounter_type_name__icontains='Pre-Brachy', soft_deleted=False).first()
        if not preb_enc:
            prebrachy_exam_tile_class = ''
            prebrachy_exam_status_text = '—'
        else:
            preb_completed = bool(preb_enc.tumour_size_cm is not None or preb_enc.examination_findings or preb_enc.findings_locked or preb_enc.tandem_sounded)
            prebrachy_exam_tile_class = 'tile-done' if preb_completed else 'tile-partial'
            prebrachy_exam_status_text = '✓ Done' if preb_completed else 'Incomplete'

        # Post-NACT Exam
        postnact_enc = pt.encounters.filter(encounter_type__encounter_type_name__icontains='Post-NACT', soft_deleted=False).first()
        if not postnact_enc:
            postnact_exam_tile_class = ''
        else:
            postnact_completed = bool(postnact_enc.tumour_size_cm is not None or postnact_enc.examination_findings or postnact_enc.findings_locked)
            postnact_exam_tile_class = 'tile-done' if postnact_completed else 'tile-partial'

        # Investigations
        has_blood = pt.blood_tests.filter(soft_deleted=False).exists()
        has_img = pt.imaging_studies.filter(soft_deleted=False).exists()
        has_path = pt.pathology_reports.filter(soft_deleted=False).exists()
        has_mol = pt.molecular_tests.filter(soft_deleted=False).exists()
        has_inv = has_blood or has_img or has_path or has_mol
        if not has_inv:
            investigations_tile_class = ''
            investigations_status_text = '—'
        else:
            inv_completed = bool(has_blood and has_img and has_path)
            investigations_tile_class = 'tile-done' if inv_completed else 'tile-partial'
            investigations_status_text = '✓ Complete' if inv_completed else 'Partial'

        # Treatments
        # NACT
        # NACT
        nact = pt.nact_courses.filter(soft_deleted=False).first()
        if not nact or (not nact.nact_received and nact.treatment_status == 'PLANNED'):
            nact_tile_class = ''
            nact_status_text = '—'
        else:
            nact_completed = bool(nact.treatment_status == 'COMPLETED' or (nact.nact_status and nact.nact_status.status_name and nact.nact_status.status_name.lower() == 'complete'))
            nact_tile_class = 'tile-done' if nact_completed else 'tile-partial'
            if nact_completed:
                nact_status_text = '✓ Complete'
            elif nact.treatment_status in ['DISCONTINUED', 'ON_HOLD', 'NOT_STARTED']:
                nact_status_text = nact.get_treatment_status_display()
            else:
                nact_status_text = '✓ Complete' if nact_completed else ('Incomplete' if (nact.nact_status and 'incom' in nact.nact_status.status_name.lower()) else 'Active')

        # EBRT
        ebrt = pt.ebrt_courses.filter(soft_deleted=False).first()
        if not ebrt:
            ebrt_tile_class = ''
            ebrt_status_text = '—'
        else:
            ebrt_completed = bool(ebrt.treatment_status == 'COMPLETED' or ebrt.treatment_completed or (ebrt.course_status and ebrt.course_status.status_name and ebrt.course_status.status_name.lower() == 'completed'))
            ebrt_tile_class = 'tile-done' if ebrt_completed else 'tile-partial'
            if ebrt_completed:
                ebrt_status_text = f"✓ {ebrt.total_dose_gy or 0}Gy"
            elif ebrt.treatment_status in ['DISCONTINUED', 'ON_HOLD', 'NOT_STARTED']:
                ebrt_status_text = ebrt.get_treatment_status_display()
            else:
                ebrt_status_text = f"{ebrt.total_dose_gy or 0}Gy Incomplete"

        # Brachytherapy
        brachy = pt.brachy_courses.filter(soft_deleted=False).first()
        if not brachy or (not brachy.brachy_received and brachy.treatment_status == 'PLANNED'):
            brachy_tile_class = ''
            brachy_status_text = '—'
        else:
            brachy_completed = bool(brachy.treatment_status == 'COMPLETED' or (brachy.completion_status and brachy.completion_status.lower() == 'completed') or (brachy.course_status and brachy.course_status.status_name and brachy.course_status.status_name.lower() == 'completed'))
            brachy_tile_class = 'tile-done' if brachy_completed else 'tile-partial'
            if brachy_completed:
                brachy_status_text = f"✓ {brachy.total_fractions_delivered or 0} Fx"
            elif brachy.treatment_status in ['DISCONTINUED', 'ON_HOLD', 'NOT_STARTED']:
                brachy_status_text = brachy.get_treatment_status_display()
            else:
                brachy_status_text = f"{brachy.total_fractions_delivered or 0} Fx Incomplete"

        # Adjuvant Chemotherapy
        adjuvant = pt.adjuvant_courses.filter(soft_deleted=False).first() if hasattr(pt.adjuvant_courses, 'filter') else pt.adjuvant_courses.first()
        if not adjuvant or (not adjuvant.adjuvant_received and adjuvant.treatment_status == 'PLANNED'):
            adjuvant_tile_class = ''
            adjuvant_status_text = '—'
        else:
            adjuvant_completed = bool(adjuvant.treatment_status == 'COMPLETED' or (adjuvant.chemo_status and adjuvant.chemo_status.status_name and adjuvant.chemo_status.status_name.lower() == 'complete'))
            adjuvant_tile_class = 'tile-done' if adjuvant_completed else 'tile-partial'
            if adjuvant_completed:
                adjuvant_status_text = '✓ Complete'
            elif adjuvant.treatment_status in ['DISCONTINUED', 'ON_HOLD', 'NOT_STARTED']:
                adjuvant_status_text = adjuvant.get_treatment_status_display()
            else:
                adjuvant_status_text = '✓ Complete' if adjuvant_completed else ('Incomplete' if (adjuvant.chemo_status and 'incom' in adjuvant.chemo_status.status_name.lower()) else 'Active')

        # Follow-Up (User rule: except follow-up, which becomes green if logged!)
        last_fu = pt.follow_up_records.filter(soft_deleted=False).first()
        fu_status_str = last_fu.disease_status.status_name if (last_fu and last_fu.disease_status) else ""
        if last_fu:
            followup_tile_class = 'tile-done'  # Green exception!
            followup_status_text = f"✓ {fu_status_str or 'Logged'}"
        else:
            followup_tile_class = ''
            followup_status_text = '—'

        # Documents
        doc_count = pt.documents.count()

        patients_data.append({
            'mr_no': pt.mr_no,
            'pt_name': pt.pt_name,
            'sex': pt.sex,
            'age': pt.age,
            'site_badge': site_name,
            'has_demographics': bool(pt.phone and pt.country),
            'has_diagnosis': bool(curr_diag),
            'diag_count': diag_count,
            'stage_text': stage_text,
            'all_diag_desc': all_diag_desc,
            'has_history': bool(curr_hist),
            'has_baseline_exam': bool(base_enc),
            'baseline_exam_date': base_enc.encounter_date if base_enc else None,
            'has_prebrachy_exam': bool(preb_enc),
            'has_postnact_exam': bool(postnact_enc),
            'has_investigations': has_inv,
            'has_nact': bool(nact and nact.nact_received),
            'has_ebrt': bool(ebrt),
            'ebrt_dose': ebrt.total_dose_gy if ebrt else 0,
            'has_brachy': bool(brachy and brachy.brachy_received),
            'brachy_fx_count': brachy.total_fractions_delivered if brachy else 0,
            'has_adjuvant': bool(adjuvant and adjuvant.adjuvant_received),
            'has_followup': bool(last_fu),
            'last_fu_status': fu_status_str or ("Logged" if last_fu else ""),
            'document_count': doc_count,

            # Status Classes & Labels
            'demographics_tile_class': demographics_tile_class,
            'demographics_status_text': demographics_status_text,
            'history_tile_class': history_tile_class,
            'history_status_text': history_status_text,
            'baseline_exam_tile_class': baseline_exam_tile_class,
            'baseline_exam_status_text': baseline_exam_status_text,
            'prebrachy_exam_tile_class': prebrachy_exam_tile_class,
            'prebrachy_exam_status_text': prebrachy_exam_status_text,
            'postnact_exam_tile_class': postnact_exam_tile_class,
            'investigations_tile_class': investigations_tile_class,
            'investigations_status_text': investigations_status_text,
            'diagnosis_tile_class': diagnosis_tile_class,
            'diagnosis_status_text': diagnosis_status_text,
            'nact_tile_class': nact_tile_class,
            'nact_status_text': nact_status_text,
            'ebrt_tile_class': ebrt_tile_class,
            'ebrt_status_text': ebrt_status_text,
            'brachy_tile_class': brachy_tile_class,
            'brachy_status_text': brachy_status_text,
            'adjuvant_tile_class': adjuvant_tile_class,
            'adjuvant_status_text': adjuvant_status_text,
            'followup_tile_class': followup_tile_class,
            'followup_status_text': followup_status_text,
        })

    return render(request, 'core/dashboard.html', {
        'patients': patients_data,
        'single_patient': single_patient,
        'is_single_patient': is_single_patient,
    })


@login_required
def patient_dashboard_view(request, mr_no):
    """Serves the Patient-Specific Dashboard for a single patient."""
    return dashboard_view(request, mr_no=mr_no)

@login_required
def export_data_view(request):
    """
    Generates Analytical Research Exports matching clinical & biostatistical standards:
    - Formats: Excel Workbook (.xlsx) or CSV (UTF-8 BOM).
    - Scopes: Wide-Format (Patient Analysis) or Long-Format (Event Timeline).
    - Filters: Primary Site, Date Range (from, to, field).
    - Statistics: Variables formatted in snake_case, ISO dates, pre-computed survival endpoints (OS/DFS).
    - Access: Restricted to administrators or roles with cap_export_data.
    """
    if not can_export_data(request.user):
        messages.error(request, "Permission denied: Administrator privileges required to export patient data.")
        return redirect('dashboard')

    from clinical.models import PrimarySite
    from core.exports import (
        get_wide_format_data,
        get_long_format_data,
        get_wide_data_dictionary,
        get_long_data_dictionary,
        generate_excel_response,
        generate_csv_response
    )

    primary_sites = PrimarySite.objects.filter(is_active=True).order_by('display_order', 'site')

    params = request.POST if request.method == 'POST' else request.GET
    download_requested = ('download' in params) or ('format' in request.GET) or (request.method == 'POST')

    # If it's a plain GET to /export/ without download query params, render the Export Center Dialog
    if not download_requested:
        today_str = date.today().isoformat()
        return render(request, 'core/export_dialog.html', {
            'primary_sites': primary_sites,
            'today_str': today_str,
        })

    dataset_format = params.get('format', 'wide').lower()
    file_type = params.get('file_type', 'excel').lower()
    if file_type not in ['excel', 'xlsx', 'csv']:
        file_type = 'excel'

    selected_site = params.get('primary_site', '').strip()
    date_from = params.get('date_from', '').strip() or None
    date_to = params.get('date_to', '').strip() or None
    date_field = params.get('date_field', 'registration').strip()

    qs = Patient.objects.filter(soft_deleted=False)

    # 1. Filter by Primary Site
    if selected_site and selected_site.upper() != 'ALL':
        if selected_site.isdigit():
            qs = qs.filter(diagnoses__primary_site_id=int(selected_site), diagnoses__soft_deleted=False).distinct()
        else:
            qs = qs.filter(diagnoses__primary_site__site__iexact=selected_site, diagnoses__soft_deleted=False).distinct()

    # 2. Filter by Date Range
    if date_from:
        if date_field == 'diagnosis':
            qs = qs.filter(diagnoses__date_of_diagnosis__gte=date_from, diagnoses__soft_deleted=False).distinct()
        elif date_field == 'ebrt_start':
            qs = qs.filter(ebrt_courses__ebrt_start_date__gte=date_from, ebrt_courses__soft_deleted=False).distinct()
        elif date_field == 'last_followup':
            qs = qs.filter(follow_up_records__follow_up_date__gte=date_from, follow_up_records__soft_deleted=False).distinct()
        else: # default: registration
            qs = qs.filter(date_of_registration__gte=date_from)

    if date_to:
        if date_field == 'diagnosis':
            qs = qs.filter(diagnoses__date_of_diagnosis__lte=date_to, diagnoses__soft_deleted=False).distinct()
        elif date_field == 'ebrt_start':
            qs = qs.filter(ebrt_courses__ebrt_start_date__lte=date_to, ebrt_courses__soft_deleted=False).distinct()
        elif date_field == 'last_followup':
            qs = qs.filter(follow_up_records__follow_up_date__lte=date_to, follow_up_records__soft_deleted=False).distinct()
        else: # default: registration
            qs = qs.filter(date_of_registration__lte=date_to)

    qs = qs.prefetch_related(
        'diagnoses__primary_site', 'diagnoses__histology', 'diagnoses__grade',
        'encounters__ecog', 'encounters__encounter_type',
        'surgeries',
        'nact_courses__chemo_regimen', 'nact_courses__response_to_nact', 'nact_courses__nact_status',
        'ebrt_courses__ebrt_intent', 'ebrt_courses__ebrt_technique', 'ebrt_courses__sites__ebrt_site',
        'ebrt_courses__concurrent_chemo_courses__chemo_regimen',
        'brachy_courses__brachy_source', 'brachy_courses__brachy_dosing', 'brachy_courses__sessions__fractions',
        'adjuvant_courses__chemo_status',
        'follow_up_records__disease_status', 'follow_up_records__recurrence_site',
        'follow_up_records__recurrence_sites', 'follow_up_records__cause_of_death'
    ).order_by('-date_of_registration', 'mr_no')

    include_identifiers = params.get('include_identifiers', '').strip().lower() in ('1', 'true', 'on', 'yes')
    site_slug = selected_site.lower().replace(' ', '_') if (selected_site and selected_site.upper() != 'ALL') else 'all_sites'
    date_stamp = date.today().strftime('%Y%m%d')

    if dataset_format == 'long':
        headers, rows = get_long_format_data(qs, include_identifiers=include_identifiers)
        dict_headers, dict_rows = get_long_data_dictionary(include_identifiers=include_identifiers)
        filename_base = f"gynae_events_long_{site_slug}_{date_stamp}"
        sheet_title = "Event_Timeline"
    else:
        headers, rows = get_wide_format_data(qs, include_identifiers=include_identifiers)
        dict_headers, dict_rows = get_wide_data_dictionary(include_identifiers=include_identifiers)
        filename_base = f"gynae_patients_wide_{site_slug}_{date_stamp}"
        sheet_title = "Patients_Analysis"

    if file_type in ['excel', 'xlsx']:
        sheets = [
            {'name': sheet_title, 'headers': headers, 'rows': rows},
            {'name': 'Data_Dictionary', 'headers': dict_headers, 'rows': dict_rows}
        ]
        return generate_excel_response(sheets, filename=f"{filename_base}.xlsx")
    else:
        return generate_csv_response(headers, rows, filename=f"{filename_base}.csv")


# --- Admin User Management & Access Control ---

@login_required
def user_list_view(request):
    """Replicates Access User Management - lists all system users and roles with dynamic filtering."""
    if not can_manage_users(request.user):
        messages.error(request, "Access denied. User Management requires administrator privileges.")
        return redirect('dashboard')

    from django.contrib.auth.models import User
    from core.models import Role, UserProfile

    users = User.objects.all().select_related('profile__role').order_by('username')
    roles = Role.objects.filter(is_active=True).order_by('display_order', 'role_name')

    selected_role = request.GET.get('role', 'all').strip()
    selected_status = request.GET.get('status', 'all').strip()
    search_query = request.GET.get('q', '').strip()
    pending_approvals_count = UserProfile.objects.filter(is_approved=False).count()

    return render(request, 'core/user_list.html', {
        'users': users,
        'roles': roles,
        'selected_role': selected_role,
        'selected_status': selected_status,
        'search_query': search_query,
        'pending_approvals_count': pending_approvals_count,
        'is_admin': is_admin_user(request.user),
    })

@login_required
def user_form_view(request, user_id=None):
    """Create or edit system user accounts."""
    if not can_manage_users(request.user):
        messages.error(request, "Access denied. User Management requires administrator privileges.")
        return redirect('dashboard')

    from django.contrib.auth.models import User
    from core.models import Role, UserProfile, AuditLog, PREFIX_CHOICES

    edit_user = get_object_or_404(User, id=user_id) if user_id else None
    roles = Role.objects.filter(is_active=True)
    prefixes = [p[0] for p in PREFIX_CHOICES]

    if request.method == 'POST':
        prefix = request.POST.get('prefix', 'Dr.').strip()
        username = request.POST.get('username', '').strip()
        first_name = request.POST.get('first_name', '').strip()
        last_name = request.POST.get('last_name', '').strip()
        email = request.POST.get('email', '').strip()
        password = request.POST.get('password', '').strip()
        role_id = request.POST.get('role_id')
        is_active = bool(request.POST.get('is_active'))
        is_staff = bool(request.POST.get('is_staff'))

        if not edit_user:
            if not username or not password:
                messages.error(request, "Username and Password are required to create a new user.")
                return render(request, 'core/user_form.html', {'roles': roles, 'prefixes': prefixes, 'edit_user': edit_user})
            if User.objects.filter(username__iexact=username).exists():
                messages.error(request, f"User with username '{username}' already exists.")
                return render(request, 'core/user_form.html', {'roles': roles, 'prefixes': prefixes, 'edit_user': edit_user})

            new_user = User.objects.create_user(
                username=username,
                password=password,
                email=email,
                first_name=first_name,
                last_name=last_name,
                is_active=is_active,
                is_staff=is_staff
            )
            role = Role.objects.filter(role_id=role_id).first() if role_id else None
            UserProfile.objects.create(
                user=new_user,
                prefix=prefix if prefix in prefixes else 'Dr.',
                role=role,
                user_level=role.role_name if role else 'Standard',
                is_approved=True,
                approved_by=request.user,
                approved_at=timezone.now(),
            )

            AuditLog.objects.create(
                username=request.user.username,
                full_name=request.user.first_name,
                action="INSERT",
                table_affected="tblUsers",
                record_ref=f"User:{new_user.username}",
                notes=f"Created new user account with role '{role}'"
            )
            messages.success(request, f"User '{new_user.username}' created successfully.")
            return redirect('user_list')
        else:
            edit_user.first_name = first_name
            edit_user.last_name = last_name
            edit_user.email = email
            edit_user.is_active = is_active
            edit_user.is_staff = is_staff
            if password:
                edit_user.set_password(password)
            edit_user.save()

            role = Role.objects.filter(role_id=role_id).first() if role_id else None
            profile, _ = UserProfile.objects.get_or_create(user=edit_user)
            if prefix in prefixes:
                profile.prefix = prefix
            profile.role = role
            profile.user_level = role.role_name if role else 'Standard'
            if is_active and not profile.is_approved and is_admin_user(request.user):
                profile.is_approved = True
                profile.approved_by = request.user
                profile.approved_at = timezone.now()
            profile.save()

            AuditLog.objects.create(
                username=request.user.username,
                full_name=request.user.first_name,
                action="UPDATE",
                table_affected="tblUsers",
                record_ref=f"User:{edit_user.username}",
                notes=f"Updated user account '{edit_user.username}'"
            )
            messages.success(request, f"User '{edit_user.username}' updated successfully.")
            return redirect('user_list')

    return render(request, 'core/user_form.html', {
        'edit_user': edit_user,
        'roles': roles,
        'prefixes': prefixes,
    })


@login_required
def user_approve_view(request, user_id):
    """
    Admin-only review & approval for self-registered pending user accounts.
    Allows verifying details and adjusting the assigned Role before activating login.
    """
    if not is_admin_user(request.user):
        messages.error(request, "Access denied. Only Administrators can approve pending user accounts.")
        return redirect('dashboard')

    from django.contrib.auth.models import User
    from core.models import Role, UserProfile, AuditLog, PREFIX_CHOICES

    target_user = get_object_or_404(User, id=user_id)
    profile, _ = UserProfile.objects.get_or_create(user=target_user)
    roles = Role.objects.filter(is_active=True).order_by('display_order', 'role_name')
    prefixes = [p[0] for p in PREFIX_CHOICES]

    if request.method == 'POST':
        prefix = request.POST.get('prefix', profile.prefix or 'Dr.').strip()
        fname = request.POST.get('first_name', target_user.first_name).strip()
        role_id = request.POST.get('role_id', '').strip()

        if fname:
            target_user.first_name = fname

        role_obj = Role.objects.filter(role_id=role_id, is_active=True).first() if role_id.isdigit() else profile.role
        if not role_obj:
            role_obj = profile.role

        orig_role = profile.role.role_name if profile.role else 'None'

        with transaction.atomic():
            target_user.is_staff = bool(role_obj and role_obj.role_name.strip().lower() in ('admin', 'subadmin'))
            target_user.is_active = True
            target_user.save()

            profile.prefix = prefix if prefix in prefixes else (profile.prefix or 'Dr.')
            profile.role = role_obj
            profile.user_level = role_obj.role_name if role_obj else 'Standard'
            profile.is_approved = True
            profile.approved_by = request.user
            profile.approved_at = timezone.now()
            profile.save()

            AuditLog.objects.create(
                username=request.user.username,
                full_name=request.user.first_name,
                action="APPROVE",
                table_affected="tblUsers",
                record_ref=f"User:{target_user.username}",
                notes=(
                    f"Admin {request.user.username} approved user {target_user.username} "
                    f"({profile.display_name}) with role '{role_obj.role_name if role_obj else 'None'}' "
                    f"(Requested: '{orig_role}')."
                )
            )

        messages.success(
            request,
            f"User account '{profile.display_name}' ({target_user.username}) approved and activated with role '{role_obj.role_name if role_obj else 'None'}'."
        )
        next_url = request.POST.get('next') or request.GET.get('next') or ''
        if next_url.startswith('/') and ('/users' in next_url or '/dashboard' in next_url or next_url == '/'):
            return redirect(next_url)
        return redirect('user_list')

    next_url = request.GET.get('next') or request.META.get('HTTP_REFERER') or '/admin-panel/users/'
    return render(request, 'core/user_approve_confirm.html', {
        'target_user': target_user,
        'profile': profile,
        'roles': roles,
        'prefixes': prefixes,
        'next_url': next_url,
    })


@login_required
def user_toggle_active_view(request, user_id):
    """Quickly activate or deactivate a user account."""
    if not can_manage_users(request.user):
        messages.error(request, "Access denied. User Management requires administrator privileges.")
        return redirect('dashboard')

    from django.contrib.auth.models import User
    from core.models import AuditLog

    target_user = get_object_or_404(User, id=user_id)
    if target_user == request.user:
        messages.error(request, "You cannot deactivate your own account.")
        return redirect('user_list')

    profile = getattr(target_user, 'profile', None)
    if not target_user.is_active and profile and not profile.is_approved:
        if not is_admin_user(request.user):
            messages.error(request, "Pending accounts must be reviewed and approved by an Administrator.")
            return redirect('user_list')
        return redirect('user_approve', user_id=target_user.id)

    target_user.is_active = not target_user.is_active
    target_user.save()

    AuditLog.objects.create(
        username=request.user.username,
        full_name=request.user.first_name,
        action="UPDATE",
        table_affected="tblUsers",
        record_ref=f"User:{target_user.username}",
        notes=f"Toggled user active status to {target_user.is_active}"
    )
    messages.success(request, f"User '{target_user.username}' status set to {'Active' if target_user.is_active else 'Inactive'}.")
    return redirect('user_list')


# --- Roles & Privileges Management Dashboard (RBAC) ---

@login_required
def role_dashboard_view(request):
    """
    Roles & Privileges Management Dashboard (RBAC)
    Provides a comprehensive visual capability matrix across all system roles.
    """
    if not can_manage_roles(request.user):
        messages.error(request, "Access denied. Roles & Privileges Dashboard requires administrator privileges.")
        return redirect('dashboard')

    from core.models import Role, UserProfile
    from django.contrib.auth.models import User
    from django.db import models

    roles = list(Role.objects.all().order_by('display_order', 'role_id'))
    for r in roles:
        r.active_user_count = User.objects.filter(profile__role=r, is_active=True).count()

    total_roles = len(roles)
    active_roles = sum(1 for r in roles if r.is_active)
    total_users = User.objects.filter(is_active=True).count()
    admin_roles_count = sum(
        1 for r in roles
        if r.is_active and (r.cap_manage_users or r.cap_delete_records or r.cap_export_data or r.cap_manage_roles)
    )

    # Pre-build role capabilities matrix for template rendering
    matrix = []
    for cat in ROLE_CAPABILITY_CATEGORIES:
        cat_data = {
            'category': cat['category'],
            'description': cat['description'],
            'badge_color': cat['badge_color'],
            'capabilities': []
        }
        for cap in cat['capabilities']:
            field_name = cap['field']
            role_values = []
            for r in roles:
                role_values.append({
                    'role_id': r.role_id,
                    'role_name': r.role_name,
                    'is_primary_admin': (r.role_id == 1 or r.role_name.strip().lower() == 'admin'),
                    'allowed': getattr(r, field_name, False),
                })
            cat_data['capabilities'].append({
                'field': field_name,
                'label': cap['label'],
                'description': cap['description'],
                'admin_only_default': cap['admin_only_default'],
                'role_values': role_values,
            })
        matrix.append(cat_data)

    return render(request, 'core/role_dashboard.html', {
        'roles': roles,
        'matrix': matrix,
        'categories': ROLE_CAPABILITY_CATEGORIES,
        'total_roles': total_roles,
        'active_roles': active_roles,
        'total_users': total_users,
        'admin_roles_count': admin_roles_count,
    })


@login_required
def role_form_view(request, role_id=None):
    """
    Create or edit role capabilities and privileges.
    """
    if not can_manage_roles(request.user):
        messages.error(request, "Access denied. Roles & Privileges configuration requires administrator privileges.")
        return redirect('dashboard')

    from core.models import Role, AuditLog
    from django.db import models

    edit_role = get_object_or_404(Role, role_id=role_id) if role_id else None
    is_primary_admin = bool(edit_role and (edit_role.role_id == 1 or edit_role.role_name.strip().lower() == 'admin'))
    active_caps = {field for field in ALL_CAPABILITY_FIELDS if getattr(edit_role, field, False)} if edit_role else set()

    if request.method == 'POST':
        role_name = request.POST.get('role_name', '').strip()
        role_description = request.POST.get('role_description', '').strip()
        display_order = int(request.POST.get('display_order', 1) or 1)
        is_active = bool(request.POST.get('is_active'))

        if not role_name:
            messages.error(request, "Role name is required.")
            return render(request, 'core/role_form.html', {
                'edit_role': edit_role,
                'categories': ROLE_CAPABILITY_CATEGORIES,
                'is_primary_admin': is_primary_admin,
                'active_caps': active_caps,
            })

        if not edit_role:
            if Role.objects.filter(role_name__iexact=role_name).exists():
                messages.error(request, f"A role with name '{role_name}' already exists.")
                return render(request, 'core/role_form.html', {
                    'edit_role': edit_role,
                    'categories': ROLE_CAPABILITY_CATEGORIES,
                    'is_primary_admin': is_primary_admin,
                    'active_caps': active_caps,
                })
            max_id = Role.objects.aggregate(models.Max('role_id'))['role_id__max'] or 0
            new_id = max_id + 1
            if new_id == 99:
                new_id = 100
            edit_role = Role(role_id=new_id)

        if not is_primary_admin:
            edit_role.role_name = role_name
            edit_role.is_active = is_active
        else:
            edit_role.is_active = True

        edit_role.role_description = role_description
        edit_role.display_order = display_order

        for cap_field in ALL_CAPABILITY_FIELDS:
            val = bool(request.POST.get(cap_field))
            if is_primary_admin and cap_field in ['cap_login', 'cap_manage_users', 'cap_manage_roles', 'cap_view_patients']:
                val = True
            setattr(edit_role, cap_field, val)

        edit_role.save()

        AuditLog.objects.create(
            username=request.user.username,
            full_name=request.user.first_name,
            action="UPDATE" if role_id else "INSERT",
            table_affected="sbtblRole",
            record_ref=f"Role:{edit_role.role_name} (ID {edit_role.role_id})",
            notes=f"Updated privileges and capabilities for role '{edit_role.role_name}'"
        )
        messages.success(request, f"Capabilities and privileges for role '{edit_role.role_name}' saved successfully.")
        return redirect('role_dashboard')

    return render(request, 'core/role_form.html', {
        'edit_role': edit_role,
        'categories': ROLE_CAPABILITY_CATEGORIES,
        'is_primary_admin': is_primary_admin,
        'active_caps': active_caps,
    })


@login_required
def role_toggle_active_view(request, role_id):
    """Activate or deactivate a role."""
    if not can_manage_roles(request.user):
        messages.error(request, "Access denied. Administrator privileges required.")
        return redirect('dashboard')

    from core.models import Role, AuditLog

    role = get_object_or_404(Role, role_id=role_id)
    if role.role_id == 1 or role.role_name.strip().lower() == 'admin':
        messages.error(request, "The primary Administrator role cannot be deactivated.")
        return redirect('role_dashboard')

    role.is_active = not role.is_active
    role.save()

    AuditLog.objects.create(
        username=request.user.username,
        full_name=request.user.first_name,
        action="UPDATE",
        table_affected="sbtblRole",
        record_ref=f"Role:{role.role_name}",
        notes=f"Toggled role active status to {role.is_active}"
    )
    status_str = "activated" if role.is_active else "deactivated"
    messages.success(request, f"Role '{role.role_name}' has been {status_str}.")
    return redirect('role_dashboard')


@login_required
def role_quick_toggle_cap_view(request, role_id):
    """Quickly toggle an individual capability flag directly from the dashboard matrix."""
    if not can_manage_roles(request.user):
        messages.error(request, "Access denied. Administrator privileges required.")
        return redirect('dashboard')

    from core.models import Role, AuditLog

    role = get_object_or_404(Role, role_id=role_id)
    cap_field = request.POST.get('capability')

    if cap_field not in ALL_CAPABILITY_FIELDS:
        messages.error(request, "Invalid capability specified.")
        return redirect('role_dashboard')

    is_primary_admin = (role.role_id == 1 or role.role_name.strip().lower() == 'admin')
    if is_primary_admin and cap_field in ['cap_login', 'cap_manage_users', 'cap_manage_roles']:
        messages.error(request, "Essential administrative capabilities cannot be revoked from the primary Administrator role.")
        return redirect('role_dashboard')

    curr_val = getattr(role, cap_field, False)
    new_val = not curr_val
    setattr(role, cap_field, new_val)
    role.save()

    AuditLog.objects.create(
        username=request.user.username,
        full_name=request.user.first_name,
        action="UPDATE",
        table_affected="sbtblRole",
        record_ref=f"Role:{role.role_name}.{cap_field}",
        notes=f"Toggled capability {cap_field} to {new_val}"
    )

    cap_label = cap_field.replace('cap_', '').replace('_', ' ').title()
    state_str = "granted to" if new_val else "revoked from"
    messages.success(request, f"Capability '{cap_label}' successfully {state_str} role '{role.role_name}'.")
    return redirect('role_dashboard')


# --- Centralized Dropdowns & Lookup Tables Manager ---

LOOKUP_CONFIG = {
    'source': {
        'title': 'Source & HDR Afterloader',
        'table_name': 'sbtblBrachySourceType',
        'app': 'radiotherapy',
        'model_name': 'BrachySourceType',
        'pk': 'source_id',
        'name_field': 'source_name',
        'name_label': 'Source Name / Afterloader Model',
        'secondary_field': None,
        'secondary_label': None,
    },
    'machine': {
        'title': 'EBRT Machines & Linacs',
        'table_name': 'sbtblRTMachine',
        'app': 'radiotherapy',
        'model_name': 'RTMachine',
        'pk': 'machine_id',
        'name_field': 'machine_name',
        'name_label': 'Machine / Linac Name',
        'secondary_field': None,
        'secondary_label': None,
    },
    'centre': {
        'title': 'Treatment Centres',
        'table_name': 'sbtblTreatmentCentre',
        'app': 'radiotherapy',
        'model_name': 'TreatmentCentre',
        'pk': 'centre_id',
        'name_field': 'centre_name',
        'name_label': 'Treatment Centre Name',
        'secondary_field': 'centre_code',
        'secondary_label': 'Centre Code',
    },
    'intent': {
        'title': 'Treatment Intent',
        'table_name': 'sbtblEBRTIntent',
        'app': 'radiotherapy',
        'model_name': 'EBRTIntent',
        'pk': 'intent_id',
        'name_field': 'intent_name',
        'name_label': 'Intent Name (e.g. Radical, Adjuvant, Palliative)',
        'secondary_field': None,
        'secondary_label': None,
    },
    'technique': {
        'title': 'EBRT Techniques',
        'table_name': 'sbtblEBRTechnique',
        'app': 'radiotherapy',
        'model_name': 'EBRTTechnique',
        'pk': 'technique_id',
        'name_field': 'technique_name',
        'name_label': 'Technique Name (e.g. VMAT, 3DCRT, IMRT)',
        'secondary_field': None,
        'secondary_label': None,
    },
    'dosing': {
        'title': 'Brachy Dosing Points',
        'table_name': 'sbtblBrachyDosing',
        'app': 'radiotherapy',
        'model_name': 'BrachyDosing',
        'pk': 'dosing_id',
        'name_field': 'dosing_point',
        'name_label': 'Prescription Dosing Point',
        'secondary_field': 'dosing_system',
        'secondary_label': 'Dosing System (e.g. Manchester, GEC-ESTRO)',
    },
    'applicator': {
        'title': 'Brachy Applicators',
        'table_name': 'sbtblBrachyApplicator',
        'app': 'radiotherapy',
        'model_name': 'ApplicatorType',
        'pk': 'id',
        'name_field': 'name',
        'name_label': 'Applicator Name (e.g. Fletcher Tandem & Ovoids)',
        'secondary_field': None,
        'secondary_label': None,
    },
    'guidance': {
        'title': 'Image Guidance Modalities',
        'table_name': 'sbtblBrachyImageGuidance',
        'app': 'radiotherapy',
        'model_name': 'BrachyImageGuidance',
        'pk': 'guidance_id',
        'name_field': 'guidance_name',
        'name_label': 'Guidance Name (e.g. CT, MRI, Ultrasound)',
        'secondary_field': None,
        'secondary_label': None,
    },
    'interruption': {
        'title': 'RT Interruption Reasons',
        'table_name': 'sbtblInterruptionReason',
        'app': 'radiotherapy',
        'model_name': 'InterruptionReason',
        'pk': 'reason_id',
        'name_field': 'reason_name',
        'name_label': 'Reason Name (e.g. Machine Breakdown, Toxicity)',
        'secondary_field': None,
        'secondary_label': None,
    },
    'site': {
        'title': 'Primary Cancer Sites',
        'table_name': 'sbtblPrimarysite',
        'app': 'clinical',
        'model_name': 'PrimarySite',
        'pk': 'site_id',
        'name_field': 'site',
        'name_label': 'Cancer Site (e.g. Cervix, Endometrium, Ovary)',
        'secondary_field': None,
        'secondary_label': None,
    },
    'histology': {
        'title': 'Histological Types',
        'table_name': 'sbtblHistology',
        'app': 'clinical',
        'model_name': 'Histology',
        'pk': 'histology_id',
        'name_field': 'histology_name',
        'name_label': 'Histology (e.g. Squamous Cell Carcinoma)',
        'secondary_field': None,
        'secondary_label': None,
    },
    'consultant': {
        'title': 'Primary Consultants',
        'table_name': 'tblConsultant',
        'app': 'core',
        'model_name': 'Consultant',
        'pk': 'consultant_id',
        'name_field': 'consultant_name',
        'name_label': 'Consultant Doctor Name',
        'secondary_field': None,
        'secondary_label': None,
    },
    'regimen': {
        'title': 'Chemotherapy Regimens',
        'table_name': 'sbtblChemoRegimen',
        'app': 'systemic',
        'model_name': 'ChemoRegimen',
        'pk': 'regimen_id',
        'name_field': 'regimen_code',
        'name_label': 'Regimen Code (e.g. Cisplatin Weekly, TP)',
        'secondary_field': 'regimen_description',
        'secondary_label': 'Description (e.g. Cisplatin 40mg/m2)',
    },
    'agent': {
        'title': 'Chemotherapy Agents',
        'table_name': 'sbtblChemoAgent',
        'app': 'systemic',
        'model_name': 'ChemoAgent',
        'pk': 'agent_id',
        'name_field': 'agent_name',
        'name_label': 'Chemotherapy Drug Name (e.g. Cisplatin, Carboplatin)',
        'secondary_field': 'agent_class',
        'secondary_label': 'Drug Class (e.g. Platinum, Taxane)',
    },
    'staging_system': {
        'title': 'Staging Systems (FIGO / TNM)',
        'table_name': 'sbtblStagingSystem',
        'app': 'clinical',
        'model_name': 'StagingSystem',
        'pk': 'staging_system_id',
        'name_field': 'system_name',
        'name_label': 'Staging System Name (e.g. FIGO 2018, AJCC TNM 8th Ed)',
        'secondary_field': 'system_version',
        'secondary_label': 'Version / Edition (e.g. 2018, 8th Edition)',
    },
    'anaesthesia': {
        'title': 'Anaesthesia Types',
        'table_name': 'sbtblAnaesthesiaType',
        'app': 'radiotherapy',
        'model_name': 'AnaesthesiaType',
        'pk': 'anaesthesia_id',
        'name_field': 'anaesthesia_name',
        'name_label': 'Anaesthesia Name (e.g. Spinal, GA, Sedation)',
        'secondary_field': None,
        'secondary_label': None,
    },
    'grade': {
        'title': 'Tumour Grades',
        'table_name': 'sbtblGrade',
        'app': 'clinical',
        'model_name': 'Grade',
        'pk': 'grade_id',
        'name_field': 'grade_name',
        'name_label': 'Tumour Grade (e.g. G1, G2, G3)',
        'secondary_field': None,
        'secondary_label': None,
    },
    'compliance_reason': {
        'title': 'Treatment Compliance Reasons',
        'table_name': 'sbtblComplianceReason',
        'app': 'core',
        'model_name': 'ComplianceReason',
        'pk': 'reason_id',
        'name_field': 'reason_name',
        'name_label': 'Reason Name (e.g. Treatment-related toxicity)',
        'secondary_field': 'reason_code',
        'secondary_label': 'Reason Code (e.g. TOXICITY)',
        'custom_applicability': True,
    },
    'cause_of_death': {
        'title': 'Cause of Death Options',
        'table_name': 'sbtblCauseOfDeath',
        'app': 'followup',
        'model_name': 'CauseOfDeath',
        'pk': 'cause_of_death_id',
        'name_field': 'cause_name',
        'name_label': 'Cause of Death (e.g. Disease related, Non disease related)',
        'secondary_field': None,
        'secondary_label': None,
    },
}

def get_lookup_model(category):
    cfg = LOOKUP_CONFIG.get(category)
    if not cfg:
        return None, None
    from django.apps import apps
    model = apps.get_model(cfg['app'], cfg['model_name'])
    return model, cfg

@login_required
def lookup_manager_view(request, category='source'):
    """Replicates Access Dropdown Configuration & Lookup Tables Manager."""
    if not is_admin_user(request.user):
        messages.error(request, "Access denied. Dropdown management requires administrator privileges.")
        return redirect('dashboard')

    if category not in LOOKUP_CONFIG:
        category = 'source'

    from core.lookup_defaults import get_default_lookup_id
    model, cfg = get_lookup_model(category)
    default_id = get_default_lookup_id(category)

    raw_items = model.objects.all().order_by('display_order', cfg['name_field'])
    items = []
    default_item = None
    for it in raw_items:
        is_def = (str(it.pk) == str(default_id)) if default_id is not None else False
        item_dict = {
            'pk': it.pk,
            'display_order': getattr(it, 'display_order', 1),
            'name': getattr(it, cfg['name_field'], str(it)),
            'secondary': getattr(it, cfg['secondary_field'], '') if cfg['secondary_field'] else '',
            'is_active': getattr(it, 'is_active', True),
            'is_default': is_def,
            'applicable_to_not_started': getattr(it, 'applicable_to_not_started', True),
            'applicable_to_on_hold': getattr(it, 'applicable_to_on_hold', True),
            'applicable_to_discontinued': getattr(it, 'applicable_to_discontinued', True),
        }
        items.append(item_dict)
        if is_def:
            default_item = item_dict

    return render(request, 'core/lookup_manager.html', {
        'category': category,
        'cfg': cfg,
        'items': items,
        'default_id': default_id,
        'default_item': default_item,
        'lookup_categories': LOOKUP_CONFIG,
    })

@login_required
def lookup_save_view(request, category, item_id=None):
    """Add or edit an option in the selected lookup table."""
    if not is_admin_user(request.user):
        messages.error(request, "Access denied.")
        return redirect('dashboard')

    from django.db.models import Max
    from core.models import AuditLog
    from core.lookup_defaults import get_default_lookup_id, set_default_lookup_id, clear_default_lookup_id

    model, cfg = get_lookup_model(category)
    if not model:
        return redirect('lookup_manager', category='source')

    pk_field = cfg['pk']
    name_field = cfg['name_field']
    sec_field = cfg['secondary_field']

    if request.method == 'POST':
        if not item_id:
            raw_id = request.POST.get('item_id')
            if raw_id:
                try:
                    item_id = int(raw_id)
                except (ValueError, TypeError):
                    item_id = None

        item = get_object_or_404(model, **{pk_field: item_id}) if item_id else None
        name_val = request.POST.get('name_value', '').strip()
        sec_val = request.POST.get('secondary_value', '').strip() if sec_field else None
        order_val = int(request.POST.get('display_order') or 1)
        active_val = bool(request.POST.get('is_active', True))
        is_default_checked = bool(request.POST.get('is_default'))

        if not name_val:
            messages.error(request, "Name cannot be empty.")
            return redirect('lookup_manager', category=category)

        if not item:
            # Auto-increment integer primary key
            max_id = model.objects.aggregate(m=Max(pk_field))['m'] or 0
            new_pk = max_id + 1

            if sec_field and not sec_val and category == 'compliance_reason':
                sec_val = name_val.upper().replace(' ', '_').replace('/', '_')[:50]

            create_kwargs = {
                pk_field: new_pk,
                name_field: name_val,
                'display_order': order_val,
                'is_active': active_val,
            }
            if sec_field and sec_val:
                create_kwargs[sec_field] = sec_val

            if cfg.get('custom_applicability'):
                create_kwargs['applicable_to_not_started'] = bool(request.POST.get('applicable_to_not_started'))
                create_kwargs['applicable_to_on_hold'] = bool(request.POST.get('applicable_to_on_hold'))
                create_kwargs['applicable_to_discontinued'] = bool(request.POST.get('applicable_to_discontinued'))

            item = model.objects.create(**create_kwargs)

            AuditLog.objects.create(
                username=request.user.username,
                full_name=request.user.first_name,
                action="INSERT",
                table_affected=cfg['table_name'],
                record_ref=f"ID:{new_pk}",
                notes=f"Added dropdown option '{name_val}' to {cfg['title']}"
            )

            if is_default_checked:
                set_default_lookup_id(category, new_pk, user=request.user)

            messages.success(request, f"Option '{name_val}' added to {cfg['title']}.")
        else:
            setattr(item, name_field, name_val)
            if sec_field:
                setattr(item, sec_field, sec_val)
            item.display_order = order_val
            item.is_active = active_val
            if cfg.get('custom_applicability'):
                item.applicable_to_not_started = bool(request.POST.get('applicable_to_not_started'))
                item.applicable_to_on_hold = bool(request.POST.get('applicable_to_on_hold'))
                item.applicable_to_discontinued = bool(request.POST.get('applicable_to_discontinued'))
            item.save()

            AuditLog.objects.create(
                username=request.user.username,
                full_name=request.user.first_name,
                action="UPDATE",
                table_affected=cfg['table_name'],
                record_ref=f"ID:{getattr(item, pk_field)}",
                notes=f"Updated dropdown option '{name_val}' in {cfg['title']}"
            )

            cur_def = get_default_lookup_id(category)
            if is_default_checked:
                set_default_lookup_id(category, getattr(item, pk_field), user=request.user)
            elif cur_def is not None and str(cur_def) == str(getattr(item, pk_field)):
                clear_default_lookup_id(category, user=request.user)

            messages.success(request, f"Option '{name_val}' updated successfully.")

    return redirect('lookup_manager', category=category)

@login_required
def lookup_toggle_active_view(request, category, item_id):
    """Toggles active/inactive status for a dropdown option."""
    if not is_admin_user(request.user):
        messages.error(request, "Access denied.")
        return redirect('dashboard')

    from core.models import AuditLog

    model, cfg = get_lookup_model(category)
    if not model:
        return redirect('lookup_manager', category='source')

    pk_field = cfg['pk']
    item = get_object_or_404(model, **{pk_field: item_id})
    item.is_active = not item.is_active
    item.save()

    AuditLog.objects.create(
        username=request.user.username,
        full_name=request.user.first_name,
        action="UPDATE",
        table_affected=cfg['table_name'],
        record_ref=f"ID:{item_id}",
        notes=f"Toggled option '{getattr(item, cfg['name_field'])}' active status to {item.is_active}"
    )
    messages.success(request, f"Option status set to {'Active' if item.is_active else 'Inactive'}.")
    return redirect('lookup_manager', category=category)

@login_required
def lookup_set_default_view(request, category, item_id):
    """Sets the designated option as default for the given lookup table."""
    if not is_admin_user(request.user):
        messages.error(request, "Access denied.")
        return redirect('dashboard')

    from core.lookup_defaults import set_default_lookup_id
    model, cfg = get_lookup_model(category)
    if not model:
        return redirect('lookup_manager', category='source')

    pk_field = cfg['pk']
    item = get_object_or_404(model, **{pk_field: item_id})
    set_default_lookup_id(category, getattr(item, pk_field), user=request.user)
    name_val = getattr(item, cfg['name_field'], str(item))
    messages.success(request, f"Option '{name_val}' is now set as the default value for {cfg['title']}.")
    return redirect('lookup_manager', category=category)

@login_required
def lookup_clear_default_view(request, category):
    """Clears the default option for the given lookup table."""
    if not is_admin_user(request.user):
        messages.error(request, "Access denied.")
        return redirect('dashboard')

    from core.lookup_defaults import clear_default_lookup_id
    _, cfg = get_lookup_model(category)
    title = cfg['title'] if cfg else category
    clear_default_lookup_id(category, user=request.user)
    messages.info(request, f"Default option cleared for {title}.")
    return redirect('lookup_manager', category=category)

@login_required
def lookup_quick_default_view(request, category):
    """Selects the default option via the top quick-select dropdown."""
    if not is_admin_user(request.user):
        messages.error(request, "Access denied.")
        return redirect('dashboard')

    if request.method == 'POST':
        from core.lookup_defaults import set_default_lookup_id, clear_default_lookup_id
        item_id = request.POST.get('default_item_id')
        model, cfg = get_lookup_model(category)
        if item_id:
            pk_field = cfg['pk']
            item = get_object_or_404(model, **{pk_field: item_id})
            set_default_lookup_id(category, getattr(item, pk_field), user=request.user)
            name_val = getattr(item, cfg['name_field'], str(item))
            messages.success(request, f"Default value for {cfg['title']} set to '{name_val}'.")
        else:
            clear_default_lookup_id(category, user=request.user)
            messages.info(request, f"Default option cleared for {cfg['title']}.")

    return redirect('lookup_manager', category=category)


@login_required
def lookup_reorder_view(request, category):
    """
    AJAX endpoint for drag-and-drop reordering of lookup options.
    Updates `display_order` sequentially inside an atomic transaction.
    """
    if not is_admin_user(request.user):
        return JsonResponse({'success': False, 'error': "Access denied. Administrator privileges required."}, status=403)

    if request.method != 'POST':
        return JsonResponse({'success': False, 'error': "POST method required."}, status=405)

    model, cfg = get_lookup_model(category)
    if not model or not cfg:
        return JsonResponse({'success': False, 'error': f"Invalid lookup category '{category}'."}, status=400)

    try:
        if request.body:
            try:
                data = json.loads(request.body.decode('utf-8'))
            except (ValueError, UnicodeDecodeError):
                data = {}
        else:
            data = {}
        order_list = data.get('item_ids') or request.POST.getlist('item_ids[]') or request.POST.getlist('item_ids')
    except Exception as e:
        return JsonResponse({'success': False, 'error': f"Invalid request payload: {str(e)}"}, status=400)

    if not order_list:
        return JsonResponse({'success': False, 'error': "No item IDs provided for reordering."}, status=400)

    pk_field = cfg['pk']
    updated_count = 0

    with transaction.atomic():
        for index, raw_id in enumerate(order_list):
            try:
                item_pk = int(raw_id)
            except (ValueError, TypeError):
                continue

            item = model.objects.filter(**{pk_field: item_pk}).first()
            if item is None:
                continue
            new_order = index + 1
            if getattr(item, 'display_order', None) != new_order:
                item.display_order = new_order
                item.save(update_fields=['display_order'])
                updated_count += 1

    AuditLog.objects.create(
        username=request.user.username,
        full_name=request.user.first_name,
        action="UPDATE",
        table_affected=cfg['table_name'],
        record_ref=f"Reorder:{category}",
        notes=f"Dynamically reordered {len(order_list)} options in {cfg['title']} via drag-and-drop."
    )

    return JsonResponse({
        'success': True,
        'message': f"Order for {cfg['title']} updated successfully.",
        'category': category,
        'count': len(order_list),
        'updated_count': updated_count
    })


# --- Clinical Treatment Routing & Senior Consultant Sign-Off ---

@login_required
def nact_router_view(request, mr_no):
    """Direct route from Dashboard NACT cell to patient's NACT course."""
    patient = get_object_or_404(Patient, mr_no=mr_no, soft_deleted=False)
    course = patient.nact_courses.filter(soft_deleted=False).first()
    if course:
        return redirect('nact_edit', mr_no=patient.mr_no, course_id=course.nact_course_id)
    return redirect('nact_add', mr_no=patient.mr_no)


@login_required
def ebrt_router_view(request, mr_no):
    """Direct route from Dashboard EBRT cell to patient's EBRT course."""
    patient = get_object_or_404(Patient, mr_no=mr_no, soft_deleted=False)
    course = patient.ebrt_courses.filter(soft_deleted=False).first()
    if course:
        return redirect('ebrt_edit', mr_no=patient.mr_no, course_id=course.ebrt_course_id)
    return redirect('ebrt_add', mr_no=patient.mr_no)


@login_required
def adjuvant_router_view(request, mr_no):
    """Direct route from Dashboard Adj Chemo cell to patient's Adjuvant Chemotherapy course."""
    patient = get_object_or_404(Patient, mr_no=mr_no, soft_deleted=False)
    course = patient.adjuvant_courses.filter(soft_deleted=False).first()
    if course:
        return redirect('adjuvant_edit', mr_no=patient.mr_no, course_id=course.adjuvant_course_id)
    return redirect('adjuvant_add', mr_no=patient.mr_no)


@login_required
def brachy_router_view(request, mr_no):
    """Direct route to patient's Brachytherapy course."""
    patient = get_object_or_404(Patient, mr_no=mr_no, soft_deleted=False)
    course = patient.brachy_courses.filter(soft_deleted=False).first()
    if course:
        return redirect('brachy_edit', mr_no=patient.mr_no, course_id=course.brachy_course_id)
    return redirect('brachy_add', mr_no=patient.mr_no)


@login_required
def treatment_approve_toggle(request, course_type, course_id):
    """
    Formal Senior Consultant / Administrator Sign-off and Locking Workflow.
    Independent from clinical completion status. Requires credential verification and creates audit log.
    """
    if request.method != 'POST':
        return HttpResponseBadRequest("Invalid request method.")

    password = request.POST.get('password', '').strip()
    action_type = request.POST.get('action_type', 'approve')

    # Password check
    if not request.user.check_password(password):
        messages.error(request, "Authentication failed: Incorrect password. Action aborted.")
        return redirect(request.META.get('HTTP_REFERER', 'dashboard'))

    # Check permission
    role = getattr(request.user, 'profile', None) and request.user.profile.role
    is_authorized = request.user.is_superuser or request.user.is_staff or (
        role and ((action_type == 'approve' and role.cap_approve) or (action_type == 'unapprove' and role.cap_unlock_approved))
    )

    if not is_authorized:
        messages.error(request, f"Permission Denied: Your account role does not have authority to {action_type} this clinical record.")
        return redirect(request.META.get('HTTP_REFERER', 'dashboard'))

    course = None
    form_name = ""
    mr_no = ""
    if course_type == 'nact':
        course = get_object_or_404(NACTCourse, nact_course_id=course_id)
        form_name = "frmNACT"
        mr_no = course.patient.mr_no
    elif course_type == 'ebrt':
        course = get_object_or_404(EBRTCourse, ebrt_course_id=course_id)
        form_name = "frmEBRTCourse"
        mr_no = course.patient.mr_no
    elif course_type == 'adjuvant':
        course = get_object_or_404(AdjuvantChemoCourse, adjuvant_course_id=course_id)
        form_name = "frmAdjuvantCourse"
        mr_no = course.patient.mr_no
    elif course_type == 'brachy':
        course = get_object_or_404(BrachyCourse, brachy_course_id=course_id)
        form_name = "frmBrachyCourse"
        mr_no = course.patient.mr_no
    else:
        messages.error(request, "Unknown treatment course type.")
        return redirect(request.META.get('HTTP_REFERER', 'dashboard'))

    role_name = role.role_name if role else ("Administrator" if request.user.is_superuser else "Senior Consultant")

    if action_type == 'approve':
        if course_type == 'brachy':
            from radiotherapy.validators import validate_applicator_measurements
            for sess in course.sessions.all():
                s_meas = {
                    'tandem_length_cm': sess.tandem_length_cm,
                    'ovoid_diameter_mm': sess.ovoid_diameter_mm,
                    'ovoid_length_mm': sess.ovoid_length_mm,
                    'ring_diameter_mm': sess.ring_diameter_mm,
                    'needle_count': sess.needle_count,
                }
                errs = validate_applicator_measurements(sess.applicator, s_meas, is_completing_or_approving=True)
                if errs:
                    err_msg = "; ".join(errs.values())
                    messages.error(
                        request,
                        f"Approval Rejected: Brachy Application #{sess.session_number} ({sess.applicator.name}) cannot be approved: {err_msg}"
                    )
                    return redirect(request.META.get('HTTP_REFERER', 'dashboard'))

        course.is_approved = True
        course.approval_locked = True
        course.approved_by = request.user.username
        course.approved_on = timezone.now()
        course.save()

        if course_type == 'brachy':
            for sess in course.sessions.all():
                sess.is_approved = True
                sess.approval_locked = True
                sess.approved_by = request.user.username
                sess.approved_on = timezone.now()
                sess.approved_rules = sess.get_rules_snapshot()
                sess.save()

        ApprovalAudit.objects.create(
            form_name=form_name,
            record_key=str(course_id),
            mr_no=mr_no,
            approval_action='Approved',
            approver_username=request.user.username,
            approver_full_name=request.user.get_full_name() or request.user.username,
            approver_role=role_name,
            action_on=timezone.now(),
            requested_by=request.user.username
        )
        AuditLog.objects.create(
            username=request.user.username,
            full_name=request.user.get_full_name(),
            action="APPROVE",
            table_affected=form_name,
            record_ref=f"{mr_no}-{course_type.upper()}#{course_id}",
            notes=f"Formally approved & locked by {request.user.username} ({role_name})"
        )
        messages.success(request, f"Treatment course for {mr_no} formally approved and locked against editing.")
    else:
        course.is_approved = False
        course.approval_locked = False
        course.save()

        if course_type == 'brachy':
            for sess in course.sessions.all():
                sess.is_approved = False
                sess.approval_locked = False
                sess.save()

        ApprovalAudit.objects.create(
            form_name=form_name,
            record_key=str(course_id),
            mr_no=mr_no,
            approval_action='Unlocked',
            approver_username=request.user.username,
            approver_full_name=request.user.get_full_name() or request.user.username,
            approver_role=role_name,
            action_on=timezone.now(),
            requested_by=request.user.username
        )
        AuditLog.objects.create(
            username=request.user.username,
            full_name=request.user.get_full_name(),
            action="UNLOCK",
            table_affected=form_name,
            record_ref=f"{mr_no}-{course_type.upper()}#{course_id}",
            notes=f"Unlocked by {request.user.username} ({role_name})"
        )
        messages.warning(request, f"Treatment course for {mr_no} unlocked. Routine modifications are now enabled.")

    return redirect(request.META.get('HTTP_REFERER', 'dashboard'))


# ==============================================================================
# DATABASE BACKUP & NON-DESTRUCTIVE RESTORE MANAGER (ADMIN ONLY)
# ==============================================================================
from core.backup_service import (
    get_backup_destination_folder,
    set_backup_destination_folder,
    list_backups,
    create_backup,
    import_backup_archive,
    format_bytes,
)


@login_required
def backup_manager_view(request):
    """
    Admin control dashboard for database backup & intelligent import.
    Displays current designated folder, available backups, disk storage stats,
    and forms for one-click backup generation, folder configuration, and merge import.
    """
    if not is_admin_user(request.user):
        messages.error(request, "Database Backup & Restore Manager is strictly restricted to Administrators.")
        return redirect('dashboard')

    backup_folder = get_backup_destination_folder()
    backups = list_backups()

    # Calculate free space on target volume
    try:
        usage = shutil.disk_usage(backup_folder)
        disk_total_formatted = format_bytes(usage.total)
        disk_free_formatted = format_bytes(usage.free)
        disk_used_pct = round((usage.used / usage.total) * 100, 1)
    except Exception:
        disk_total_formatted = "Unknown"
        disk_free_formatted = "Unknown"
        disk_used_pct = 0

    from systemic.models import ConcurrentChemoCourse

    total_patients = Patient.objects.filter(soft_deleted=False).count()
    total_encounters = Encounter.objects.filter(soft_deleted=False).count()
    total_treatments = (
        EBRTCourse.objects.filter(soft_deleted=False).count() +
        BrachyCourse.objects.filter(soft_deleted=False).count() +
        NACTCourse.objects.filter(soft_deleted=False).count() +
        ConcurrentChemoCourse.objects.filter(soft_deleted=False).count() +
        AdjuvantChemoCourse.objects.filter(soft_deleted=False).count()
    )

    return render(request, 'core/backup_manager.html', {
        'backup_folder': backup_folder,
        'backups': backups,
        'backup_count': len(backups),
        'disk_total': disk_total_formatted,
        'disk_free': disk_free_formatted,
        'disk_used_pct': disk_used_pct,
        'total_patients': total_patients,
        'total_encounters': total_encounters,
        'total_treatments': total_treatments,
    })


@login_required
def backup_run_view(request):
    """
    Executes an automated one-click backup into the designated folder.
    """
    if not is_admin_user(request.user):
        messages.error(request, "Permission denied.")
        return redirect('dashboard')

    if request.method == 'POST':
        notes = request.POST.get('backup_notes', '').strip()
        try:
            res = create_backup(user=request.user, notes=notes or "Automated Admin one-click backup")
            messages.success(
                request,
                f"✅ Database backup created successfully: {res['filename']} "
                f"({res['size_formatted']}, {res['manifest']['counts']['patients']} patients). "
                f"Saved to designated folder: {get_backup_destination_folder()}"
            )
        except Exception as e:
            messages.error(request, f"❌ Backup failed: {e}")

    return redirect('backup_manager')


@login_required
def backup_set_folder_view(request):
    """
    Updates the designated backup directory path in AppSetting.
    """
    if not is_admin_user(request.user):
        messages.error(request, "Permission denied.")
        return redirect('dashboard')

    if request.method == 'POST':
        new_path = request.POST.get('folder_path', '').strip()
        success, msg = set_backup_destination_folder(new_path, user=request.user)
        if success:
            messages.success(request, f"✅ Designated backup folder updated to: {msg}")
        else:
            messages.error(request, f"❌ Unable to set backup folder: {msg}")

    return redirect('backup_manager')


@login_required
def backup_import_view(request):
    """
    Performs an intelligent, non-destructive import / merge.
    Accepts an uploaded .zip archive or filename from the designated backup folder.
    Pre-import safety backup is taken automatically.
    """
    if not is_admin_user(request.user):
        messages.error(request, "Permission denied.")
        return redirect('dashboard')

    if request.method == 'POST':
        target_file = None
        target_name = "uploaded_file"

        # Check if user uploaded a file
        if 'backup_file' in request.FILES:
            target_file = request.FILES['backup_file']
            target_name = target_file.name
        # Or selected an existing file from designated folder
        elif 'selected_backup_filename' in request.POST:
            fname = request.POST.get('selected_backup_filename', '').strip()
            # Basic path traversal protection
            if '..' in fname or '/' in fname or '\\' in fname:
                messages.error(request, "Invalid filename specified.")
                return redirect('backup_manager')
            folder = get_backup_destination_folder()
            full_path = os.path.join(folder, fname)
            if not os.path.exists(full_path):
                messages.error(request, f"Backup file '{fname}' not found in designated folder.")
                return redirect('backup_manager')
            target_file = full_path
            target_name = fname
        else:
            messages.error(request, "Please select an existing backup or upload a valid .zip backup file.")
            return redirect('backup_manager')

        try:
            stats = import_backup_archive(target_file, user=request.user)
            if stats['success']:
                msg_parts = [
                    f"✅ Non-destructive import completed from '{target_name}':",
                    f"• Patients Created: {stats['patients_created']}",
                    f"• Patients Updated with missing data: {stats['patients_updated']}",
                    f"• Existing Patients Unmodified: {stats['patients_unmodified']}",
                    f"• Clinical Examinations Merged: {stats['encounters_merged']}",
                    f"• SVG Findings Merged: {stats['svg_findings_merged']}",
                    f"• Radiotherapy Courses Merged: {stats['ebrt_merged'] + stats['brachy_merged']}",
                    f"• Systemic Courses Merged: {stats['chemo_merged']}",
                    f"• Investigations Merged: {stats['investigations_merged']}",
                    f"• Follow-Up Visits Merged: {stats['followups_merged']}",
                ]
                if stats.get('safety_backup'):
                    msg_parts.append(f"• Automated pre-import safety backup: {stats['safety_backup']}")
                messages.success(request, "<br>".join(msg_parts))
            else:
                err_text = "; ".join(stats.get('errors', [])) or "Unknown error"
                messages.error(request, f"❌ Import failed (Database rolled back safely): {err_text}")
        except Exception as e:
            messages.error(request, f"❌ Unexpected error during import: {e}")

    return redirect('backup_manager')


@login_required
def backup_download_view(request, filename):
    """
    Securely serves a backup .zip file from the designated folder as an attachment.
    """
    if not is_admin_user(request.user):
        raise Http404("Permission denied")

    if '..' in filename or '/' in filename or '\\' in filename:
        raise Http404("Invalid file path")

    folder = get_backup_destination_folder()
    file_path = os.path.join(folder, filename)

    if not os.path.exists(file_path) or not os.path.isfile(file_path):
        raise Http404("Backup file not found")

    return FileResponse(open(file_path, 'rb'), as_attachment=True, filename=filename)


@login_required
def backup_delete_view(request, filename):
    """
    Deletes a backup archive from the designated folder.
    """
    if not is_admin_user(request.user):
        messages.error(request, "Permission denied.")
        return redirect('dashboard')

    if request.method == 'POST':
        if '..' in filename or '/' in filename or '\\' in filename:
            messages.error(request, "Invalid filename.")
            return redirect('backup_manager')

        folder = get_backup_destination_folder()
        file_path = os.path.join(folder, filename)

        if os.path.exists(file_path) and os.path.isfile(file_path):
            try:
                os.remove(file_path)
                AuditLog.objects.create(
                    username=request.user.username,
                    full_name=request.user.get_full_name(),
                    action="DELETE",
                    table_affected="backups",
                    record_ref=filename,
                    notes=f"Deleted backup archive {filename} from {folder}"
                )
                messages.success(request, f"Backup archive '{filename}' deleted.")
            except Exception as e:
                messages.error(request, f"Could not delete backup file: {e}")
        else:
            messages.error(request, f"Backup file '{filename}' does not exist.")

    return redirect('backup_manager')

