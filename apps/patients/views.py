from django.shortcuts import render, redirect, get_object_or_404
from django.contrib.auth.decorators import login_required
from django.contrib import messages
from django.db.models import Q
from django.http import HttpResponse

from patients.models import Patient
from core.models import State, District, Consultant, AuditLog
from core.permissions import (
    can_view_patients, can_register_patient, can_edit_demographics,
    can_view_reports, can_delete_patient,
)
from core.validation import validate_date_of_birth, validate_phone_number
from core.audit import snapshot_fields, log_field_changes

@login_required
def patient_register_view(request):
    """Replicates frmPatientReg in DataEntry/New record mode."""
    if not can_register_patient(request.user):
        messages.error(request, "Permission denied: Your role does not allow registering new patients.")
        return redirect('dashboard')
    try:
        states = State.objects.all()
        districts = District.objects.all()
        consultants = Consultant.objects.filter(is_active=True)

        if request.method == 'POST':
            mr_no = request.POST.get('mr_no', '').strip()
            pt_name = request.POST.get('pt_name', '').strip()
            phone = request.POST.get('phone', '').strip()

            if not mr_no or not pt_name or not phone:
                messages.error(request, "MR No., Patient Name, and Phone are required fields.")
                return render(request, 'patients/patient_form.html', {
                    'states': states, 'districts': districts, 'consultants': consultants,
                    'is_new': True
                })

            if Patient.objects.filter(mr_no__iexact=mr_no).exists():
                messages.error(request, f"Patient with MR No. '{mr_no}' already exists in database (case-insensitive check).")
                return render(request, 'patients/patient_form.html', {
                    'states': states, 'districts': districts, 'consultants': consultants,
                    'is_new': True
                })

            phone_val, phone_err = validate_phone_number(phone, "Phone", allow_empty=False)
            alt_phone_val, alt_phone_err = validate_phone_number(request.POST.get('phone_alternate', ''), "Alternate Phone", allow_empty=True)
            if phone_err or alt_phone_err:
                messages.error(request, f"Validation Failed: {phone_err or alt_phone_err}")
                return render(request, 'patients/patient_form.html', {
                    'states': states, 'districts': districts, 'consultants': consultants,
                    'is_new': True
                })

            dob_raw = request.POST.get('date_of_birth') or None
            dob_val, dob_err = validate_date_of_birth(dob_raw)
            if dob_err:
                messages.error(request, f"Validation Failed: {dob_err}")
                return render(request, 'patients/patient_form.html', {
                    'states': states, 'districts': districts, 'consultants': consultants,
                    'is_new': True
                })

            reg_raw = request.POST.get('date_of_registration') or None
            if reg_raw:
                from datetime import datetime, date as dt_date
                try:
                    reg_d = datetime.strptime(reg_raw.strip(), '%Y-%m-%d').date()
                    if reg_d > dt_date.today():
                        messages.error(request, "Validation Failed: Registration Date cannot be in the future.")
                        return render(request, 'patients/patient_form.html', {
                            'states': states, 'districts': districts, 'consultants': consultants,
                            'is_new': True
                        })
                except ValueError:
                    messages.error(request, "Validation Failed: Registration Date must be YYYY-MM-DD.")
                    return render(request, 'patients/patient_form.html', {
                        'states': states, 'districts': districts, 'consultants': consultants,
                        'is_new': True
                    })

            pt = Patient(
                mr_no=mr_no,
                pt_name=pt_name,
                sex=request.POST.get('sex', 'Female'),
                date_of_birth=dob_val,
                dob_is_estimated=bool(request.POST.get('dob_is_estimated')),
                date_of_registration=request.POST.get('date_of_registration') or None,
                phone=phone_val,
                phone_alternate=alt_phone_val,
                address=request.POST.get('address', ''),
                state_id=request.POST.get('state_id') or None,
                district_id=request.POST.get('district_id') or None,
                pincode=request.POST.get('pincode', ''),
                digipin=request.POST.get('digipin', ''),
                country=request.POST.get('country', 'India'),
                primary_consultant_id=request.POST.get('consultant_id') or None,
                notes=request.POST.get('notes', ''),
                entered_by=request.user.username,
            )
            pt.save()

            # Audit Log
            AuditLog.objects.create(
                username=request.user.username,
                full_name=request.user.first_name,
                action="INSERT",
                table_affected="tblPtDetails",
                record_ref=pt.mr_no,
                notes="Registered new patient record"
            )

            from core.recent_patients import record_patient_opened
            record_patient_opened(request.user, pt.mr_no)

            messages.success(request, f"Patient '{pt.pt_name}' [{pt.mr_no}] registered successfully!")
            if 'save_next' in request.POST:
                return redirect('history_detail', mr_no=pt.mr_no)
            return redirect('dashboard')

        return render(request, 'patients/patient_form.html', {
            'states': states, 'districts': districts, 'consultants': consultants,
            'is_new': True
        })
    except Exception:
        import traceback
        tb = traceback.format_exc()
        try:
            with open(r'D:\n3v\My projects\Databases\Gynae\Gynae database\AG project - Gyne\register_view_exception.log', 'w', encoding='utf-8') as f_err:
                f_err.write(tb)
        except Exception:
            pass
        return HttpResponse(f"<h1>Server Error in Patient Register</h1><pre>{tb}</pre>", status=500)

@login_required
def patient_edit_view(request, mr_no):
    """Replicates frmPatientReg in Edit mode."""
    if request.method == 'POST' and not can_edit_demographics(request.user):
        messages.error(request, "Permission denied: Your role does not allow editing patient demographics.")
        return redirect('patient_dashboard', mr_no=mr_no)
    if not can_view_patients(request.user):
        messages.error(request, "Permission denied.")
        return redirect('dashboard')
    patient = get_object_or_404(Patient, mr_no=mr_no, soft_deleted=False)
    states = State.objects.all()
    districts = District.objects.all()
    consultants = Consultant.objects.filter(is_active=True)

    if request.method == 'POST':
        phone_val, phone_err = validate_phone_number(request.POST.get('phone', patient.phone), "Phone", allow_empty=False)
        alt_phone_val, alt_phone_err = validate_phone_number(request.POST.get('phone_alternate', ''), "Alternate Phone", allow_empty=True)
        if phone_err or alt_phone_err:
            messages.error(request, f"Validation Failed: {phone_err or alt_phone_err}")
            return render(request, 'patients/patient_form.html', {
                'patient': patient, 'states': states, 'districts': districts,
                'consultants': consultants, 'is_new': False
            })
        dob_raw = request.POST.get('date_of_birth') or None
        dob_val, dob_err = validate_date_of_birth(dob_raw)
        if dob_err:
            messages.error(request, f"Validation Failed: {dob_err}")
            return render(request, 'patients/patient_form.html', {
                'patient': patient, 'states': states, 'districts': districts,
                'consultants': consultants, 'is_new': False
            })

        reg_raw = request.POST.get('date_of_registration') or None
        if reg_raw:
            from datetime import datetime, date as dt_date
            try:
                reg_d = datetime.strptime(reg_raw.strip(), '%Y-%m-%d').date()
                if reg_d > dt_date.today():
                    messages.error(request, "Validation Failed: Registration Date cannot be in the future.")
                    return render(request, 'patients/patient_form.html', {
                        'patient': patient, 'states': states, 'districts': districts,
                        'consultants': consultants, 'is_new': False
                    })
            except ValueError:
                messages.error(request, "Validation Failed: Registration Date must be YYYY-MM-DD.")
                return render(request, 'patients/patient_form.html', {
                    'patient': patient, 'states': states, 'districts': districts,
                    'consultants': consultants, 'is_new': False
                })

        tracked = [
            'pt_name', 'sex', 'date_of_birth', 'dob_is_estimated',
            'date_of_registration', 'phone', 'phone_alternate', 'address',
            'state_id', 'district_id', 'pincode', 'digipin', 'country',
            'primary_consultant_id', 'notes',
        ]
        old_snap = snapshot_fields(patient, tracked)

        patient.pt_name = request.POST.get('pt_name', patient.pt_name)
        patient.sex = request.POST.get('sex', patient.sex)
        patient.date_of_birth = dob_val
        patient.dob_is_estimated = bool(request.POST.get('dob_is_estimated'))
        patient.date_of_registration = reg_raw or patient.date_of_registration
        patient.phone = phone_val
        patient.phone_alternate = alt_phone_val
        patient.address = request.POST.get('address', '')
        patient.state_id = request.POST.get('state_id') or None
        patient.district_id = request.POST.get('district_id') or None
        patient.pincode = request.POST.get('pincode', '')
        patient.digipin = request.POST.get('digipin', '')
        patient.country = request.POST.get('country', 'India')
        patient.primary_consultant_id = request.POST.get('consultant_id') or None
        patient.notes = request.POST.get('notes', '')
        patient.last_modified_by = request.user.username
        patient.save()

        log_field_changes(
            request.user,
            'tblPtDetails',
            patient.mr_no,
            old_snap,
            patient,
            tracked,
            action='UPDATE',
            notes='Updated demographics',
        )

        messages.success(request, f"Patient demographics for '{patient.pt_name}' updated successfully.")
        if 'save_next' in request.POST:
            return redirect('history_detail', mr_no=patient.mr_no)
        return redirect('dashboard')

    return render(request, 'patients/patient_form.html', {
        'patient': patient, 'states': states, 'districts': districts,
        'consultants': consultants, 'is_new': False
    })

@login_required
def patient_search_view(request):
    """Replicates frmPatientSearch."""
    if not can_view_patients(request.user):
        messages.error(request, "Permission denied.")
        return redirect('dashboard')
    q = request.GET.get('q', '').strip()
    patients = []
    if q:
        patients = Patient.objects.filter(
            Q(mr_no__icontains=q) | Q(pt_name__icontains=q) | Q(phone__icontains=q),
            soft_deleted=False
        )
    return render(request, 'patients/patient_search.html', {'patients': patients, 'query': q})

@login_required
def patient_summary_view(request, mr_no):
    """Replicates rptPatientSummary and Access PS_FullSummary multi-module overview."""
    if not can_view_patients(request.user):
        messages.error(request, "Permission denied.")
        return redirect('dashboard')
    patient = get_object_or_404(Patient, mr_no=mr_no, soft_deleted=False)
    diagnoses = patient.diagnoses.filter(soft_deleted=False)
    histories = patient.histories.filter(soft_deleted=False)
    encounters = patient.encounters.filter(soft_deleted=False, brachy_session__isnull=True).prefetch_related('svg_findings__region')
    blood_labs = patient.blood_tests.filter(soft_deleted=False)
    path_reports = patient.pathology_reports.filter(soft_deleted=False)
    imaging_studies = patient.imaging_studies.filter(soft_deleted=False)
    molecular_tests = patient.molecular_tests.filter(soft_deleted=False)
    echo_studies = patient.echo_studies.filter(soft_deleted=False)
    
    # Radiotherapy with targets resolved and indented concurrent chemotherapy
    ebrt_courses = patient.ebrt_courses.filter(soft_deleted=False).prefetch_related(
        'sites__ebrt_site', 'interruptions__interruption_reason',
        'concurrent_chemo_courses__cycles__drugs__chemo_agent',
        'concurrent_chemo_courses__cycles__drugs__dose_unit',
        'concurrent_chemo_courses__cycles__drugs__chemo_route'
    )
    brachy_courses = patient.brachy_courses.filter(soft_deleted=False).prefetch_related('sessions__fractions')
    
    # NACT grouped by course and cycle
    nact_courses = patient.nact_courses.filter(soft_deleted=False).exclude(nact_received=False, treatment_status='PLANNED').prefetch_related(
        'cycles__drugs__chemo_agent', 'cycles__drugs__dose_unit', 'cycles__drugs__chemo_route'
    )
    
    # Adjuvant: omitted if planned and not given
    adjuvant_courses = patient.adjuvant_courses.filter(soft_deleted=False).exclude(adjuvant_received=False, treatment_status='PLANNED').prefetch_related(
        'cycles__drugs__chemo_agent', 'cycles__drugs__dose_unit', 'cycles__drugs__chemo_route'
    )
    
    followups = patient.follow_up_records.filter(soft_deleted=False)
    surgery_records = patient.surgeries.filter(soft_deleted=False).order_by('surgery_date', 'surgery_id')
    documents = patient.documents.all()

    from radiotherapy.dosimetry import compute_patient_radiotherapy_summary
    rt_dosimetry = compute_patient_radiotherapy_summary(ebrt_courses, brachy_courses)

    return render(request, 'patients/patient_summary.html', {
        'patient': patient,
        'diagnoses': diagnoses,
        'histories': histories,
        'encounters': encounters,
        'surgery_records': surgery_records,
        'blood_labs': blood_labs,
        'path_reports': path_reports,
        'imaging_studies': imaging_studies,
        'molecular_tests': molecular_tests,
        'echo_studies': echo_studies,
        'ebrt_courses': ebrt_courses,
        'brachy_courses': brachy_courses,
        'rt_dosimetry': rt_dosimetry,
        'nact_courses': nact_courses,
        'adjuvant_courses': adjuvant_courses,
        'followups': followups,
        'documents': documents,
    })


@login_required
def patient_summary_pdf_view(request, mr_no):
    """Generates an A4 Clinical Summary PDF for the patient."""
    if not can_view_reports(request.user):
        messages.error(request, "Permission denied: Your role does not allow viewing/generating clinical reports.")
        return redirect('patient_dashboard', mr_no=mr_no)
    from .pdf_summary import build_patient_summary_pdf
    from django.http import HttpResponse

    patient = get_object_or_404(Patient, mr_no=mr_no, soft_deleted=False)
    pdf_buffer = build_patient_summary_pdf(patient)

    response = HttpResponse(pdf_buffer.getvalue(), content_type='application/pdf')
    safe_name = patient.pt_name.replace(' ', '_')
    response['Content-Disposition'] = f'inline; filename="Clinical_Summary_{patient.mr_no}_{safe_name}.pdf"'
    return response


from core.permissions import can_delete_patient

@login_required
def patient_delete_view(request, mr_no):
    """Allows administrators to delete (soft-delete) a patient record."""
    if not can_delete_patient(request.user):
        messages.error(request, "Permission denied: Administrator privileges required to delete patient records.")
        return redirect('dashboard')

    patient = get_object_or_404(Patient, mr_no=mr_no, soft_deleted=False)

    if request.method == 'POST':
        patient_name = patient.pt_name
        patient.soft_deleted = True
        patient.save()

        AuditLog.objects.create(
            username=request.user.username,
            full_name=request.user.first_name,
            action="DELETE",
            table_affected="tblPatient",
            record_ref=mr_no,
            notes=f"Soft-deleted patient record {patient_name} (MR: {mr_no})"
        )

        messages.success(request, f"Patient {patient_name} (MR: {mr_no}) deleted successfully.")
        return redirect('dashboard')

    return render(request, 'patients/patient_confirm_delete.html', {
        'patient': patient
    })


@login_required
def patient_dashboard_view(request, mr_no):
    from core.views import dashboard_view
    return dashboard_view(request, mr_no=mr_no)
