"""Shared radiobiological EQD2 dosimetry helpers for EBRT and Brachytherapy."""


def calculate_eqd2(dose, fractions, alpha_beta):
    """Return Linear-Quadratic EQD2 in Gy, or None when inputs are missing/invalid."""
    if dose is None or fractions is None or alpha_beta is None:
        return None
    try:
        dose_val = float(dose)
        fx_val = float(fractions)
        ab_val = float(alpha_beta)
    except (TypeError, ValueError):
        return None
    if fx_val <= 0 or ab_val <= 0 or (2.0 + ab_val) <= 0:
        return None
    d_per_fx = dose_val / fx_val
    return dose_val * ((d_per_fx + ab_val) / (2.0 + ab_val))


def compute_ebrt_course_eqd2(ebrt_course, ab_tumor=10.0, ab_bladder=3.0, ab_rectum=3.0, ab_sigmoid=3.0):
    """Compute separate EQD2 metrics for a single EBRT course."""
    if not ebrt_course or getattr(ebrt_course, 'soft_deleted', False):
        return {
            'course': ebrt_course,
            'has_dose': False,
            'total_dose_gy': None,
            'total_fractions': None,
            'dose_per_fraction_gy': None,
            'tumor_eqd2': None,
            'oar_eqd2': None,
            'bladder_eqd2': None,
            'rectum_eqd2': None,
            'sigmoid_eqd2': None,
        }

    dose = ebrt_course.total_dose_gy
    fx = ebrt_course.total_fractions
    if dose is None or not fx or fx <= 0:
        return {
            'course': ebrt_course,
            'has_dose': False,
            'total_dose_gy': dose,
            'total_fractions': fx,
            'dose_per_fraction_gy': None,
            'tumor_eqd2': None,
            'oar_eqd2': None,
            'bladder_eqd2': None,
            'rectum_eqd2': None,
            'sigmoid_eqd2': None,
        }

    t_eqd2 = calculate_eqd2(dose, fx, ab_tumor)
    oar_default = calculate_eqd2(dose, fx, 3.0)
    b_eqd2 = calculate_eqd2(dose, fx, ab_bladder)
    r_eqd2 = calculate_eqd2(dose, fx, ab_rectum)
    s_eqd2 = calculate_eqd2(dose, fx, ab_sigmoid)
    return {
        'course': ebrt_course,
        'has_dose': True,
        'total_dose_gy': float(dose),
        'total_fractions': int(fx),
        'dose_per_fraction_gy': round(float(dose) / float(fx), 2),
        'tumor_eqd2': round(t_eqd2, 1) if t_eqd2 is not None else None,
        'oar_eqd2': round(oar_default, 1) if oar_default is not None else None,
        'bladder_eqd2': round(b_eqd2, 1) if b_eqd2 is not None else None,
        'rectum_eqd2': round(r_eqd2, 1) if r_eqd2 is not None else None,
        'sigmoid_eqd2': round(s_eqd2, 1) if s_eqd2 is not None else None,
        '_raw': {
            'tumor': t_eqd2,
            'bladder': b_eqd2,
            'rectum': r_eqd2,
            'sigmoid': s_eqd2,
        },
    }


def _metric_status(recorded_fx, total_fx):
    if total_fx == 0:
        return 'none'
    if recorded_fx == 0:
        return 'missing'
    if recorded_fx < total_fx:
        return 'partial'
    return 'complete'


def compute_brachy_course_dosimetry(brachy_course):
    """
    Compute separate Brachytherapy EQD2 and (only when linked_ebrt_course is tagged)
    Combined Total EQD2 without inventing default doses or assuming unrecorded OARs are 0.
    """
    ab_tumor = (brachy_course.alpha_beta_tumor if brachy_course and brachy_course.alpha_beta_tumor else 10.0)
    ab_bladder = (brachy_course.alpha_beta_bladder if brachy_course and brachy_course.alpha_beta_bladder else 3.0)
    ab_rectum = (brachy_course.alpha_beta_rectum if brachy_course and brachy_course.alpha_beta_rectum else 3.0)
    ab_sigmoid = (brachy_course.alpha_beta_sigmoid if brachy_course and brachy_course.alpha_beta_sigmoid else 3.0)

    fx_count = 0
    sessions_count = 0
    phys_delivered = 0.0
    delivered_count = 0
    phys_hrctv = 0.0
    hrctv_count = 0
    phys_point_a = 0.0
    point_a_count = 0
    trak_total = 0.0
    trak_count = 0

    phys_bladder = 0.0
    phys_rectum = 0.0
    phys_sigmoid = 0.0

    target_eqd2_sum = 0.0
    bladder_eqd2_sum = 0.0
    rectum_eqd2_sum = 0.0
    sigmoid_eqd2_sum = 0.0

    target_recorded_fx = 0
    bladder_recorded_fx = 0
    rectum_recorded_fx = 0
    sigmoid_recorded_fx = 0
    target_used_delivered_fallback = False
    per_fraction = []

    if brachy_course and brachy_course.pk:
        sessions = brachy_course.sessions.all().prefetch_related('fractions').order_by('session_number')
        sessions_count = sessions.count()
        for sess in sessions:
            for fx in sess.fractions.all().order_by('fraction_number_in_session', 'overall_fraction_number'):
                fx_count += 1
                d_del = fx.dose_delivered_gy if fx.dose_delivered_gy is not None else fx.prescribed_dose_gy
                if d_del is not None:
                    phys_delivered += float(d_del)
                    delivered_count += 1

                if getattr(fx, 'point_a_dose_gy', None) is not None:
                    phys_point_a += float(fx.point_a_dose_gy)
                    point_a_count += 1

                if getattr(fx, 'trak_gy_m2', None) is not None:
                    trak_total += float(fx.trak_gy_m2)
                    trak_count += 1

                if fx.hrctv_d90_gy is not None:
                    phys_hrctv += float(fx.hrctv_d90_gy)
                    hrctv_count += 1
                    target_val = float(fx.hrctv_d90_gy)
                elif d_del is not None:
                    target_val = float(d_del)
                    target_used_delivered_fallback = True
                else:
                    target_val = None

                fx_t = calculate_eqd2(target_val, 1, ab_tumor) if target_val is not None else None
                if fx_t is not None:
                    target_eqd2_sum += fx_t
                    target_recorded_fx += 1

                b_2cc = fx.bladder_dose_2cc_gy
                fx_b = calculate_eqd2(b_2cc, 1, ab_bladder) if b_2cc is not None else None
                if fx_b is not None:
                    phys_bladder += float(b_2cc)
                    bladder_eqd2_sum += fx_b
                    bladder_recorded_fx += 1

                r_2cc = fx.rectum_dose_2cc_gy
                fx_r = calculate_eqd2(r_2cc, 1, ab_rectum) if r_2cc is not None else None
                if fx_r is not None:
                    phys_rectum += float(r_2cc)
                    rectum_eqd2_sum += fx_r
                    rectum_recorded_fx += 1

                s_2cc = fx.sigmoid_dose_2cc_gy
                fx_s = calculate_eqd2(s_2cc, 1, ab_sigmoid) if s_2cc is not None else None
                if fx_s is not None:
                    phys_sigmoid += float(s_2cc)
                    sigmoid_eqd2_sum += fx_s
                    sigmoid_recorded_fx += 1

                per_fraction.append({
                    'fraction_id': fx.brachy_fraction_id,
                    'session_id': sess.brachy_session_id,
                    'session_num': sess.session_number,
                    'overall_num': fx.overall_fraction_number,
                    'fraction_num_in_session': fx.fraction_number_in_session,
                    'fraction_date': fx.fraction_date,
                    'dose_delivered': fx.dose_delivered_gy,
                    'hrctv_d90': fx.hrctv_d90_gy,
                    'bladder_2cc': b_2cc,
                    'rectum_2cc': r_2cc,
                    'sigmoid_2cc': s_2cc,
                    'point_a_dose': getattr(fx, 'point_a_dose_gy', None),
                    'trak': getattr(fx, 'trak_gy_m2', None),
                    'tumor_eqd2': round(fx_t, 2) if fx_t is not None else None,
                    'bladder_eqd2': round(fx_b, 2) if fx_b is not None else None,
                    'rectum_eqd2': round(fx_r, 2) if fx_r is not None else None,
                    'sigmoid_eqd2': round(fx_s, 2) if fx_s is not None else None,
                })

    missing_target_fx = fx_count - target_recorded_fx
    missing_bladder_fx = fx_count - bladder_recorded_fx
    missing_rectum_fx = fx_count - rectum_recorded_fx
    missing_sigmoid_fx = fx_count - sigmoid_recorded_fx

    warnings = []
    if fx_count > 0:
        if missing_target_fx > 0:
            warnings.append(f"Target dose missing in {missing_target_fx}/{fx_count} fx")
        if missing_bladder_fx > 0:
            warnings.append(f"Bladder 2cc missing in {missing_bladder_fx}/{fx_count} fx")
        if missing_rectum_fx > 0:
            warnings.append(f"Rectum 2cc missing in {missing_rectum_fx}/{fx_count} fx")
        if missing_sigmoid_fx > 0:
            warnings.append(f"Sigmoid 2cc missing in {missing_sigmoid_fx}/{fx_count} fx")

    brachy_tumor_raw = target_eqd2_sum if target_recorded_fx > 0 else None
    brachy_bladder_raw = bladder_eqd2_sum if bladder_recorded_fx > 0 else None
    brachy_rectum_raw = rectum_eqd2_sum if rectum_recorded_fx > 0 else None
    brachy_sigmoid_raw = sigmoid_eqd2_sum if sigmoid_recorded_fx > 0 else None

    linked_ebrt = None
    if brachy_course and brachy_course.linked_ebrt_course and not brachy_course.linked_ebrt_course.soft_deleted:
        linked_ebrt = brachy_course.linked_ebrt_course

    ebrt_metrics = compute_ebrt_course_eqd2(
        linked_ebrt,
        ab_tumor=ab_tumor,
        ab_bladder=ab_bladder,
        ab_rectum=ab_rectum,
        ab_sigmoid=ab_sigmoid,
    )
    is_linked = bool(linked_ebrt and ebrt_metrics['has_dose'])

    combined_tumor_eqd2 = None
    combined_bladder_eqd2 = None
    combined_rectum_eqd2 = None
    combined_sigmoid_eqd2 = None
    if is_linked:
        raw_eb = ebrt_metrics['_raw']
        if brachy_tumor_raw is not None and raw_eb['tumor'] is not None:
            combined_tumor_eqd2 = round(raw_eb['tumor'] + brachy_tumor_raw, 1)
        if brachy_bladder_raw is not None and raw_eb['bladder'] is not None:
            combined_bladder_eqd2 = round(raw_eb['bladder'] + brachy_bladder_raw, 1)
        if brachy_rectum_raw is not None and raw_eb['rectum'] is not None:
            combined_rectum_eqd2 = round(raw_eb['rectum'] + brachy_rectum_raw, 1)
        if brachy_sigmoid_raw is not None and raw_eb['sigmoid'] is not None:
            combined_sigmoid_eqd2 = round(raw_eb['sigmoid'] + brachy_sigmoid_raw, 1)

    return {
        'course': brachy_course,
        'sessions_count': sessions_count,
        'fx_count': fx_count,
        'per_fraction': per_fraction,
        'physical_delivered_total': round(phys_delivered, 1) if delivered_count > 0 else None,
        'physical_hrctv_d90_total': round(phys_hrctv, 1) if hrctv_count > 0 else None,
        'physical_point_a_total': round(phys_point_a, 1) if point_a_count > 0 else None,
        'trak_total': round(trak_total, 4) if trak_count > 0 else None,
        'physical_bladder_2cc_total': round(phys_bladder, 1) if bladder_recorded_fx > 0 else None,
        'physical_rectum_2cc_total': round(phys_rectum, 1) if rectum_recorded_fx > 0 else None,
        'physical_sigmoid_2cc_total': round(phys_sigmoid, 1) if sigmoid_recorded_fx > 0 else None,
        'brachy_tumor_eqd2': round(brachy_tumor_raw, 1) if brachy_tumor_raw is not None else None,
        'brachy_bladder_eqd2': round(brachy_bladder_raw, 1) if brachy_bladder_raw is not None else None,
        'brachy_rectum_eqd2': round(brachy_rectum_raw, 1) if brachy_rectum_raw is not None else None,
        'brachy_sigmoid_eqd2': round(brachy_sigmoid_raw, 1) if brachy_sigmoid_raw is not None else None,
        'target_status': _metric_status(target_recorded_fx, fx_count),
        'bladder_status': _metric_status(bladder_recorded_fx, fx_count),
        'rectum_status': _metric_status(rectum_recorded_fx, fx_count),
        'sigmoid_status': _metric_status(sigmoid_recorded_fx, fx_count),
        'missing_target_fx': missing_target_fx,
        'missing_bladder_fx': missing_bladder_fx,
        'missing_rectum_fx': missing_rectum_fx,
        'missing_sigmoid_fx': missing_sigmoid_fx,
        'has_missing_oar': bool(fx_count > 0 and (missing_bladder_fx > 0 or missing_rectum_fx > 0 or missing_sigmoid_fx > 0)),
        'oar_warnings': warnings,
        'target_used_delivered_fallback': target_used_delivered_fallback,
        'linked_ebrt': linked_ebrt,
        'is_linked': is_linked,
        'ebrt_dose': ebrt_metrics['total_dose_gy'],
        'ebrt_fx': ebrt_metrics['total_fractions'],
        'ebrt_dpf': ebrt_metrics['dose_per_fraction_gy'],
        'ebrt_tumor_eqd2': ebrt_metrics['tumor_eqd2'],
        'ebrt_bladder_eqd2': ebrt_metrics['bladder_eqd2'],
        'ebrt_rectum_eqd2': ebrt_metrics['rectum_eqd2'],
        'ebrt_sigmoid_eqd2': ebrt_metrics['sigmoid_eqd2'],
        'combined_tumor_eqd2': combined_tumor_eqd2,
        'combined_bladder_eqd2': combined_bladder_eqd2,
        'combined_rectum_eqd2': combined_rectum_eqd2,
        'combined_sigmoid_eqd2': combined_sigmoid_eqd2,
        'oar_complete': bool(fx_count > 0 and missing_bladder_fx == 0 and missing_rectum_fx == 0 and missing_sigmoid_fx == 0),
    }


def compute_patient_radiotherapy_summary(ebrt_courses, brachy_courses):
    """Return structured separate EBRT, separate Brachy, and tagged Combined EQD2 lists."""
    ebrt_list = list(ebrt_courses)
    brachy_list = list(brachy_courses)
    ebrt_eqd2_list = [compute_ebrt_course_eqd2(eb) for eb in ebrt_list]
    brachy_eqd2_list = [compute_brachy_course_dosimetry(br) for br in brachy_list]
    combined_eqd2_list = [b for b in brachy_eqd2_list if b['is_linked']]
    return {
        'ebrt_eqd2_list': ebrt_eqd2_list,
        'brachy_eqd2_list': brachy_eqd2_list,
        'combined_eqd2_list': combined_eqd2_list,
    }
