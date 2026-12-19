from django.shortcuts import render, redirect, get_object_or_404
from django.contrib.auth.decorators import login_required
from django.contrib import messages
from django.utils import timezone
from django.http import JsonResponse, HttpResponseForbidden
from datetime import datetime, date
import json

from patients.models import Patient
from core.models import AuditLog
from core.views import is_admin_user
from core.permissions import (
    can_view_patients, can_enter_treatment, can_enter_dosimetry, can_delete_records,
)
from core.validation import parse_float_field, parse_int_field, parse_tristate_bool
from core.audit import snapshot_fields, log_field_changes
from clinical.models import Encounter, EncounterType
from radiotherapy.models import (
    EBRTCourse, EBRTIntent, EBRTTechnique, EBRTSite, TreatmentCentre, RTMachine,
    InterruptionReason, TreatmentCourseStatus, EBRTCourseSite, EBRTInterruption,
    BrachyCourse, BrachySourceType, BrachyDosing, BrachyApplicator, BrachyImageGuidance,
    AnaesthesiaType, BrachySessionStatus, BrachyFractionStatus, BrachySession, BrachyFraction,
    ApplicatorType, ApplicatorMeasurementDefinition, ApplicatorFieldRule
)
from radiotherapy.forms import BrachySessionForm
from radiotherapy.validators import validate_applicator_measurements
from systemic.models import (
    ConcurrentChemoCourse, ConcurrentChemoCycle, ConcurrentChemoDrug,
    ChemoRegimen, ChemoAgent, DoseUnit, ChemoRoute
)

def parse_date_str(val):
    """Safely parses string to date object."""
    if not val:
        return None
    if isinstance(val, date):
        return val
    try:
        return datetime.strptime(str(val).strip(), '%Y-%m-%d').date()
    except (ValueError, TypeError):
        return None

@login_required
def radiotherapy_hub_view(request, mr_no):
    """Central Radiotherapy Hub replicating frmRadiotherapy with EBRT and Brachy subforms."""
    if not can_view_patients(request.user):
        messages.error(request, "Permission denied.")
        return redirect('dashboard')
    patient = get_object_or_404(Patient, mr_no=mr_no, soft_deleted=False)

    ebrt_courses = patient.ebrt_courses.filter(soft_deleted=False).prefetch_related('sites__ebrt_site', 'interruptions')
    brachy_courses = patient.brachy_courses.filter(soft_deleted=False).prefetch_related(
        'sessions__fractions',
        'sessions__applicator',
        'sessions__image_guidance',
        'sessions__brachy_dosing',
        'sessions__brachy_source',
        'sessions__session_status',
        'treatment_centre',
        'linked_ebrt_course',
        'brachy_dosing',
        'brachy_source',
        'course_status'
    )

    from .dosimetry import compute_ebrt_course_eqd2, compute_brachy_course_dosimetry

    ebrt_eqd2_summary = []
    for eb in ebrt_courses:
        eb_dos = compute_ebrt_course_eqd2(eb)
        eb.summary_tumor_eqd2 = eb_dos['tumor_eqd2']
        eb.summary_oar_eqd2 = eb_dos['oar_eqd2']
        ebrt_eqd2_summary.append(eb_dos)

    # Compute separate Brachy EQD2 and (only when linked_ebrt_course is tagged) Combined EQD2
    eqd2_summary = []
    for br in brachy_courses:
        dos = compute_brachy_course_dosimetry(br)
        total_fx_count = dos['fx_count']

        # Attach computed summary attributes without mutating prescribed plans on GET
        br.summary_fx_delivered = total_fx_count
        br.has_extra_fractions = bool(br.total_fractions_planned and total_fx_count > br.total_fractions_planned)
        br.summary_total_dose = dos['physical_delivered_total']
        br.summary_total_hrctv_d90 = dos['physical_hrctv_d90_total']
        br.summary_total_rectum = dos['physical_rectum_2cc_total']
        br.summary_total_bladder = dos['physical_bladder_2cc_total']
        br.summary_total_sigmoid = dos['physical_sigmoid_2cc_total']
        br.summary_fx_count = total_fx_count
        br.summary_brachy_tumor_eqd2 = dos['brachy_tumor_eqd2']
        br.summary_brachy_bladder_eqd2 = dos['brachy_bladder_eqd2']
        br.summary_brachy_rectum_eqd2 = dos['brachy_rectum_eqd2']
        br.summary_brachy_sigmoid_eqd2 = dos['brachy_sigmoid_eqd2']
        br.summary_tumor_eqd2 = dos['combined_tumor_eqd2']
        br.summary_bladder_eqd2 = dos['combined_bladder_eqd2']
        br.summary_rectum_eqd2 = dos['combined_rectum_eqd2']
        br.summary_sigmoid_eqd2 = dos['combined_sigmoid_eqd2']
        br.summary_dosimetry = dos

        eqd2_summary.append(dos)

    return render(request, 'radiotherapy/radiotherapy_hub.html', {
        'patient': patient,
        'ebrt_courses': ebrt_courses,
        'brachy_courses': brachy_courses,
        'ebrt_eqd2_summary': ebrt_eqd2_summary,
        'eqd2_summary': eqd2_summary,
    })


def validate_ebrt_chronology(simulation_date, contouring_date, plan_approval_date, ebrt_start_date, ebrt_end_date, treatment_status='COMPLETED'):
    """
    Enforces strict chronological sequence:
    Simulation Date <= Contouring Date <= Plan Approval Date <= RT Start Date <= RT End Date
    Future dates are permitted when treatment_status is PLANNED or NOT_STARTED;
    RT End Date may be future while ONGOING/ON_HOLD; completed/discontinued courses must not have future dates.
    """
    if not simulation_date:
        return False, "Validation Failed: Simulation Date is mandatory for EBRT course."

    dates = [
        ("Simulation Date", simulation_date),
        ("Contouring Date", contouring_date),
        ("Plan Approval Date", plan_approval_date),
        ("RT Start Date", ebrt_start_date),
        ("RT End Date", ebrt_end_date),
    ]

    entered = [(name, d) for name, d in dates if d is not None]

    today = date.today()
    status_up = (treatment_status or 'PLANNED').strip().upper()
    if status_up not in ('PLANNED', 'NOT_STARTED'):
        for name, d in entered:
            if name == "RT End Date" and status_up in ('ONGOING', 'ON_HOLD'):
                continue
            if d > today:
                return False, f"Validation Failed: {name} ({d.strftime('%d-%b-%Y')}) cannot be a future date when status is {status_up}."

    for i in range(len(entered) - 1):
        name_curr, d_curr = entered[i]
        name_next, d_next = entered[i + 1]
        if d_curr > d_next:
            return False, (
                f"Validation Failed: {name_curr} ({d_curr.strftime('%d-%b-%Y')}) cannot be after "
                f"{name_next} ({d_next.strftime('%d-%b-%Y')}). "
                f"Mandatory rule: Simulation Date <= Contouring Date <= Plan Approval Date <= RT Start Date <= RT End Date "
                f"(dates may be on the same day or sequential)."
            )

    return True, ""


@login_required
def ebrt_form_view(request, mr_no, course_id=None):
    """
    Replicates frmEBRTCourse - External beam RT course management.
    Includes planning date chronological validations, targets, gaps,
    and embedded concurrent chemotherapy workflow with completion constraints.
    """
    patient = get_object_or_404(Patient, mr_no=mr_no, soft_deleted=False)
    course = get_object_or_404(EBRTCourse, ebrt_course_id=course_id, patient=patient) if course_id else None

    intents = EBRTIntent.objects.filter(is_active=True)
    techniques = EBRTTechnique.objects.filter(is_active=True)
    centres = TreatmentCentre.objects.filter(is_active=True)
    machines = RTMachine.objects.filter(is_active=True)
    statuses = TreatmentCourseStatus.objects.filter(is_active=True)
    ebrt_sites = EBRTSite.objects.filter(is_active=True)
    interruption_reasons = InterruptionReason.objects.filter(is_active=True)

    chemo_regimens = ChemoRegimen.objects.filter(is_active=True)
    chemo_agents = ChemoAgent.objects.filter(is_active=True)
    dose_units = DoseUnit.objects.filter(is_active=True)
    chemo_routes = ChemoRoute.objects.filter(is_active=True)

    concurrent_course = course.concurrent_chemo_courses.first() if course else None

    if request.method == 'POST':
        if not can_enter_treatment(request.user):
            messages.error(request, "Permission denied: Your role does not allow entering or editing radiotherapy courses.")
            return redirect('radiotherapy_hub', mr_no=patient.mr_no)
        if course and course.approval_locked:
            messages.error(request, "This record is formally approved and locked against routine modifications.")
            return redirect('ebrt_edit', mr_no=patient.mr_no, course_id=course.ebrt_course_id)

        # 1. Parse Planning and Treatment Dates
        simulation_date = parse_date_str(request.POST.get('simulation_date'))
        contouring_date = parse_date_str(request.POST.get('contouring_date'))
        plan_approval_date = parse_date_str(request.POST.get('plan_approval_date'))
        ebrt_start_date = parse_date_str(request.POST.get('ebrt_start_date'))
        ebrt_end_date = parse_date_str(request.POST.get('ebrt_end_date'))

        # Comprehensive Chronological Timeline Validation:
        # Simulation Date <= Contouring Date <= Plan Approval Date <= RT Start Date <= RT End Date
        raw_status = (request.POST.get('treatment_status') or 'PLANNED').strip().upper()
        is_valid_dates, date_err = validate_ebrt_chronology(
            simulation_date, contouring_date, plan_approval_date, ebrt_start_date, ebrt_end_date,
            treatment_status=raw_status,
        )
        if not is_valid_dates:
            messages.error(request, date_err)
            return redirect('ebrt_edit', mr_no=patient.mr_no, course_id=course.ebrt_course_id) if course else redirect('ebrt_add', mr_no=patient.mr_no)

        # Parse and validate clinical numeric bounds safely
        tot_dose, err_td = parse_float_field(request.POST.get('total_dose_gy'), 'Total EBRT Dose (Gy)', min_val=0.1, max_val=120.0)
        tot_fx, err_tf = parse_int_field(request.POST.get('total_fractions'), 'Total EBRT Fractions', min_val=1, max_val=60)
        dpf, err_dpf = parse_float_field(request.POST.get('dose_per_fraction_gy'), 'Dose per Fraction (Gy)', min_val=0.5, max_val=15.0)
        conc_planned_val, err_cp = parse_int_field(request.POST.get('conc_planned_cycles') or 5, 'Planned Concurrent Cycles', min_val=0, max_val=20)
        conc_rec_val, err_cr = parse_int_field(request.POST.get('conc_received_cycles'), 'Received Concurrent Cycles', min_val=0, max_val=20)
        int_days_val, err_id = parse_int_field(request.POST.get('interruption_days') or 0, 'Interruption Days', min_val=0, max_val=365)

        num_errs = [e for e in (err_td, err_tf, err_dpf, err_cp, err_cr, err_id) if e]
        if not num_errs and tot_dose is not None and tot_fx is not None:
            implied_dpf = tot_dose / float(tot_fx)
            if implied_dpf < 0.5 or implied_dpf > 15.0:
                num_errs.append(
                    f"Implied EBRT dose per fraction ({implied_dpf:.2f} Gy/# from {tot_dose:g} Gy / {tot_fx}#) "
                    f"lies outside safe clinical EBRT range (0.5 - 15.0 Gy/#)."
                )
            elif dpf is not None and abs(dpf - implied_dpf) > 0.25:
                num_errs.append(
                    f"Total Dose ({tot_dose:g} Gy) / Fractions ({tot_fx}) = {implied_dpf:.2f} Gy/# "
                    f"does not match entered Dose per Fraction ({dpf:g} Gy/#)."
                )
            elif dpf is None:
                dpf = round(implied_dpf, 2)
        if num_errs:
            for e in num_errs:
                messages.error(request, f"Validation Failed: {e}")
            return redirect('ebrt_edit', mr_no=patient.mr_no, course_id=course.ebrt_course_id) if course else redirect('ebrt_add', mr_no=patient.mr_no)

        # Concurrent Chemotherapy parameters from POST
        concurrent_received = request.POST.get('concurrent_received') == '1'
        conc_regimen_id = request.POST.get('conc_chemo_regimen_id') or None
        conc_planned = conc_planned_val if conc_planned_val is not None else 5
        if conc_rec_val is not None:
            conc_received = conc_rec_val
        elif concurrent_course and concurrent_course.received_cycles is not None:
            conc_received = concurrent_course.received_cycles
        else:
            conc_received = conc_planned

        # Validate existing concurrent chemotherapy dates within EBRT dates
        if concurrent_received and concurrent_course:
            for cyc in concurrent_course.cycles.all():
                if ebrt_start_date and cyc.cycle_date < ebrt_start_date:
                    messages.error(
                        request,
                        f"Validation Failed: Concurrent chemotherapy cycle #{cyc.cycle_number} date ({cyc.cycle_date}) "
                        f"lies outside the EBRT treatment dates (precedes RT start {ebrt_start_date})."
                    )
                    return redirect('ebrt_edit', mr_no=patient.mr_no, course_id=course.ebrt_course_id)
                if ebrt_end_date and cyc.cycle_date > ebrt_end_date:
                    messages.error(
                        request,
                        f"Validation Failed: Concurrent chemotherapy cycle #{cyc.cycle_number} date ({cyc.cycle_date}) "
                        f"lies outside the EBRT treatment dates (follows RT end {ebrt_end_date})."
                    )
                    return redirect('ebrt_edit', mr_no=patient.mr_no, course_id=course.ebrt_course_id)

        # Save EBRT Course
        if not course:
            course = EBRTCourse(patient=patient, entered_by=request.user.username)

        # Treatment Completion & Compliance Validation
        from core.compliance import validate_and_apply_compliance, get_compliance_context
        is_comp_valid, comp_err = validate_and_apply_compliance(request, course, scheduled_start_date=ebrt_start_date)
        if not is_comp_valid:
            messages.error(request, f"Validation Failed: {comp_err}")
            return redirect('ebrt_edit', mr_no=patient.mr_no, course_id=course.ebrt_course_id) if course.ebrt_course_id else redirect('ebrt_add', mr_no=patient.mr_no)

        # Validation Matrix Rule: Declared concurrent cycles are incomplete -> Do not permit completion
        is_marking_completed = (course.treatment_status == 'COMPLETED')

        if is_marking_completed and concurrent_received:
            # Check declared concurrent cycles completion
            total_declared = conc_planned
            completed_cycles = 0
            if concurrent_course:
                completed_cycles = concurrent_course.cycles.filter(cycle_status__in=['Administered', 'Completed']).count()

            if completed_cycles < total_declared:
                messages.error(
                    request,
                    f"Validation Failed: Cannot mark EBRT course as Completed because declared concurrent chemotherapy cycles "
                    f"({completed_cycles} completed of {total_declared} declared) are incomplete."
                )
                return redirect('ebrt_edit', mr_no=patient.mr_no, course_id=course.ebrt_course_id) if course.ebrt_course_id else redirect('ebrt_add', mr_no=patient.mr_no)

        tracked_ebrt = [
            'ebrt_intent_id', 'ebrt_technique_id', 'treatment_centre_id', 'initial_rt_machine_id',
            'treatment_status', 'total_dose_gy', 'total_fractions', 'dose_per_fraction_gy',
            'simulation_date', 'contouring_date', 'plan_approval_date', 'ebrt_start_date', 'ebrt_end_date',
            'treatment_interrupted', 'interruption_days',
        ]
        old_ebrt_snap = snapshot_fields(course, tracked_ebrt)

        course.ebrt_intent_id = request.POST.get('ebrt_intent_id') or None
        course.ebrt_technique_id = request.POST.get('ebrt_technique_id') or None
        course.treatment_centre_id = request.POST.get('treatment_centre_id') or None
        course.initial_rt_machine_id = request.POST.get('initial_rt_machine_id') or None

        course.treatment_completed = (course.treatment_status == 'COMPLETED')
        if course.treatment_status == 'COMPLETED':
            c_stat = TreatmentCourseStatus.objects.filter(status_name__icontains='Completed', is_active=True).first()
            if c_stat:
                course.course_status = c_stat
        elif course.treatment_status == 'PLANNED':
            p_stat = TreatmentCourseStatus.objects.filter(status_name__icontains='Planned', is_active=True).first()
            if p_stat:
                course.course_status = p_stat
        elif course.treatment_status == 'ONGOING':
            p_stat = TreatmentCourseStatus.objects.filter(status_name__icontains='Progress', is_active=True).first()
            if p_stat:
                course.course_status = p_stat
        elif course.treatment_status == 'DISCONTINUED':
            p_stat = TreatmentCourseStatus.objects.filter(status_name__icontains='Discontinued', is_active=True).first()
            if p_stat:
                course.course_status = p_stat

        course.total_dose_gy = tot_dose
        course.total_fractions = tot_fx
        course.dose_per_fraction_gy = dpf

        course.simulation_date = simulation_date
        course.contouring_date = contouring_date
        course.plan_approval_date = plan_approval_date
        course.ebrt_start_date = ebrt_start_date
        course.ebrt_end_date = ebrt_end_date

        course.treatment_interrupted = bool(request.POST.get('treatment_interrupted'))
        course.interruption_days = int_days_val if int_days_val is not None else 0
        course.long_gap_notes = request.POST.get('long_gap_notes', '')

        course.last_modified_by = request.user.username
        course.save()

        # Update EBRT Sites
        selected_sites = request.POST.getlist('ebrt_sites')
        if selected_sites:
            EBRTCourseSite.objects.filter(ebrt_course=course).delete()
            for s_id in selected_sites:
                EBRTCourseSite.objects.create(ebrt_course=course, ebrt_site_id=int(s_id))

        # Save Embedded Concurrent Chemotherapy Course
        if concurrent_received:
            if not concurrent_course:
                concurrent_course = ConcurrentChemoCourse.objects.create(
                    patient=patient,
                    linked_ebrt_course=course,
                    entered_by=request.user.username
                )
            concurrent_course.concurrent_received = True
            if conc_regimen_id:
                concurrent_course.chemo_regimen_id = conc_regimen_id
            concurrent_course.planned_cycles = conc_planned
            concurrent_course.received_cycles = conc_received
            concurrent_course.conc_chemo_start_date = ebrt_start_date
            concurrent_course.conc_chemo_end_date = ebrt_end_date
            concurrent_course.save()
        else:
            if concurrent_course:
                concurrent_course.concurrent_received = False
                concurrent_course.save()

        log_field_changes(
            request.user,
            'tblEBRTCourse',
            f"{patient.mr_no}-EBRT#{course.ebrt_course_id}",
            old_ebrt_snap,
            course,
            tracked_ebrt,
            action="UPDATE" if course_id else "INSERT",
            notes=f"Saved EBRT course: {course.total_dose_gy} Gy / {course.total_fractions}# (Concurrent: {'Yes' if concurrent_received else 'No'})",
        )

        if concurrent_received:
            messages.success(request, f"EBRT course for {patient.pt_name} saved. You can now record concurrent chemotherapy cycles in Section 4 below.")
        else:
            messages.success(request, f"EBRT course for {patient.pt_name} saved.")
        if 'save_next' in request.POST:
            return redirect('examination_detail', mr_no=patient.mr_no, enc_type='pre-brachy')
        if concurrent_received and not course_id:
            return redirect(f"/radiotherapy/{patient.mr_no}/ebrt/{course.ebrt_course_id}/edit/#concChemoContainer")
        return redirect('ebrt_edit', mr_no=patient.mr_no, course_id=course.ebrt_course_id)

    current_site_ids = [s.ebrt_site_id for s in course.sites.all()] if course else []
    if concurrent_course:
        from systemic.views import resequence_concurrent_cycles
        resequence_concurrent_cycles(concurrent_course)
        concurrent_cycles = concurrent_course.cycles.all().order_by('cycle_date', 'conc_chemo_cycle_id').prefetch_related('drugs__chemo_agent', 'drugs__dose_unit', 'drugs__chemo_route')
    else:
        concurrent_cycles = []

    from core.lookup_defaults import get_default_lookup_id
    default_intent_id = get_default_lookup_id('intent')
    default_technique_id = get_default_lookup_id('technique')
    default_machine_id = get_default_lookup_id('machine')
    default_centre_id = get_default_lookup_id('centre')

    from core.compliance import get_compliance_context

    ctx = {
        'patient': patient,
        'course': course,
        'intents': intents,
        'techniques': techniques,
        'centres': centres,
        'machines': machines,
        'statuses': statuses,
        'ebrt_sites': ebrt_sites,
        'current_site_ids': current_site_ids,
        'interruption_reasons': interruption_reasons,
        'concurrent_course': concurrent_course,
        'concurrent_cycles': concurrent_cycles,
        'chemo_regimens': chemo_regimens,
        'chemo_agents': chemo_agents,
        'dose_units': dose_units,
        'chemo_routes': chemo_routes,
        'default_intent_id': default_intent_id,
        'default_technique_id': default_technique_id,
        'default_machine_id': default_machine_id,
        'default_centre_id': default_centre_id,
    }
    ctx.update(get_compliance_context(course))
    return render(request, 'radiotherapy/ebrt_form.html', ctx)


@login_required
def ebrt_concurrent_cycle_save_view(request, mr_no, course_id, cycle_id=None):
    """
    Directly adds or updates a concurrent chemotherapy cycle and drug administration under an EBRT course.
    Enforces Validation: Concurrent date lies outside EBRT dates -> Prevent save.
    """
    if request.method != 'POST':
        return redirect('ebrt_edit', mr_no=mr_no, course_id=course_id)

    if not can_enter_treatment(request.user):
        messages.error(request, "Permission denied: Treatment entry privileges required.")
        return redirect('radiotherapy_hub', mr_no=mr_no)

    patient = get_object_or_404(Patient, mr_no=mr_no, soft_deleted=False)
    course = get_object_or_404(EBRTCourse, ebrt_course_id=course_id, patient=patient)

    if course.approval_locked:
        messages.error(request, "Record is locked against modifications.")
        return redirect('ebrt_edit', mr_no=patient.mr_no, course_id=course.ebrt_course_id)

    conc_course = course.concurrent_chemo_courses.first()
    if not conc_course:
        conc_course = ConcurrentChemoCourse.objects.create(
            patient=patient,
            linked_ebrt_course=course,
            concurrent_received=True,
            planned_cycles=5,
            received_cycles=5,
            entered_by=request.user.username
        )

    cycle_date = parse_date_str(request.POST.get('cycle_date'))
    if not cycle_date:
        messages.error(request, "Cycle date is mandatory.")
        return redirect('ebrt_edit', mr_no=patient.mr_no, course_id=course.ebrt_course_id)

    if cycle_date > date.today():
        messages.error(request, f"Validation Failed: Cycle date ({cycle_date.strftime('%d-%b-%Y')}) cannot be a future date.")
        return redirect('ebrt_edit', mr_no=patient.mr_no, course_id=course.ebrt_course_id)

    # Date validation: EBRT Start <= cycle_date <= EBRT End
    if not course.ebrt_start_date:
        messages.error(request, "Validation Failed: EBRT Start Date must be specified on the course before recording concurrent chemotherapy cycles.")
        return redirect('ebrt_edit', mr_no=patient.mr_no, course_id=course.ebrt_course_id)

    if course.ebrt_start_date and cycle_date < course.ebrt_start_date:
        messages.error(request, f"Validation Failed: Concurrent chemotherapy cycle date ({cycle_date.strftime('%d-%b-%Y')}) must not precede EBRT start date ({course.ebrt_start_date.strftime('%d-%b-%Y')}).")
        return redirect('ebrt_edit', mr_no=patient.mr_no, course_id=course.ebrt_course_id)

    if course.ebrt_end_date and cycle_date > course.ebrt_end_date:
        messages.error(request, f"Validation Failed: Concurrent chemotherapy cycle date ({cycle_date.strftime('%d-%b-%Y')}) must not follow EBRT end date ({course.ebrt_end_date.strftime('%d-%b-%Y')}).")
        return redirect('ebrt_edit', mr_no=patient.mr_no, course_id=course.ebrt_course_id)

    if cycle_id:
        cycle = get_object_or_404(ConcurrentChemoCycle, conc_chemo_cycle_id=cycle_id, course=conc_course)
        cycle.cycle_date = cycle_date
        cycle.cycle_status = request.POST.get('cycle_status', 'Administered')
        cycle.save()
    else:
        current_cycle_count = conc_course.cycles.count()
        received_limit = conc_course.received_cycles if (conc_course.received_cycles is not None and conc_course.received_cycles > 0) else conc_course.planned_cycles
        if received_limit is not None and current_cycle_count >= received_limit:
            messages.error(
                request,
                f"Validation Failed: Cannot add cycle #{current_cycle_count + 1}. "
                f"You have declared {received_limit} cycles administered. "
                f"Please update 'Cycles Administered' in the EBRT course record if additional cycles were given."
            )
            return redirect('ebrt_edit', mr_no=patient.mr_no, course_id=course.ebrt_course_id)

        cycle_num = current_cycle_count + 1
        cycle = ConcurrentChemoCycle.objects.create(
            course=conc_course,
            cycle_number=cycle_num,
            cycle_date=cycle_date,
            cycle_status=request.POST.get('cycle_status', 'Administered'),
            pre_cycle_notes=request.POST.get('pre_cycle_notes', ''),
            cycle_toxicity=request.POST.get('cycle_toxicity', '')
        )

    chemo_agent_id = request.POST.get('chemo_agent_id')
    if chemo_agent_id:
        dose_val = float(request.POST.get('dose')) if request.POST.get('dose') else None
        # Default dose_unit to 'mg' if not provided
        dose_unit_id = request.POST.get('dose_unit_id') or None
        if not dose_unit_id:
            mg_unit = DoseUnit.objects.filter(unit_name='mg').first()
            if mg_unit:
                dose_unit_id = mg_unit.unit_id
        no_of_days = int(request.POST.get('no_of_days') or 1)
        day_of_admin = int(request.POST.get('day_of_administration') or 1)
        chemo_route_id = request.POST.get('chemo_route_id') or None
        if cycle_id and cycle.drugs.exists():
            drug = cycle.drugs.first()
            drug.chemo_agent_id = chemo_agent_id
            drug.dose = dose_val
            drug.dose_unit_id = dose_unit_id
            drug.no_of_days = no_of_days
            drug.day_of_administration = day_of_admin
            drug.chemo_route_id = chemo_route_id
            drug.save()
        else:
            ConcurrentChemoDrug.objects.create(
                cycle=cycle,
                chemo_agent_id=chemo_agent_id,
                dose=dose_val,
                dose_unit_id=dose_unit_id,
                no_of_days=no_of_days,
                day_of_administration=day_of_admin,
                chemo_route_id=chemo_route_id,
                administered=True
            )

        # Auto-link course regimen if not already established
        if not conc_course.chemo_regimen:
            agent_obj = ChemoAgent.objects.filter(agent_id=chemo_agent_id).first()
            if agent_obj:
                if 'cisplatin' in agent_obj.agent_name.lower():
                    cis_reg = ChemoRegimen.objects.filter(regimen_code__icontains='Single-agent Cis').first() or ChemoRegimen.objects.filter(regimen_description__icontains='Cisplatin alone').first()
                    if cis_reg:
                        conc_course.chemo_regimen = cis_reg
                elif 'carboplatin' in agent_obj.agent_name.lower():
                    carbo_reg = ChemoRegimen.objects.filter(regimen_code__icontains='Single-agent Carbo').first() or ChemoRegimen.objects.filter(regimen_description__icontains='Carboplatin alone').first()
                    if carbo_reg:
                        conc_course.chemo_regimen = carbo_reg

    if conc_course.received_cycles is None:
        conc_course.received_cycles = conc_course.cycles.count()
    conc_course.save()

    from systemic.views import resequence_concurrent_cycles
    resequence_concurrent_cycles(conc_course)
    cycle.refresh_from_db()

    msg = f"Concurrent chemotherapy cycle #{cycle.cycle_number} updated (chronologically sorted)." if cycle_id else f"Concurrent chemotherapy cycle #{cycle.cycle_number} recorded (chronologically sorted)."
    messages.success(request, msg)
    return redirect('ebrt_edit', mr_no=patient.mr_no, course_id=course.ebrt_course_id)


ebrt_concurrent_cycle_add_view = ebrt_concurrent_cycle_save_view


@login_required
def ebrt_concurrent_cycle_delete_view(request, mr_no, course_id, cycle_id):
    """Deletes a concurrent chemotherapy cycle."""
    if request.method != 'POST':
        return redirect('ebrt_edit', mr_no=mr_no, course_id=course_id)

    if not can_enter_treatment(request.user):
        messages.error(request, "Permission denied: Treatment entry privileges required.")
        return redirect('radiotherapy_hub', mr_no=mr_no)

    patient = get_object_or_404(Patient, mr_no=mr_no, soft_deleted=False)
    course = get_object_or_404(EBRTCourse, ebrt_course_id=course_id, patient=patient)

    if course.approval_locked:
        messages.error(request, "Record is locked against modifications.")
        return redirect('ebrt_edit', mr_no=patient.mr_no, course_id=course.ebrt_course_id)

    conc_course = course.concurrent_chemo_courses.first()
    if conc_course:
        cycle = get_object_or_404(ConcurrentChemoCycle, conc_chemo_cycle_id=cycle_id, course=conc_course)
        cycle.delete()
        from systemic.views import resequence_concurrent_cycles
        resequence_concurrent_cycles(conc_course)
        conc_course.save()
        messages.success(request, "Concurrent chemotherapy cycle removed.")

    return redirect('ebrt_edit', mr_no=patient.mr_no, course_id=course.ebrt_course_id)



@login_required
def brachy_form_view(request, mr_no, course_id=None):
    """Replicates frmBrachySessions - Brachytherapy sessions & EQD2 tissue parameters."""
    patient = get_object_or_404(Patient, mr_no=mr_no, soft_deleted=False)
    course = get_object_or_404(BrachyCourse, brachy_course_id=course_id, patient=patient) if course_id else None

    sources = BrachySourceType.objects.filter(is_active=True)
    dosings = BrachyDosing.objects.filter(is_active=True)
    centres = TreatmentCentre.objects.filter(is_active=True)
    statuses = TreatmentCourseStatus.objects.filter(is_active=True)
    applicators = BrachyApplicator.objects.filter(is_active=True)
    ebrt_courses = patient.ebrt_courses.filter(soft_deleted=False).order_by('course_sequence')

    if request.method == 'POST':
        if not can_enter_treatment(request.user):
            messages.error(request, "Permission denied: Your role does not allow entering or editing brachytherapy courses.")
            return redirect('radiotherapy_hub', mr_no=patient.mr_no)
        if course and course.approval_locked:
            messages.error(request, "This brachytherapy course is formally approved and locked against modifications.")
            return redirect('brachy_edit', mr_no=patient.mr_no, course_id=course.brachy_course_id)
        if not course:
            course = BrachyCourse(patient=patient, entered_by=request.user.username)

        rx_dose, err_rx = parse_float_field(request.POST.get('prescription_dose_gy'), 'Prescription Dose (Gy)', min_val=0.1, max_val=60.0)
        apps_planned, err_ap = parse_int_field(request.POST.get('total_applications_planned') or 2, 'Planned Applications', min_val=1, max_val=20)
        fx_planned, err_fp = parse_int_field(request.POST.get('total_fractions_planned') or 4, 'Planned Fractions', min_val=1, max_val=30)
        fx_deliv_post, err_fd = parse_int_field(request.POST.get('total_fractions_delivered'), 'Delivered Fractions', min_val=0, max_val=30)
        ab_t, err_abt = parse_float_field(request.POST.get('alpha_beta_tumor') or 10.0, 'Tumor α/β', min_val=0.5, max_val=30.0)
        ab_b, err_abb = parse_float_field(request.POST.get('alpha_beta_bladder') or 3.0, 'Bladder α/β', min_val=0.5, max_val=30.0)
        ab_r, err_abr = parse_float_field(request.POST.get('alpha_beta_rectum') or 3.0, 'Rectum α/β', min_val=0.5, max_val=30.0)
        ab_s, err_abs = parse_float_field(request.POST.get('alpha_beta_sigmoid') or 3.0, 'Sigmoid α/β', min_val=0.5, max_val=30.0)
        br_errs = [e for e in (err_rx, err_ap, err_fp, err_fd, err_abt, err_abb, err_abr, err_abs) if e]
        if br_errs:
            for e in br_errs:
                messages.error(request, f"Validation Failed: {e}")
            return redirect('brachy_edit', mr_no=patient.mr_no, course_id=course.brachy_course_id) if course.brachy_course_id else redirect('brachy_add', mr_no=patient.mr_no)

        tracked_brachy = [
            'brachy_source_id', 'brachy_dosing_id', 'treatment_centre_id', 'linked_ebrt_course_id',
            'prescription_dose_gy', 'total_applications_planned', 'total_fractions_planned',
            'brachy_start_date', 'brachy_end_date', 'alpha_beta_tumor', 'alpha_beta_bladder',
            'alpha_beta_rectum', 'alpha_beta_sigmoid', 'treatment_status',
        ]
        old_brachy_snap = snapshot_fields(course, tracked_brachy)

        course.brachy_source_id = request.POST.get('brachy_source_id') or None
        course.brachy_dosing_id = request.POST.get('brachy_dosing_id') or None
        course.treatment_centre_id = request.POST.get('treatment_centre_id') or None
        course.linked_ebrt_course_id = request.POST.get('linked_ebrt_course_id') or None

        course.prescription_dose_gy = rx_dose
        course.total_applications_planned = apps_planned if apps_planned is not None else 2
        course.total_fractions_planned = fx_planned if fx_planned is not None else 4
        if course_id:
            course.total_fractions_delivered = BrachyFraction.objects.filter(brachy_session__brachy_course=course).count()
        elif fx_deliv_post is not None:
            course.total_fractions_delivered = fx_deliv_post
        else:
            course.total_fractions_delivered = 0

        start_d = parse_date_str(request.POST.get('brachy_start_date'))
        end_d = parse_date_str(request.POST.get('brachy_end_date'))
        raw_br_status = (request.POST.get('treatment_status') or 'PLANNED').strip().upper()
        if raw_br_status not in ('PLANNED', 'NOT_STARTED'):
            if start_d and start_d > date.today():
                messages.error(request, f"Validation Failed: Brachy Start Date ({start_d.strftime('%d-%b-%Y')}) cannot be a future date.")
                return redirect('brachy_edit', mr_no=patient.mr_no, course_id=course.brachy_course_id) if course.brachy_course_id else redirect('brachy_add', mr_no=patient.mr_no)
            if end_d and raw_br_status not in ('ONGOING', 'ON_HOLD') and end_d > date.today():
                messages.error(request, f"Validation Failed: Brachy End Date ({end_d.strftime('%d-%b-%Y')}) cannot be a future date.")
                return redirect('brachy_edit', mr_no=patient.mr_no, course_id=course.brachy_course_id) if course.brachy_course_id else redirect('brachy_add', mr_no=patient.mr_no)
        if start_d and end_d and end_d < start_d:
            messages.error(request, "Validation Failed: Brachy End Date cannot precede Start Date.")
            return redirect('brachy_edit', mr_no=patient.mr_no, course_id=course.brachy_course_id) if course.brachy_course_id else redirect('brachy_add', mr_no=patient.mr_no)
        course.brachy_start_date = start_d
        course.brachy_end_date = end_d

        course.alpha_beta_tumor = ab_t if ab_t is not None else 10.0
        course.alpha_beta_bladder = ab_b if ab_b is not None else 3.0
        course.alpha_beta_rectum = ab_r if ab_r is not None else 3.0
        course.alpha_beta_sigmoid = ab_s if ab_s is not None else 3.0

        # Treatment Completion & Compliance Validation
        from core.compliance import validate_and_apply_compliance, get_compliance_context
        is_comp_valid, comp_err = validate_and_apply_compliance(request, course, scheduled_start_date=start_d)
        if not is_comp_valid:
            messages.error(request, f"Validation Failed: {comp_err}")
            return redirect('brachy_edit', mr_no=patient.mr_no, course_id=course.brachy_course_id) if course.brachy_course_id else redirect('brachy_add', mr_no=patient.mr_no)

        is_completed = (course.treatment_status == 'COMPLETED') or bool(request.POST.get('is_course_completed'))
        if is_completed:
            missing_errors = []
            if course.brachy_course_id:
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
                        missing_errors.append(f"Session #{sess.session_number} ({sess.applicator.name}): {'; '.join(errs.values())}")
            if missing_errors:
                messages.error(request, f"Cannot mark Brachy Course Completed: {'; '.join(missing_errors)}")
                return redirect('brachy_edit', mr_no=patient.mr_no, course_id=course.brachy_course_id) if course.brachy_course_id else redirect('brachy_add', mr_no=patient.mr_no)

            course.completion_status = 'Completed'
            completed_status = TreatmentCourseStatus.objects.filter(status_name__icontains='Completed', is_active=True).first()
            if completed_status:
                course.course_status = completed_status
        else:
            course.completion_status = course.get_treatment_status_display()
            if course.treatment_status == 'PLANNED':
                p_stat = TreatmentCourseStatus.objects.filter(status_name__icontains='Planned', is_active=True).first()
                if p_stat:
                    course.course_status = p_stat
            elif course.treatment_status == 'ONGOING':
                p_stat = TreatmentCourseStatus.objects.filter(status_name__icontains='Progress', is_active=True).first()
                if p_stat:
                    course.course_status = p_stat
            elif course.treatment_status == 'DISCONTINUED':
                p_stat = TreatmentCourseStatus.objects.filter(status_name__icontains='Discontinued', is_active=True).first()
                if p_stat:
                    course.course_status = p_stat

        course.save()

        log_field_changes(
            request.user,
            'tblBrachyCourse',
            f"{patient.mr_no}-Brachy#{course.brachy_course_id}",
            old_brachy_snap,
            course,
            tracked_brachy,
            action="UPDATE" if course_id else "INSERT",
            notes=f"Saved Brachytherapy course ({course.brachy_dosing})",
        )

        messages.success(request, f"Brachytherapy course for {patient.pt_name} saved.")
        if 'add_session' in request.POST:
            return redirect('brachy_session_add', mr_no=patient.mr_no, course_id=course.brachy_course_id)
        if 'save_next' in request.POST:
            return redirect('adjuvant_router', mr_no=patient.mr_no)
        if 'save_dashboard' in request.POST:
            return redirect('patient_dashboard', mr_no=patient.mr_no)
        if 'save_stay' in request.POST:
            return redirect('brachy_edit', mr_no=patient.mr_no, course_id=course.brachy_course_id)
        return redirect('adjuvant_router', mr_no=patient.mr_no)

    from .dosimetry import compute_brachy_course_dosimetry

    if course and course.pk:
        sessions = course.sessions.all().prefetch_related(
            'fractions', 'applicator', 'image_guidance', 'clinical_encounter__svg_findings__region'
        ).order_by('session_number')
    else:
        sessions = []

    dos = compute_brachy_course_dosimetry(course)
    linked_ebrt = dos['linked_ebrt']
    ebrt_dose = dos['ebrt_dose']
    ebrt_fx = dos['ebrt_fx']
    completed_fractions = dos['per_fraction']

    from core.lookup_defaults import get_default_lookup_id
    default_centre_id = get_default_lookup_id('centre')

    from core.compliance import get_compliance_context

    ctx = {
        'patient': patient,
        'course': course,
        'sources': sources,
        'dosings': dosings,
        'centres': centres,
        'statuses': statuses,
        'applicators': applicators,
        'ebrt_courses': ebrt_courses,
        'sessions': sessions,
        'dosimetry': dos,
        'linked_ebrt': linked_ebrt,
        'ebrt_dose': ebrt_dose,
        'ebrt_fx': ebrt_fx,
        'completed_fractions': completed_fractions,
        'ebrt_tumor_eqd2': dos['ebrt_tumor_eqd2'],
        'ebrt_bladder_eqd2': dos['ebrt_bladder_eqd2'],
        'ebrt_rectum_eqd2': dos['ebrt_rectum_eqd2'],
        'ebrt_sigmoid_eqd2': dos['ebrt_sigmoid_eqd2'],
        'tumor_brachy_eqd2': dos['brachy_tumor_eqd2'],
        'bladder_brachy_eqd2': dos['brachy_bladder_eqd2'],
        'rectum_brachy_eqd2': dos['brachy_rectum_eqd2'],
        'sigmoid_brachy_eqd2': dos['brachy_sigmoid_eqd2'],
        'cumulative_tumor_eqd2': dos['combined_tumor_eqd2'],
        'cumulative_bladder_eqd2': dos['combined_bladder_eqd2'],
        'cumulative_rectum_eqd2': dos['combined_rectum_eqd2'],
        'cumulative_sigmoid_eqd2': dos['combined_sigmoid_eqd2'],
        'default_centre_id': default_centre_id,
    }
    ctx.update(get_compliance_context(course))
    return render(request, 'radiotherapy/brachy_form.html', ctx)


@login_required
def brachy_session_form_view(request, mr_no, course_id, session_id=None):
    """Replicates frmBrachySessions - Insertion session and fraction dosimetry."""
    patient = get_object_or_404(Patient, mr_no=mr_no, soft_deleted=False)
    course = get_object_or_404(BrachyCourse, brachy_course_id=course_id, patient=patient)
    session = get_object_or_404(BrachySession, brachy_session_id=session_id, brachy_course=course) if session_id else None

    # Check approval lock and RBAC
    if request.method == 'POST':
        if not can_enter_treatment(request.user):
            messages.error(request, "Permission denied: Your role does not allow modifying brachytherapy applications.")
            return redirect('brachy_edit', mr_no=patient.mr_no, course_id=course.brachy_course_id)
        if course.approval_locked or (session and session.approval_locked):
            messages.error(request, "This brachytherapy course/application is approved and locked. Unapprove the course before editing.")
            return redirect('brachy_edit', mr_no=patient.mr_no, course_id=course.brachy_course_id)

    applicators = ApplicatorType.objects.filter(active=True).order_by('display_order', 'name')
    guidances = BrachyImageGuidance.objects.filter(is_active=True)
    sources = BrachySourceType.objects.filter(is_active=True)
    dosings = BrachyDosing.objects.filter(is_active=True)
    anaesthesias = AnaesthesiaType.objects.filter(is_active=True)
    session_statuses = BrachySessionStatus.objects.filter(is_active=True)
    fraction = session.fractions.first() if session else None
    clinical_encounter = session.clinical_encounter if (session and session.clinical_encounter_id) else None
    svg_findings = clinical_encounter.svg_findings.filter(soft_deleted=False).select_related('region') if clinical_encounter else []

    form_errors = {}
    if request.method == 'POST':
        form = BrachySessionForm(request.POST, instance=session, course=course)
        if form.is_valid():
            session = form.save(commit=False)
            session.brachy_course = course
            session.clinical_notes = request.POST.get('clinical_notes', '').strip()
            session.save()

            # Sync dosing and source to course if not set on course
            if session.brachy_dosing and not course.brachy_dosing:
                course.brachy_dosing = session.brachy_dosing
            if session.brachy_source and not course.brachy_source:
                course.brachy_source = session.brachy_source
            course.save()

            # Save per-application clinical details & SVG encounter for Application #2+ (or when requested)
            has_clin_metrics = any(
                request.POST.get(k, '').strip()
                for k in (
                    'clinical_notes', 'clin_tumour_size_cm', 'clin_tumour_size_2_cm', 'clin_tumour_size_3_cm',
                    'clin_para_extent_left_cm', 'clin_para_extent_right_cm', 'clin_vaginal_distal_introitus_cm'
                )
            ) or (
                request.POST.get('clin_parametrial_invasion') == '1'
                or request.POST.get('clin_rectal_invasion') == '1'
                or request.POST.get('clin_vaginal_invasion') == '1'
                or request.POST.get('clin_bladder_invasion') == '1'
                or 'open_clinical_diagram' in request.POST
                or 'auto_populate_clinical_svg' in request.POST
            )

            if session.session_number > 1 or session.clinical_encounter_id or has_clin_metrics:
                enc = session.clinical_encounter
                if not enc:
                    enc_type_obj = (
                        EncounterType.objects.filter(encounter_type_name__icontains='On-Treatment').first()
                        or EncounterType.objects.filter(encounter_type_name__icontains='Other').first()
                        or EncounterType.objects.first()
                    )
                    enc = Encounter(
                        patient=patient,
                        encounter_type=enc_type_obj,
                        entered_by=request.user.username,
                    )
                enc.encounter_date = session.session_date
                enc.examination_findings = session.clinical_notes
                enc.parametrial_invasion = request.POST.get('clin_parametrial_invasion') == '1'
                if enc.parametrial_invasion:
                    enc.para_left = bool(request.POST.get('clin_para_left'))
                    enc.para_right = bool(request.POST.get('clin_para_right'))
                    enc.para_extent_left_cm = float(request.POST.get('clin_para_extent_left_cm')) if request.POST.get('clin_para_extent_left_cm') else None
                    enc.para_extent_right_cm = float(request.POST.get('clin_para_extent_right_cm')) if request.POST.get('clin_para_extent_right_cm') else None
                else:
                    enc.para_left = False
                    enc.para_right = False
                    enc.para_extent_left_cm = None
                    enc.para_extent_right_cm = None

                enc.rectal_invasion = request.POST.get('clin_rectal_invasion') == '1'
                enc.vaginal_invasion = request.POST.get('clin_vaginal_invasion') == '1'
                if enc.vaginal_invasion:
                    enc.vaginal_extent = (request.POST.get('clin_vaginal_extent') or '').strip() or None
                    dist_raw = (request.POST.get('clin_vaginal_distal_introitus_cm') or '').strip()
                    enc.vaginal_distal_introitus_cm = float(dist_raw) if dist_raw else None
                else:
                    enc.vaginal_extent = None
                    enc.vaginal_distal_introitus_cm = None
                enc.bladder_invasion = request.POST.get('clin_bladder_invasion') == '1'

                enc.tumour_size_cm = float(request.POST.get('clin_tumour_size_cm')) if request.POST.get('clin_tumour_size_cm') else None
                enc.tumour_size_2_cm = float(request.POST.get('clin_tumour_size_2_cm')) if request.POST.get('clin_tumour_size_2_cm') else None
                enc.tumour_size_3_cm = float(request.POST.get('clin_tumour_size_3_cm')) if request.POST.get('clin_tumour_size_3_cm') else None
                enc.tandem_length_cm = session.tandem_length_cm
                enc.tandem_sounded = bool(session.tandem_length_cm and session.tandem_length_cm > 0)
                enc.last_modified_by = request.user.username
                enc.save()

                if session.clinical_encounter_id != enc.clinical_id:
                    session.clinical_encounter = enc
                    session.save(update_fields=['clinical_encounter'])
                clinical_encounter = enc

            # Update or create fraction dosimetry
            if not fraction:
                fraction = BrachyFraction(
                    brachy_session=session,
                    overall_fraction_number=course.total_fractions_delivered + 1
                )

            # Parse fraction dosimetry safely
            fx_dose, err_fd = parse_float_field(request.POST.get('dose_delivered_gy'), 'Delivered Dose (Gy)', min_val=0.0, max_val=25.0)
            fx_dwell, err_dw = parse_float_field(request.POST.get('total_dwell_time_seconds') or 0, 'Dwell Time (s)', min_val=0.0, max_val=7200.0)
            fx_b, err_b = parse_float_field(request.POST.get('bladder_dose_2cc_gy'), 'Bladder 2cc (Gy)', min_val=0.0, max_val=25.0)
            fx_r, err_r = parse_float_field(request.POST.get('rectum_dose_2cc_gy'), 'Rectum 2cc (Gy)', min_val=0.0, max_val=25.0)
            fx_s, err_s = parse_float_field(request.POST.get('sigmoid_dose_2cc_gy'), 'Sigmoid 2cc (Gy)', min_val=0.0, max_val=25.0)
            fx_d90, err_d90 = parse_float_field(request.POST.get('hrctv_d90_gy'), 'HR-CTV D90 (Gy)', min_val=0.0, max_val=30.0)
            fx_d98, err_d98 = parse_float_field(request.POST.get('hrctv_d98_gy'), 'HR-CTV D98 (Gy)', min_val=0.0, max_val=30.0)
            fx_vol, err_vol = parse_float_field(request.POST.get('volume_hrctv_cc'), 'HR-CTV Volume (cc)', min_val=0.0, max_val=500.0)
            fx_pt_a, err_pta = parse_float_field(request.POST.get('point_a_dose_gy'), 'Point A Dose (Gy)', min_val=0.0, max_val=25.0)
            fx_trak, err_trak = parse_float_field(request.POST.get('trak_gy_m2'), 'TRAK (Gy·m²)', min_val=0.0, max_val=1.0)
            fx_errs = [e for e in (err_fd, err_dw, err_b, err_r, err_s, err_d90, err_d98, err_vol, err_pta, err_trak) if e]
            if fx_errs:
                for e in fx_errs:
                    messages.error(request, f"Validation Failed: {e}")
                return redirect('brachy_session_edit', mr_no=patient.mr_no, course_id=course.brachy_course_id, session_id=session.brachy_session_id)

            fraction.fraction_date = session.session_date
            fraction.prescribed_dose_gy = fx_dose
            fraction.dose_delivered_gy = fx_dose
            fraction.total_dwell_time_seconds = fx_dwell if fx_dwell is not None else 0.0

            # OAR doses (2cc)
            fraction.bladder_dose_2cc_gy = fx_b
            fraction.rectum_dose_2cc_gy = fx_r
            fraction.sigmoid_dose_2cc_gy = fx_s

            # Target coverage & Point A / TRAK
            fraction.hrctv_d90_gy = fx_d90
            fraction.hrctv_d98_gy = fx_d98
            fraction.volume_hrctv_cc = fx_vol
            fraction.point_a_dose_gy = fx_pt_a
            fraction.trak_gy_m2 = fx_trak
            fraction.save()

            # Update delivered count on course
            course.total_fractions_delivered = BrachyFraction.objects.filter(brachy_session__brachy_course=course).count()
            course.save()

            AuditLog.objects.create(
                username=request.user.username,
                full_name=request.user.first_name,
                action="UPDATE" if session_id else "INSERT",
                table_affected="tblBrachySessions",
                record_ref=f"Session#{session.brachy_session_id}",
                notes=f"Saved brachy application #{session.session_number}: {session.applicator}"
            )

            if 'auto_populate_clinical_svg' in request.POST and clinical_encounter:
                from clinical.svg_generator import auto_populate_svg_from_encounter
                codes = auto_populate_svg_from_encounter(clinical_encounter, user_username=request.user.username, force_overwrite=True)
                messages.success(request, f"Brachy application #{session.session_number} saved and {len(codes)} SVG zone(s) auto-populated.")
                return redirect('brachy_session_edit', mr_no=patient.mr_no, course_id=course.brachy_course_id, session_id=session.brachy_session_id)

            if 'open_clinical_diagram' in request.POST and clinical_encounter:
                return redirect(f"/clinical/encounter/{clinical_encounter.clinical_id}/diagram/?return_to=brachy_session&course_id={course.brachy_course_id}&session_id={session.brachy_session_id}")

            messages.success(request, f"Brachy application #{session.session_number} saved.")
            return redirect('brachy_edit', mr_no=patient.mr_no, course_id=course.brachy_course_id)
        else:
            form_errors = form.errors
            for field, err_list in form.errors.items():
                for err in err_list:
                    messages.error(request, f"{err}")
    else:
        form = BrachySessionForm(instance=session, course=course)

    # Build applicator rules dictionary for instant client-side dynamic validation
    rules_dict = {}
    for app in applicators:
        app_rules = []
        for r in app.field_rules.select_related('measurement_definition').order_by('display_order', 'id'):
            if r.measurement_definition.active:
                app_rules.append({
                    'code': r.measurement_definition.code,
                    'label': r.measurement_definition.label,
                    'enabled': r.enabled,
                    'required': r.required,
                    'unit': r.measurement_definition.unit,
                    'min_value': r.get_minimum_value(),
                    'max_value': r.get_maximum_value(),
                    'data_type': r.measurement_definition.data_type,
                    'display_order': r.display_order,
                })
        rules_dict[str(app.id)] = app_rules

    from core.lookup_defaults import get_default_lookup_id
    default_guidance_id = get_default_lookup_id('guidance')
    default_dosing_id = get_default_lookup_id('dosing')
    default_source_id = get_default_lookup_id('source')
    default_anaesthesia_id = get_default_lookup_id('anaesthesia')
    default_applicator_id = get_default_lookup_id('applicator')

    return render(request, 'radiotherapy/brachy_session_form.html', {
        'patient': patient,
        'course': course,
        'session': session,
        'clinical_encounter': clinical_encounter,
        'svg_findings': svg_findings,
        'form': form,
        'form_errors': form_errors,
        'fraction': fraction,
        'applicators': applicators,
        'guidances': guidances,
        'sources': sources,
        'dosings': dosings,
        'anaesthesias': anaesthesias,
        'session_statuses': session_statuses,
        'applicator_rules_json': json.dumps(rules_dict),
        'default_guidance_id': default_guidance_id,
        'default_dosing_id': default_dosing_id,
        'default_source_id': default_source_id,
        'default_anaesthesia_id': default_anaesthesia_id,
        'default_applicator_id': default_applicator_id,
    })


@login_required
def api_applicator_rules_view(request, applicator_id=None):
    """
    JSON API endpoint returning active measurement rules for an applicator type.
    """
    if applicator_id:
        applicator = get_object_or_404(ApplicatorType, id=applicator_id)
        rules = []
        for r in applicator.field_rules.select_related('measurement_definition').order_by('display_order', 'id'):
            if r.measurement_definition.active:
                rules.append({
                    'code': r.measurement_definition.code,
                    'label': r.measurement_definition.label,
                    'enabled': r.enabled,
                    'required': r.required,
                    'unit': r.measurement_definition.unit,
                    'min_value': r.get_minimum_value(),
                    'max_value': r.get_maximum_value(),
                    'data_type': r.measurement_definition.data_type,
                    'display_order': r.display_order,
                })
        return JsonResponse({
            'applicator_id': applicator.id,
            'applicator_name': applicator.name,
            'rules': rules
        })
    else:
        data = {}
        for app in ApplicatorType.objects.filter(active=True):
            rules = []
            for r in app.field_rules.select_related('measurement_definition').order_by('display_order', 'id'):
                if r.measurement_definition.active:
                    rules.append({
                        'code': r.measurement_definition.code,
                        'label': r.measurement_definition.label,
                        'enabled': r.enabled,
                        'required': r.required,
                        'unit': r.measurement_definition.unit,
                        'min_value': r.get_minimum_value(),
                        'max_value': r.get_maximum_value(),
                        'data_type': r.measurement_definition.data_type,
                        'display_order': r.display_order,
                    })
            data[str(app.id)] = {
                'applicator_id': app.id,
                'applicator_name': app.name,
                'rules': rules
            }
        return JsonResponse(data)


@login_required
def applicator_rules_admin_view(request):
    """
    Dedicated administration form for configuring Applicator Types and Field Activation/Validation Rules.
    Restricted to administrator accounts.
    """
    if not is_admin_user(request.user):
        messages.error(request, "Permission Denied: Only administrators can configure applicator measurement rules.")
        return redirect('dashboard')

    applicators = ApplicatorType.objects.all().order_by('display_order', 'id')
    measurement_defs = ApplicatorMeasurementDefinition.objects.all().order_by('display_order', 'id')

    if request.method == 'POST':
        action = request.POST.get('action')

        if action == 'save_rules':
            updated_count = 0
            for app in applicators:
                for mdef in measurement_defs:
                    rule = ApplicatorFieldRule.objects.filter(
                        applicator_type=app,
                        measurement_definition=mdef
                    ).first()
                    prefix = f"rule_{app.id}_{mdef.id}_"
                    enabled_val = bool(request.POST.get(prefix + 'enabled'))
                    required_val = bool(request.POST.get(prefix + 'required'))
                    order_val = int(request.POST.get(prefix + 'order') or mdef.display_order)
                    min_val = request.POST.get(prefix + 'min', '').strip()
                    max_val = request.POST.get(prefix + 'max', '').strip()

                    min_override = float(min_val) if min_val else None
                    max_override = float(max_val) if max_val else None

                    if not rule:
                        rule = ApplicatorFieldRule.objects.create(
                            applicator_type=app,
                            measurement_definition=mdef,
                            enabled=enabled_val,
                            required=required_val,
                            display_order=order_val,
                            min_value_override=min_override,
                            max_value_override=max_override
                        )
                    else:
                        rule.enabled = enabled_val
                        rule.required = required_val
                        rule.display_order = order_val
                        rule.min_value_override = min_override
                        rule.max_value_override = max_override
                        rule.save()
                    updated_count += 1

            AuditLog.objects.create(
                username=request.user.username,
                full_name=request.user.get_full_name(),
                action="UPDATE",
                table_affected="sbtblApplicatorFieldRule",
                record_ref="ApplicatorRulesConfig",
                notes=f"Updated applicator measurement rules configuration by {request.user.username}"
            )
            messages.success(request, "Applicator measurement rules updated successfully.")
            return redirect('applicator_rules_admin')

        elif action == 'add_applicator':
            app_name = request.POST.get('new_applicator_name', '').strip()
            app_order = int(request.POST.get('new_applicator_order') or 1)
            if app_name:
                from django.db.models import Max
                max_id = ApplicatorType.objects.aggregate(m=Max('id'))['m'] or 0
                new_app = ApplicatorType.objects.create(
                    id=max_id + 1,
                    name=app_name,
                    active=True,
                    display_order=app_order
                )
                for idx, mdef in enumerate(measurement_defs, start=1):
                    ApplicatorFieldRule.objects.create(
                        applicator_type=new_app,
                        measurement_definition=mdef,
                        enabled=False,
                        required=False,
                        display_order=idx
                    )
                messages.success(request, f"New applicator '{app_name}' created. Configure its measurement rules below.")
            return redirect('applicator_rules_admin')

        elif action == 'toggle_applicator':
            app_id = request.POST.get('applicator_id')
            app = get_object_or_404(ApplicatorType, id=app_id)
            app.active = not app.active
            app.save()
            status_str = "activated" if app.active else "deactivated"
            messages.info(request, f"Applicator '{app.name}' has been {status_str}.")
            return redirect('applicator_rules_admin')

    # Build matrix of applicator -> measurements
    matrix = []
    for app in applicators:
        app_rules_map = {r.measurement_definition_id: r for r in app.field_rules.all()}
        meas_list = []
        for mdef in measurement_defs:
            rule = app_rules_map.get(mdef.id)
            meas_list.append({
                'mdef': mdef,
                'rule': rule,
                'enabled': rule.enabled if rule else False,
                'required': rule.required if rule else False,
                'order': rule.display_order if rule else mdef.display_order,
                'min': rule.min_value_override if (rule and rule.min_value_override is not None) else '',
                'max': rule.max_value_override if (rule and rule.max_value_override is not None) else '',
            })
        matrix.append({
            'applicator': app,
            'measurements': meas_list
        })

    return render(request, 'radiotherapy/applicator_rules_admin.html', {
        'matrix': matrix,
        'measurement_defs': measurement_defs,
    })


@login_required
def brachy_application_save_view(request, mr_no, course_id, session_id, fraction_id=None):
    """
    Directly adds or updates a brachytherapy application (fraction) under a session.
    Allows multiple applications per insertion session with separate doses.
    """
    if request.method != 'POST':
        return redirect('brachy_edit', mr_no=mr_no, course_id=course_id)

    if not can_enter_dosimetry(request.user):
        messages.error(request, "Permission denied: Your role does not have Brachytherapy Dosimetry privileges.")
        return redirect('brachy_edit', mr_no=mr_no, course_id=course_id)

    patient = get_object_or_404(Patient, mr_no=mr_no, soft_deleted=False)
    course = get_object_or_404(BrachyCourse, brachy_course_id=course_id, patient=patient)
    session = get_object_or_404(BrachySession, brachy_session_id=session_id, brachy_course=course)

    if course.approval_locked or session.approval_locked:
        messages.error(request, "This brachytherapy course/application is formally approved and locked against fraction dose modifications.")
        return redirect('brachy_edit', mr_no=patient.mr_no, course_id=course.brachy_course_id)

    if fraction_id:
        fraction = get_object_or_404(BrachyFraction, brachy_fraction_id=fraction_id, brachy_session=session)
    else:
        total_in_course = BrachyFraction.objects.filter(brachy_session__brachy_course=course).count()
        total_in_session = session.fractions.count()
        fraction = BrachyFraction(
            brachy_session=session,
            fraction_number_in_session=total_in_session + 1,
            overall_fraction_number=total_in_course + 1
        )

    f_date = parse_date_str(request.POST.get('fraction_date')) or session.session_date
    if not f_date:
        messages.error(request, "A valid application date is required.")
        return redirect('brachy_edit', mr_no=patient.mr_no, course_id=course.brachy_course_id)

    from datetime import date
    if f_date > date.today():
        messages.error(request, f"Application date ({f_date.strftime('%d-%b-%Y')}) cannot be a future date.")
        return redirect('brachy_edit', mr_no=patient.mr_no, course_id=course.brachy_course_id)

    if session.session_date and f_date < session.session_date:
        messages.error(request, f"Application date ({f_date.strftime('%d-%b-%Y')}) cannot be before the session insertion date ({session.session_date.strftime('%d-%b-%Y')}).")
        return redirect('brachy_edit', mr_no=patient.mr_no, course_id=course.brachy_course_id)

    fx_dose, err_fd = parse_float_field(request.POST.get('dose_delivered_gy'), 'Delivered Dose (Gy)', min_val=0.0, max_val=25.0)
    fx_dwell, err_dw = parse_float_field(request.POST.get('total_dwell_time_seconds') or 0, 'Dwell Time (s)', min_val=0.0, max_val=7200.0)
    fx_d90, err_d90 = parse_float_field(request.POST.get('hrctv_d90_gy'), 'HR-CTV D90 (Gy)', min_val=0.0, max_val=30.0)
    fx_vol, err_vol = parse_float_field(request.POST.get('volume_hrctv_cc'), 'HR-CTV Volume (cc)', min_val=0.0, max_val=500.0)
    fx_b, err_b = parse_float_field(request.POST.get('bladder_dose_2cc_gy'), 'Bladder 2cc (Gy)', min_val=0.0, max_val=25.0)
    fx_r, err_r = parse_float_field(request.POST.get('rectum_dose_2cc_gy'), 'Rectum 2cc (Gy)', min_val=0.0, max_val=25.0)
    fx_s, err_s = parse_float_field(request.POST.get('sigmoid_dose_2cc_gy'), 'Sigmoid 2cc (Gy)', min_val=0.0, max_val=25.0)
    fx_pt_a, err_pta = parse_float_field(request.POST.get('point_a_dose_gy'), 'Point A Dose (Gy)', min_val=0.0, max_val=25.0)
    fx_trak, err_trak = parse_float_field(request.POST.get('trak_gy_m2'), 'TRAK (Gy·m²)', min_val=0.0, max_val=1.0)
    fx_errs = [e for e in (err_fd, err_dw, err_d90, err_vol, err_b, err_r, err_s, err_pta, err_trak) if e]
    if fx_errs:
        for e in fx_errs:
            messages.error(request, f"Validation Failed: {e}")
        return redirect('brachy_edit', mr_no=patient.mr_no, course_id=course.brachy_course_id)

    tracked_fx = [
        'fraction_date', 'dose_delivered_gy', 'total_dwell_time_seconds',
        'hrctv_d90_gy', 'volume_hrctv_cc', 'bladder_dose_2cc_gy',
        'rectum_dose_2cc_gy', 'sigmoid_dose_2cc_gy', 'point_a_dose_gy', 'trak_gy_m2',
    ]
    old_fx_snap = snapshot_fields(fraction, tracked_fx)

    fraction.fraction_date = f_date
    fraction.dose_delivered_gy = fx_dose if fx_dose is not None else 0.0
    fraction.prescribed_dose_gy = fraction.dose_delivered_gy
    fraction.total_dwell_time_seconds = fx_dwell if fx_dwell is not None else 0.0

    fraction.hrctv_d90_gy = fx_d90
    fraction.volume_hrctv_cc = fx_vol
    fraction.bladder_dose_2cc_gy = fx_b
    fraction.rectum_dose_2cc_gy = fx_r
    fraction.sigmoid_dose_2cc_gy = fx_s
    if hasattr(fraction, 'point_a_dose_gy'):
        fraction.point_a_dose_gy = fx_pt_a
    if hasattr(fraction, 'trak_gy_m2'):
        fraction.trak_gy_m2 = fx_trak
    fraction.fraction_notes = request.POST.get('fraction_notes', '')
    fraction.save()

    # Update course delivered fractions count
    course.total_fractions_delivered = BrachyFraction.objects.filter(brachy_session__brachy_course=course).count()
    if not course.brachy_start_date:
        course.brachy_start_date = f_date
    course.brachy_end_date = f_date
    course.save()

    log_field_changes(
        request.user,
        'tblBrachyFractions',
        f"Fraction#{fraction.brachy_fraction_id}",
        old_fx_snap,
        fraction,
        tracked_fx,
        action="UPDATE" if fraction_id else "INSERT",
        notes=f"Saved brachy application #{fraction.overall_fraction_number}: {fraction.dose_delivered_gy} Gy ({fraction.fraction_date})",
    )

    messages.success(request, f"Brachytherapy Application #{fraction.overall_fraction_number} ({fraction.dose_delivered_gy} Gy) saved.")
    return redirect('brachy_edit', mr_no=patient.mr_no, course_id=course.brachy_course_id)


@login_required
def ebrt_course_delete_view(request, mr_no, course_id):
    """Allows administrators to delete (soft-delete) an EBRT course."""
    if not can_delete_records(request.user):
        messages.error(request, "Permission denied: Record deletion privileges required to delete an EBRT course.")
        return redirect('radiotherapy_hub', mr_no=mr_no)

    if request.method != 'POST':
        return redirect('radiotherapy_hub', mr_no=mr_no)

    patient = get_object_or_404(Patient, mr_no=mr_no, soft_deleted=False)
    course = get_object_or_404(EBRTCourse, ebrt_course_id=course_id, patient=patient)
    if course.approval_locked:
        messages.error(request, "Cannot delete an approved, locked EBRT course. Unapprove first.")
        return redirect('radiotherapy_hub', mr_no=mr_no)
    seq = course.course_sequence
    course.soft_deleted = True
    course.save()

    AuditLog.objects.create(
        username=request.user.username,
        full_name=request.user.first_name,
        action="DELETE",
        table_affected="tblEBRTCourse",
        record_ref=f"EBRT#{course.ebrt_course_id}",
        notes=f"Deleted EBRT Course #{seq} for patient {patient.mr_no}"
    )

    messages.success(request, f"EBRT Course #{seq} deleted.")
    return redirect('radiotherapy_hub', mr_no=patient.mr_no)


@login_required
def brachy_course_delete_view(request, mr_no, course_id):
    """Allows administrators to delete (soft-delete) a Brachytherapy course."""
    if not can_delete_records(request.user):
        messages.error(request, "Permission denied: Record deletion privileges required to delete a Brachytherapy course.")
        return redirect('radiotherapy_hub', mr_no=mr_no)

    if request.method != 'POST':
        return redirect('radiotherapy_hub', mr_no=mr_no)

    patient = get_object_or_404(Patient, mr_no=mr_no, soft_deleted=False)
    course = get_object_or_404(BrachyCourse, brachy_course_id=course_id, patient=patient)
    if course.approval_locked:
        messages.error(request, "Cannot delete an approved, locked Brachytherapy course. Unapprove first.")
        return redirect('radiotherapy_hub', mr_no=mr_no)
    seq = course.course_sequence
    course.soft_deleted = True
    course.save()

    AuditLog.objects.create(
        username=request.user.username,
        full_name=request.user.first_name,
        action="DELETE",
        table_affected="tblBrachyCourse",
        record_ref=f"Brachy#{course.brachy_course_id}",
        notes=f"Deleted Brachytherapy Course #{seq} for patient {patient.mr_no}"
    )

    messages.success(request, f"Brachytherapy Course #{seq} deleted.")
    return redirect('radiotherapy_hub', mr_no=patient.mr_no)


@login_required
def brachy_application_delete_view(request, mr_no, course_id, session_id, fraction_id):
    """Deletes a brachy fraction."""
    if not (can_delete_records(request.user) or can_enter_dosimetry(request.user)):
        messages.error(request, "Permission denied: Privileges required to delete a Brachy fraction.")
        return redirect('brachy_edit', mr_no=mr_no, course_id=course_id)

    if request.method != 'POST':
        return redirect('brachy_edit', mr_no=mr_no, course_id=course_id)

    patient = get_object_or_404(Patient, mr_no=mr_no, soft_deleted=False)
    course = get_object_or_404(BrachyCourse, brachy_course_id=course_id, patient=patient)
    session = get_object_or_404(BrachySession, brachy_session_id=session_id, brachy_course=course)
    if course.approval_locked or session.approval_locked:
        messages.error(request, "Cannot delete fractions from an approved, locked Brachytherapy course/application.")
        return redirect('brachy_edit', mr_no=mr_no, course_id=course_id)
    fraction = get_object_or_404(BrachyFraction, brachy_fraction_id=fraction_id, brachy_session=session)

    f_num = fraction.overall_fraction_number
    fraction.delete()

    course.total_fractions_delivered = BrachyFraction.objects.filter(brachy_session__brachy_course=course).count()
    course.save()

    AuditLog.objects.create(
        username=request.user.username,
        full_name=request.user.first_name,
        action="DELETE",
        table_affected="tblBrachyFractions",
        record_ref=f"Fraction#{fraction_id}",
        notes=f"Deleted brachy fraction #{f_num} from Application #{session.session_number}"
    )

    messages.success(request, f"Brachy fraction #{f_num} deleted.")
    return redirect('brachy_edit', mr_no=patient.mr_no, course_id=course.brachy_course_id)


@login_required
def brachy_session_delete_view(request, mr_no, course_id, session_id):
    """Deletes an entire brachy application and its fractions."""
    if not can_delete_records(request.user):
        messages.error(request, "Permission denied: Record deletion privileges required to delete a Brachy application.")
        return redirect('brachy_edit', mr_no=mr_no, course_id=course_id)

    if request.method != 'POST':
        return redirect('brachy_edit', mr_no=mr_no, course_id=course_id)

    patient = get_object_or_404(Patient, mr_no=mr_no, soft_deleted=False)
    course = get_object_or_404(BrachyCourse, brachy_course_id=course_id, patient=patient)
    session = get_object_or_404(BrachySession, brachy_session_id=session_id, brachy_course=course)
    if course.approval_locked or session.approval_locked:
        messages.error(request, "Cannot delete an approved, locked Brachytherapy application.")
        return redirect('brachy_edit', mr_no=mr_no, course_id=course_id)

    s_num = session.session_number
    session.delete()

    course.total_fractions_delivered = BrachyFraction.objects.filter(brachy_session__brachy_course=course).count()
    course.save()

    AuditLog.objects.create(
        username=request.user.username,
        full_name=request.user.first_name,
        action="DELETE",
        table_affected="tblBrachySessions",
        record_ref=f"Session#{session_id}",
        notes=f"Deleted brachy application #{s_num}"
    )

    messages.success(request, f"Brachy application #{s_num} deleted.")
    return redirect('brachy_edit', mr_no=patient.mr_no, course_id=course.brachy_course_id)
