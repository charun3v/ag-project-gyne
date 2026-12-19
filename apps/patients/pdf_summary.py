import io
import hashlib
from datetime import date, datetime, timedelta
from django.http import HttpResponse
from django.shortcuts import get_object_or_404

# Python 3.8 / OpenSSL hashlib compatibility shim for ReportLab 4.x
try:
    hashlib.md5(usedforsecurity=False)
except TypeError:
    _orig_md5 = hashlib.md5
    def _compat_md5(*args, **kwargs):
        kwargs.pop('usedforsecurity', None)
        return _orig_md5(*args, **kwargs)
    hashlib.md5 = _compat_md5

try:
    import reportlab.pdfbase.pdfdoc as _pdfdoc
    _pdfdoc.md5 = hashlib.md5
except Exception:
    pass

from reportlab.lib.pagesizes import A4
from reportlab.lib import colors
from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
from reportlab.platypus import (
    BaseDocTemplate, Frame, NextPageTemplate, PageTemplate, Paragraph, Spacer, Table, TableStyle, PageBreak, KeepTogether, HRFlowable
)
from reportlab.pdfgen import canvas

from patients.models import Patient

class NumberedCanvas(canvas.Canvas):
    """
    Two-pass canvas to dynamically compute and print total page count 'Page X of Y'
    along with running header on subsequent pages and confidentiality footer.
    """
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._saved_page_states = []

    def showPage(self):
        self._saved_page_states.append(dict(self.__dict__))
        self._startPage()

    def save(self):
        num_pages = len(self._saved_page_states)
        for state in self._saved_page_states:
            self.__dict__.update(state)
            self.draw_page_decorations(num_pages)
            super().showPage()
        super().save()

    def draw_page_decorations(self, page_count):
        self.saveState()
        self.setFont("Helvetica-Bold", 8)
        self.setFillColor(colors.HexColor("#003366"))

        # Running header on page 2 and beyond (patient details header card on every subsequent page)
        if self._pageNumber > 1:
            self.setFont("Helvetica-Bold", 7.5)
            self.setFillColor(colors.HexColor("#003366"))
            self.drawString(28, 822, "RADIATION ONCOLOGY  |  KIDWAI MEMORIAL INSTITUTE OF ONCOLOGY")
            self.setFont("Helvetica", 7.5)
            self.setFillColor(colors.HexColor("#555555"))
            self.drawRightString(567, 822, "Gynaecological Oncology — Clinical Summary")

            # Boxed Patient Details Banner (x=28..567, y=786..817)
            self.setFillColor(colors.HexColor("#f0f4f8"))
            self.setStrokeColor(colors.HexColor("#b0c4de"))
            self.setLineWidth(0.75)
            self.rect(28, 786, 539, 31, stroke=1, fill=1)

            mr_no = getattr(self, '_patient_mr', '')
            pt_name = getattr(self, '_patient_name', '')
            age_sex = getattr(self, '_patient_age_sex', '')
            consultant = getattr(self, '_patient_consultant', '')
            diag_short = getattr(self, '_patient_diag', '')
            stage_short = getattr(self, '_patient_stage', '')
            phone = getattr(self, '_patient_phone', '')

            line1_left = f"Patient: {pt_name}"
            if age_sex:
                line1_left += f"   |   Age/Sex: {age_sex}"
            if consultant:
                line1_left += f"   |   Consultant: {consultant}"

            self.setFont("Helvetica-Bold", 8)
            self.setFillColor(colors.HexColor("#111111"))
            self.drawString(34, 806, line1_left[:92])
            if mr_no:
                self.setFont("Helvetica-Bold", 8.5)
                self.setFillColor(colors.HexColor("#cc0000"))
                self.drawRightString(561, 806, f"MR No: {mr_no}")

            max_diag = 56
            diag_disp = (diag_short[:max_diag - 3] + "...") if len(diag_short) > max_diag else diag_short
            line2_left = f"Diagnosis: {diag_disp}"
            if stage_short:
                line2_left += f"   |   Stage: {stage_short}"

            self.setFont("Helvetica", 7.5)
            self.setFillColor(colors.HexColor("#222222"))
            self.drawString(34, 793, line2_left[:96])
            if phone:
                self.drawRightString(561, 793, f"Ph: {phone}")

        # Running footer on every page
        self.setStrokeColor(colors.HexColor("#d0d0d0"))
        self.setLineWidth(0.5)
        self.line(28, 30, 567, 30)

        gen_time = datetime.now().strftime("%d-%b-%Y %H:%M")
        self.setFont("Helvetica", 7.5)
        self.setFillColor(colors.HexColor("#555555"))
        self.drawString(28, 20, f"Kidwai Memorial Institute of Oncology — Radiation Oncology | Confidential Medical Record | Generated: {gen_time}")
        self.drawRightString(567, 20, f"Page {self._pageNumber} of {page_count}")
        self.restoreState()


def _format_encounter_summary_fields(enc):
    """Extracts formatted parametrium, tumour dimensions, and separated organ invasion strings."""
    para_s = "Absent"
    if enc.parametrial_invasion or enc.para_left or enc.para_right:
        sides = []
        if enc.para_left:
            sides.append(f"Left ({enc.para_extent_left_cm or '—'} cm)" if enc.para_extent_left_cm else "Left")
        if enc.para_right:
            sides.append(f"Right ({enc.para_extent_right_cm or '—'} cm)" if enc.para_extent_right_cm else "Right")
        para_s = f"Present: {', '.join(sides)}" if sides else "Present"

    dims = [f"{d} cm" for d in [enc.tumour_size_cm, enc.tumour_size_2_cm, getattr(enc, 'tumour_size_3_cm', None)] if d is not None]
    t_dim = " × ".join(dims) if dims else "—"

    rect_s = "Inv" if enc.rectal_invasion else "Clear"
    vag_s = enc.vaginal_invasion_display
    blad_s = "Inv" if enc.bladder_invasion else "Clear"
    org_inv = f"Rectal: {rect_s}; Vaginal: {vag_s}; Bladder: {blad_s}"
    return para_s, t_dim, org_inv


def _format_prebrachy_compact(enc):
    """Formats Pre-Brachy clinical findings concisely without SVG zone names."""
    dims = [f"{d:g}" for d in [enc.tumour_size_cm, enc.tumour_size_2_cm, getattr(enc, 'tumour_size_3_cm', None)] if d is not None]
    tumor_str = f"tumour {' × '.join(dims)} cm" if dims else "tumour size not recorded"

    para_parts = []
    if enc.parametrial_invasion or enc.para_left or enc.para_right:
        if enc.para_left:
            para_parts.append(f"para left {enc.para_extent_left_cm:g} cm" if enc.para_extent_left_cm is not None else "para left")
        if enc.para_right:
            para_parts.append(f"para right {enc.para_extent_right_cm:g} cm" if enc.para_extent_right_cm is not None else "para right")
        if not para_parts:
            para_parts.append("para involved")
    else:
        para_parts.append("no para")

    rect_str = "rectal involvement" if enc.rectal_invasion else "no rectal"
    if enc.vaginal_invasion:
        vag_extra = []
        if enc.vaginal_extent:
            vag_extra.append(enc.vaginal_extent)
        if enc.vaginal_distal_introitus_cm is not None:
            vag_extra.append(f"{enc.vaginal_distal_introitus_cm:g} cm from introitus")
        vag_str = f"vaginal involvement ({', '.join(vag_extra)})" if vag_extra else "vaginal involvement"
    else:
        vag_str = "no vaginal"
    blad_str = "bladder involvement" if enc.bladder_invasion else "no bladder involvement"

    if enc.tandem_length_cm is not None:
        if enc.tandem_length_cm == 0:
            sound_str = "tandem could not be sounded"
        else:
            sound_str = f"tandem sounded {enc.tandem_length_cm:g} cm"
    elif enc.tandem_sounded:
        sound_str = "tandem sounded"
    else:
        sound_str = "tandem sounding not recorded"

    return f"{tumor_str}, {', '.join(para_parts)}, {rect_str}, {vag_str}, {blad_str}, {sound_str}"


def _partition_prebrachy_investigations(patient, preb_enc, ebrt_courses, brachy_courses):
    """Identifies imaging and echocardiogram studies performed in the Pre-Brachytherapy window."""
    ebrt_first = ebrt_courses.first() if ebrt_courses.exists() else None
    ebrt_start = ebrt_first.ebrt_start_date if ebrt_first else None
    ebrt_end = ebrt_first.ebrt_end_date if ebrt_first else None

    last_brachy_date = None
    for bc in brachy_courses:
        for s in bc.sessions.all():
            if s.session_date and (not last_brachy_date or s.session_date > last_brachy_date):
                last_brachy_date = s.session_date
            for f in s.fractions.all():
                if f.fraction_date and (not last_brachy_date or f.fraction_date > last_brachy_date):
                    last_brachy_date = f.fraction_date
        if not last_brachy_date and bc.brachy_end_date:
            last_brachy_date = bc.brachy_end_date

    def _in_prebrachy_window(d):
        if not d:
            return False
        if preb_enc and preb_enc.encounter_date and abs((d - preb_enc.encounter_date).days) <= 21:
            return True
        if ebrt_end and (ebrt_end - timedelta(days=10)) <= d <= (last_brachy_date or (ebrt_end + timedelta(days=21))):
            return True
        if ebrt_start and not ebrt_end and d >= (ebrt_start + timedelta(days=14)) and (not last_brachy_date or d <= last_brachy_date):
            return True
        return False

    preb_imgs = [
        im for im in patient.imaging_studies.filter(soft_deleted=False).order_by('-imaging_date')
        if _in_prebrachy_window(im.imaging_date)
    ]
    preb_echos = [
        ec for ec in patient.echo_studies.filter(soft_deleted=False).order_by('-echo_date')
        if _in_prebrachy_window(ec.echo_date)
    ]
    return preb_imgs, preb_echos


def _extract_imaging_details(img):
    """Extracts structured imaging details and impression matching original MS Access layout."""
    details_parts = []
    p_det = getattr(img, 'pelvis_detail', None)
    if p_det:
        if p_det.tumour_dimension_1_cm:
            dims = [str(d) for d in [p_det.tumour_dimension_1_cm, p_det.tumour_dimension_2_cm, p_det.tumour_dimension_3_cm] if d is not None]
            details_parts.append(f"Tumour size: {' x '.join(dims)} cm")

        inv_organs = []
        if p_det.cervix_involved: inv_organs.append('Cervix')
        if p_det.uterine_corpus_involved: inv_organs.append('Uterine Corpus')
        if p_det.vaginal_involvement: inv_organs.append(f"Vagina ({p_det.vaginal_extent})" if p_det.vaginal_extent else 'Vagina')
        if inv_organs:
            details_parts.append(f"Involving: {', '.join(inv_organs)}")

        if p_det.parametrium_involved or p_det.para_left_involved or p_det.para_right_involved:
            if p_det.para_left_involved:
                details_parts.append(f"Left parametrium involved: {p_det.para_left_extent_cm or '—'} cm")
            if p_det.para_right_involved:
                details_parts.append(f"Right parametrium involved: {p_det.para_right_extent_cm or '—'} cm")

        nodes = []
        for n in p_det.nodal_stations.all():
            side_str = f"{n.side} " if n.side else ""
            station_str = str(n.nodal_station)
            parts = []
            if n.number_involved is not None: parts.append(f"{n.number_involved}")
            if n.largest_size_mm is not None: parts.append(f"largest {n.largest_size_mm} mm")
            nodes.append(f"{side_str}{station_str} nodes: {', '.join(parts)}" if parts else f"{side_str}{station_str} nodes")
        if nodes:
            details_parts.append('; '.join(nodes))

    if not details_parts and img.details:
        details_parts.append(img.details.strip())
    if getattr(img, 'imaging_findings', None) and img.imaging_findings.strip():
        details_parts.append(f"Findings: {img.imaging_findings.strip()}")

    details_str = '; '.join(details_parts) if details_parts else 'Not recorded'
    impression_str = img.impression.strip() if img.impression else (p_det.radiologist_impression.strip() if (p_det and p_det.radiologist_impression) else 'Not recorded')

    return details_str, impression_str


def build_patient_summary_pdf(patient):
    """
    Builds and returns an A4 PDF BytesIO stream for the given Patient instance.
    Adheres strictly to user clinical summary requirements:
    Header: Patient name, age, sex, MR No, diagnosis, staging.
    Below Header:
      1. Presenting complaints & clinical history
      2. Pathology details
      3. Molecular / cytogenetic details
      4. Imaging details (with dates)
      5. Treatment details:
         - NACT: given (yes/no), start/end dates, drug agents & doses
         - EBRT: total dose, fractions, start/end dates, planning dates, concurrent chemo
         - Brachy: dose & date for each fraction (Fraction 1, 2, ...), applicator, source
         - Adjuvant Chemo: start/end dates, cycles, agents
      6. Follow-up details (including follow-up imaging)
    (Blood investigations excluded per specification).
    """
    buffer = io.BytesIO()

    # A4 Dimensions: 595.27 x 841.89 pt. 28pt margins give 539.27pt printable width.
    doc = BaseDocTemplate(
        buffer,
        pagesize=A4,
        leftMargin=28,
        rightMargin=28,
        topMargin=28,
        bottomMargin=36,
    )
    frame_first = Frame(doc.leftMargin, doc.bottomMargin, doc.width, A4[1] - 28 - 36, id='first')
    frame_later = Frame(doc.leftMargin, doc.bottomMargin, doc.width, A4[1] - 62 - 36, id='later')
    doc.addPageTemplates([
        PageTemplate(id='First', frames=[frame_first], pagesize=A4),
        PageTemplate(id='Later', frames=[frame_later], pagesize=A4),
    ])

    styles = getSampleStyleSheet()

    # Custom typography styles
    title_style = ParagraphStyle(
        'DocTitle',
        parent=styles['Normal'],
        fontName='Helvetica-Bold',
        fontSize=13,
        leading=15,
        textColor=colors.HexColor("#003366")
    )
    subtitle_style = ParagraphStyle(
        'DocSubtitle',
        parent=styles['Normal'],
        fontName='Helvetica',
        fontSize=8.5,
        leading=11,
        textColor=colors.HexColor("#444444")
    )
    sec_header_style = ParagraphStyle(
        'SecHeader',
        parent=styles['Normal'],
        fontName='Helvetica-Bold',
        fontSize=9.5,
        leading=12,
        textColor=colors.HexColor("#003366"),
        spaceBefore=8,
        spaceAfter=3,
        keepWithNext=True
    )
    body_style = ParagraphStyle(
        'ReportBody',
        parent=styles['Normal'],
        fontName='Helvetica',
        fontSize=8,
        leading=10.5,
        textColor=colors.HexColor("#222222")
    )
    table_header_style = ParagraphStyle(
        'THeader',
        parent=styles['Normal'],
        fontName='Helvetica-Bold',
        fontSize=7.5,
        leading=9.5,
        textColor=colors.HexColor("#003366")
    )
    table_cell_style = ParagraphStyle(
        'TCell',
        parent=styles['Normal'],
        fontName='Helvetica',
        fontSize=7.5,
        leading=9.5,
        textColor=colors.HexColor("#222222")
    )
    table_cell_bold = ParagraphStyle(
        'TCellBold',
        parent=styles['Normal'],
        fontName='Helvetica-Bold',
        fontSize=7.5,
        leading=9.5,
        textColor=colors.HexColor("#111111")
    )

    story = [NextPageTemplate('Later')]

    # ---------------------------------------------------------
    # 0. HEADER BANNER: Hospital / System & Title
    # ---------------------------------------------------------
    title_dept = ParagraphStyle(
        'TitleDept',
        parent=styles['Normal'],
        fontName='Helvetica-Bold',
        fontSize=15,
        leading=18,
        textColor=colors.HexColor('#003366'),
        spaceAfter=1
    )
    title_inst = ParagraphStyle(
        'TitleInst',
        parent=styles['Normal'],
        fontName='Helvetica-Bold',
        fontSize=10.5,
        leading=13,
        textColor=colors.HexColor('#1a365d'),
        spaceAfter=2
    )
    title_doc = ParagraphStyle(
        'TitleDoc',
        parent=styles['Normal'],
        fontName='Helvetica',
        fontSize=8.5,
        leading=11,
        textColor=colors.HexColor('#555555')
    )

    header_data = [
        [
            Paragraph("<b>Radiation Oncology</b>", title_dept),
            Paragraph(f"<b>MR No: {patient.mr_no}</b>", ParagraphStyle('MRStyle', fontName='Helvetica-Bold', fontSize=12, leading=14, textColor=colors.HexColor("#cc0000"), alignment=2))
        ],
        [
            Paragraph("<b>Kidwai Memorial Institute of Oncology</b>", title_inst),
            Paragraph(f"Report Date: {date.today().strftime('%d-%b-%Y')}", ParagraphStyle('SubRDate', fontName='Helvetica', fontSize=8, leading=10, textColor=colors.HexColor("#555555"), alignment=2))
        ],
        [
            Paragraph("Gynaecological Oncology — Comprehensive Multidisciplinary Clinical Summary", title_doc),
            Paragraph(f"Reg Date: {patient.date_of_registration.strftime('%d-%b-%Y') if patient.date_of_registration else '—'}", ParagraphStyle('SubR', fontName='Helvetica', fontSize=8, leading=10, textColor=colors.HexColor("#666666"), alignment=2))
        ]
    ]
    t_top = Table(header_data, colWidths=[370, 169])
    t_top.setStyle(TableStyle([
        ('VALIGN', (0, 0), (-1, -1), 'TOP'),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 1),
        ('TOPPADDING', (0, 0), (-1, -1), 0),
        ('LEFTPADDING', (0, 0), (-1, -1), 0),
        ('RIGHTPADDING', (0, 0), (-1, -1), 0),
    ]))
    story.append(t_top)
    story.append(HRFlowable(width="100%", thickness=1.5, color=colors.HexColor("#003366"), spaceBefore=3, spaceAfter=5))

    # ---------------------------------------------------------
    # 1. PATIENT DEMOGRAPHICS & DIAGNOSIS / STAGING HEADER CARD
    # ---------------------------------------------------------
    all_diags = list(patient.diagnoses.filter(soft_deleted=False).order_by('-is_current', 'diagnosis_sequence', '-date_of_diagnosis'))
    curr_diag = all_diags[0] if all_diags else None
    primary_site_str = str(curr_diag.primary_site) if (curr_diag and curr_diag.primary_site) else "Gynaecological Oncology"
    histology_str = str(curr_diag.histology) if (curr_diag and curr_diag.histology) else (curr_diag.histology_other if curr_diag else "—")
    grade_str = str(curr_diag.grade) if (curr_diag and curr_diag.grade) else "—"
    stage_str = curr_diag.stage_text if (curr_diag and curr_diag.stage_text) else "Not formally staged"
    tnm_str = f"T: {curr_diag.t_status or '—'}  N: {curr_diag.n_status or '—'}  M: {curr_diag.m_status or '—'}" if curr_diag else "—"
    diag_date_str = curr_diag.date_of_diagnosis.strftime('%d-%b-%Y') if (curr_diag and curr_diag.date_of_diagnosis) else "—"
    full_diag_display = curr_diag.diagnosis_description if (curr_diag and curr_diag.diagnosis_description) else f"{primary_site_str} ({histology_str})"

    demo_card_data = [
        [
            Paragraph("<strong>Patient Name:</strong>", table_cell_bold),
            Paragraph(patient.pt_name, table_cell_style),
            Paragraph("<strong>Age / Sex:</strong>", table_cell_bold),
            Paragraph(f"{patient.age or '—'} yrs / {patient.sex}", table_cell_style),
            Paragraph("<strong>Primary Consultant:</strong>", table_cell_bold),
            Paragraph(str(patient.primary_consultant) if patient.primary_consultant else "Unassigned", table_cell_style),
        ],
        [
            Paragraph("<strong>Primary Diagnosis:</strong>", table_cell_bold),
            Paragraph(full_diag_display, table_cell_style),
            Paragraph("<strong>FIGO Stage:</strong>", table_cell_bold),
            Paragraph(f"<strong>{stage_str}</strong>", ParagraphStyle('StageBadge', fontName='Helvetica-Bold', fontSize=7.5, leading=9.5, textColor=colors.HexColor("#003366"))),
            Paragraph("<strong>Date of Diagnosis:</strong>", table_cell_bold),
            Paragraph(diag_date_str, table_cell_style),
        ],
        [
            Paragraph("<strong>Tumour Grade:</strong>", table_cell_bold),
            Paragraph(grade_str, table_cell_style),
            Paragraph("<strong>TNM Stage:</strong>", table_cell_bold),
            Paragraph(tnm_str, table_cell_style),
            Paragraph("<strong>Contact Phone:</strong>", table_cell_bold),
            Paragraph(f"{patient.phone}{' / ' + patient.phone_alternate if patient.phone_alternate else ''}", table_cell_style),
        ]
    ]

    t_demo = Table(demo_card_data, colWidths=[82, 174, 54, 65, 84, 80])
    t_demo.setStyle(TableStyle([
        ('BACKGROUND', (0, 0), (-1, -1), colors.HexColor("#f0f4f8")),
        ('BOX', (0, 0), (-1, -1), 1, colors.HexColor("#b0c4de")),
        ('INNERGRID', (0, 0), (-1, -1), 0.5, colors.HexColor("#d8e2ec")),
        ('TOPPADDING', (0, 0), (-1, -1), 3),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 3),
        ('LEFTPADDING', (0, 0), (-1, -1), 4),
        ('RIGHTPADDING', (0, 0), (-1, -1), 4),
        ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
    ]))
    story.append(t_demo)
    story.append(Spacer(1, 4))

    # Multi-diagnosis table if patient has multiple diagnoses
    if len(all_diags) > 1:
        story.append(Paragraph("<b>ALL RECORDED ONCOLOGIC DIAGNOSES (" + str(len(all_diags)) + ")</b>", ParagraphStyle('SubDiagHdr', fontName='Helvetica-Bold', fontSize=8, textColor=colors.HexColor("#003366"), spaceBefore=2, spaceAfter=2)))
        diag_rows = [[
            Paragraph("<b>#</b>", table_cell_bold),
            Paragraph("<b>Status</b>", table_cell_bold),
            Paragraph("<b>Site</b>", table_cell_bold),
            Paragraph("<b>Full Diagnosis</b>", table_cell_bold),
            Paragraph("<b>Histology</b>", table_cell_bold),
            Paragraph("<b>Grade</b>", table_cell_bold),
            Paragraph("<b>Stage</b>", table_cell_bold),
            Paragraph("<b>Date</b>", table_cell_bold),
        ]]
        for idx, d in enumerate(all_diags, 1):
            diag_rows.append([
                Paragraph(str(idx), table_cell_style),
                Paragraph("⭐ Primary" if d.is_current else f"Secondary #{d.diagnosis_sequence}", table_cell_style),
                Paragraph(str(d.primary_site) if d.primary_site else "—", table_cell_style),
                Paragraph(d.diagnosis_description or "—", table_cell_style),
                Paragraph(str(d.histology or d.histology_other or "—"), table_cell_style),
                Paragraph(str(d.grade) if d.grade else "—", table_cell_style),
                Paragraph(f"Stage {d.stage_text}" if d.stage_text else "—", table_cell_style),
                Paragraph(d.date_of_diagnosis.strftime('%d-%b-%Y') if d.date_of_diagnosis else "—", table_cell_style),
            ])
        t_all_diags = Table(diag_rows, colWidths=[18, 62, 65, 145, 95, 60, 45, 49])
        t_all_diags.setStyle(TableStyle([
            ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor("#e8eef4")),
            ('BOX', (0, 0), (-1, -1), 0.5, colors.HexColor("#b0c4de")),
            ('INNERGRID', (0, 0), (-1, -1), 0.5, colors.HexColor("#d8e2ec")),
            ('TOPPADDING', (0, 0), (-1, -1), 2),
            ('BOTTOMPADDING', (0, 0), (-1, -1), 2),
            ('LEFTPADDING', (0, 0), (-1, -1), 3),
            ('RIGHTPADDING', (0, 0), (-1, -1), 3),
        ]))
        story.append(t_all_diags)
        story.append(Spacer(1, 4))

    # ---------------------------------------------------------
    # 2. PRESENTING COMPLAINTS & CLINICAL HISTORY
    # ---------------------------------------------------------
    story.append(Paragraph("1. PRESENTING COMPLAINTS & CLINICAL HISTORY", sec_header_style))
    hist = patient.histories.filter(soft_deleted=False).order_by('-snapshot_date').first()
    
    complaints = []
    if hist:
        if hist.bleeding_pv: complaints.append("Bleeding P/V")
        if hist.water_discharge_pv: complaints.append("Watery discharge P/V")
        if hist.dyspareunia: complaints.append("Dyspareunia")
        if hist.loin_pain: complaints.append("Loin / flank pain")
    
    complaints_str = ", ".join(complaints) if complaints else "No specific cardinal symptoms logged"
    hpi_str = hist.hpi if (hist and hist.hpi) else "Not documented"
    
    comorbs = []
    if hist:
        if hist.hypertension: comorbs.append("Hypertension")
        if hist.diabetic: comorbs.append("Diabetes Mellitus")
        if hist.hypothyroidism: comorbs.append("Hypothyroidism")
        if hist.seizures: comorbs.append("Seizure Disorder")
        if hist.comorbidity_others and hist.comorbidity_notes: comorbs.append(hist.comorbidity_notes)
    comorbs_str = ", ".join(comorbs) if comorbs else "None reported"

    prior_surg = hist.previous_surgery_details if (hist and hist.previous_surgery and hist.previous_surgery_details) else ("Prior surgery logged" if (hist and hist.previous_surgery) else "None")
    prior_rt = hist.prior_radiation_details if (hist and hist.prior_radiation and hist.prior_radiation_details) else ("Prior radiotherapy reported" if (hist and hist.prior_radiation) else "None")
    lmp_str = hist.lmp_date.strftime('%d-%b-%Y') if (hist and hist.lmp_date) else "Not recorded"
    obs_str = hist.obstetric_formula if (hist and hist.obstetric_formula) else "Not recorded"

    history_table_data = [
        [
            Paragraph("<strong>Presenting Complaints:</strong>", table_cell_bold),
            Paragraph(complaints_str, table_cell_style),
            Paragraph("<strong>Comorbidities:</strong>", table_cell_bold),
            Paragraph(comorbs_str, table_cell_style),
        ],
        [
            Paragraph("<strong>History of Illness:</strong>", table_cell_bold),
            Paragraph(hpi_str, table_cell_style),
            Paragraph("<strong>Prior Surgeries / RT:</strong>", table_cell_bold),
            Paragraph(f"Surgery: {prior_surg}; RT: {prior_rt}", table_cell_style),
        ],
        [
            Paragraph("<strong>Last Menstrual Period (LMP):</strong>", table_cell_bold),
            Paragraph(lmp_str, table_cell_style),
            Paragraph("<strong>Obstetric (G P L A):</strong>", table_cell_bold),
            Paragraph(obs_str, table_cell_style),
        ],
    ]
    t_hist = Table(history_table_data, colWidths=[105, 175, 100, 159])
    t_hist.setStyle(TableStyle([
        ('BOX', (0, 0), (-1, -1), 0.5, colors.HexColor("#c0c8d0")),
        ('INNERGRID', (0, 0), (-1, -1), 0.5, colors.HexColor("#e0e6ed")),
        ('BACKGROUND', (0, 0), (0, -1), colors.HexColor("#f8f9fa")),
        ('BACKGROUND', (2, 0), (2, -1), colors.HexColor("#f8f9fa")),
        ('TOPPADDING', (0, 0), (-1, -1), 2.5),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 2.5),
        ('VALIGN', (0, 0), (-1, -1), 'TOP'),
    ]))
    story.append(t_hist)
    story.append(Spacer(1, 4))

    # Baseline Clinical Pelvic Examination Findings (explicitly prioritize Baseline over later encounters)
    all_encs = list(
        patient.encounters.filter(soft_deleted=False, brachy_session__isnull=True)
        .select_related('encounter_type', 'ecog')
        .order_by('encounter_date', 'clinical_id')
    )
    base_enc = next(
        (e for e in all_encs if e.encounter_type and 'baseline' in e.encounter_type.encounter_type_name.lower()),
        all_encs[0] if all_encs else None
    )
    preb_enc = next(
        (e for e in all_encs if e.encounter_type and 'pre-brachy' in e.encounter_type.encounter_type_name.lower()),
        None
    )

    if base_enc:
        para_s, t_dim, org_inv = _format_encounter_summary_fields(base_enc)
        ecog_str = f"ECOG {base_enc.ecog.score}" if base_enc.ecog else "ECOG —"
        ht_str = f"{base_enc.height:g}cm" if base_enc.height else "—"
        wt_str = f"{base_enc.weight:g}kg" if base_enc.weight else "—"
        enc_dt_str = base_enc.encounter_date.strftime('%d-%b-%Y') if base_enc.encounter_date else '—'

        exam_table_data = [
            [
                Paragraph("<strong>Baseline Pelvic Exam:</strong>", table_cell_bold),
                Paragraph(f"Date: {enc_dt_str} | <b>{ecog_str}</b> | Ht: {ht_str} | Wt: {wt_str}", table_cell_style),
                Paragraph("<strong>Tumour Size (Baseline):</strong>", table_cell_bold),
                Paragraph(f"<b>{t_dim}</b>", table_cell_style),
            ],
            [
                Paragraph("<strong>Parametrial Extent:</strong>", table_cell_bold),
                Paragraph(para_s, table_cell_style),
                Paragraph("<strong>Organ Invasion:</strong>", table_cell_bold),
                Paragraph(org_inv, table_cell_style),
            ]
        ]
        t_exam = Table(exam_table_data, colWidths=[105, 175, 100, 159])
        t_exam.setStyle(TableStyle([
            ('BOX', (0, 0), (-1, -1), 0.5, colors.HexColor("#c0c8d0")),
            ('INNERGRID', (0, 0), (-1, -1), 0.5, colors.HexColor("#e0e6ed")),
            ('BACKGROUND', (0, 0), (0, -1), colors.HexColor("#f8f9fa")),
            ('BACKGROUND', (2, 0), (2, -1), colors.HexColor("#f8f9fa")),
            ('TOPPADDING', (0, 0), (-1, -1), 2.5),
            ('BOTTOMPADDING', (0, 0), (-1, -1), 2.5),
            ('VALIGN', (0, 0), (-1, -1), 'TOP'),
        ]))
        story.append(t_exam)
        story.append(Spacer(1, 4))
    story.append(Spacer(1, 2))

    # ---------------------------------------------------------
    # 2. HISTOPATHOLOGY DETAILS
    # ---------------------------------------------------------
    story.append(Paragraph("2. HISTOPATHOLOGY DETAILS", sec_header_style))
    path_reports = patient.pathology_reports.filter(soft_deleted=False).order_by('-path_date')
    if path_reports.exists():
        path_table_data = [
            [
                Paragraph("Date", table_header_style),
                Paragraph("Specimen / Site", table_header_style),
                Paragraph("Type / Lab Ref", table_header_style),
                Paragraph("Histopathologic Findings & Impression", table_header_style),
            ]
        ]
        for pr in path_reports:
            site_info = str(pr.biopsy_site) if pr.biopsy_site else (str(pr.fnac_site) if pr.fnac_site else "—")
            spec_info = f"{str(pr.specimen) if pr.specimen else 'Specimen'} ({site_info})"
            type_ref = f"{str(pr.path_type) if pr.path_type else 'Biopsy'}{' | ' + pr.lab_reference_no if pr.lab_reference_no else ''}"
            desc = pr.impression or pr.details or "No details logged"
            path_table_data.append([
                Paragraph(pr.path_date.strftime('%d-%b-%Y') if pr.path_date else '—', table_cell_style),
                Paragraph(spec_info, table_cell_style),
                Paragraph(type_ref, table_cell_style),
                Paragraph(desc, table_cell_style),
            ])
        t_path = Table(path_table_data, colWidths=[65, 125, 110, 239])
        t_path.setStyle(TableStyle([
            ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor("#e8eef4")),
            ('BOX', (0, 0), (-1, -1), 0.5, colors.HexColor("#c0c8d0")),
            ('INNERGRID', (0, 0), (-1, -1), 0.5, colors.HexColor("#e0e6ed")),
            ('TOPPADDING', (0, 0), (-1, -1), 2),
            ('BOTTOMPADDING', (0, 0), (-1, -1), 2),
            ('VALIGN', (0, 0), (-1, -1), 'TOP'),
        ]))
        story.append(t_path)
    else:
        story.append(Paragraph("<em>No histopathology reports recorded for this patient.</em>", body_style))
    story.append(Spacer(1, 6))

    # ---------------------------------------------------------
    # 4. MOLECULAR / CYTOGENETIC DETAILS
    # ---------------------------------------------------------
    story.append(Paragraph("3. MOLECULAR & CYTOGENETIC PROFILING", sec_header_style))
    mol_tests = patient.molecular_tests.filter(soft_deleted=False).prefetch_related('results__marker').order_by('-test_date')
    if mol_tests.exists():
        mol_table_data = [
            [
                Paragraph("Date", table_header_style),
                Paragraph("Test Modality", table_header_style),
                Paragraph("Specimen / Testing Lab", table_header_style),
                Paragraph("Biomarker Results & Clinical Impression", table_header_style),
            ]
        ]
        for mt in mol_tests:
            markers_list = []
            for r in mt.results.all():
                val = r.result_value or (str(r.result_numeric) if r.result_numeric is not None else "")
                markers_list.append(f"<strong>{r.marker.marker_name}:</strong> {val} ({r.result_status or 'Logged'})")
            markers_str = "<br/>".join(markers_list) if markers_list else ""
            if mt.impression:
                markers_str += f"<br/><em>Impression: {mt.impression}</em>" if markers_str else mt.impression

            mol_table_data.append([
                Paragraph(mt.test_date.strftime('%d-%b-%Y') if mt.test_date else '—', table_cell_style),
                Paragraph(str(mt.molecular_type) if mt.molecular_type else "Molecular Test", table_cell_style),
                Paragraph(f"{str(mt.specimen) if mt.specimen else 'Tissue'}{' | ' + mt.testing_lab if mt.testing_lab else ''}", table_cell_style),
                Paragraph(markers_str or "No biomarker results logged", table_cell_style),
            ])
        t_mol = Table(mol_table_data, colWidths=[65, 110, 125, 239])
        t_mol.setStyle(TableStyle([
            ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor("#e8eef4")),
            ('BOX', (0, 0), (-1, -1), 0.5, colors.HexColor("#c0c8d0")),
            ('INNERGRID', (0, 0), (-1, -1), 0.5, colors.HexColor("#e0e6ed")),
            ('TOPPADDING', (0, 0), (-1, -1), 2),
            ('BOTTOMPADDING', (0, 0), (-1, -1), 2),
            ('VALIGN', (0, 0), (-1, -1), 'TOP'),
        ]))
        story.append(t_mol)
    else:
        story.append(Paragraph("<em>No molecular / cytogenetic investigations recorded for this patient.</em>", body_style))
    story.append(Spacer(1, 6))

    # ---------------------------------------------------------
    # 5. IMAGING DETAILS (WITH DATE) - Non-Table Layout
    # ---------------------------------------------------------
    story.append(Paragraph("4. IMAGING & RADIOLOGY INVESTIGATIONS", sec_header_style))
    imaging_studies = patient.imaging_studies.filter(soft_deleted=False).order_by('-imaging_date')
    if imaging_studies.exists():
        for img in imaging_studies:
            mod_name = str(img.imaging_type) if img.imaging_type else (img.other_modality or "Imaging")
            site_name = img.sites_display
            dt_str = img.imaging_date.strftime('%d-%b-%Y') if img.imaging_date else '—'
            d_str, imp_str = _extract_imaging_details(img)

            img_block = (
                f"<b>{dt_str} {mod_name} ({site_name})</b><br/>"
                f"&nbsp;&nbsp;&nbsp;&nbsp;<b>Details:</b> {d_str}<br/>"
                f"&nbsp;&nbsp;&nbsp;&nbsp;<b>Impression:</b> {imp_str}"
            )
            story.append(Paragraph(img_block, table_cell_style))
            story.append(Spacer(1, 3))
    else:
        story.append(Paragraph("<em>No imaging / radiology studies recorded for this patient.</em>", body_style))

    echo_studies = patient.echo_studies.filter(soft_deleted=False).order_by('-echo_date')
    if echo_studies.exists():
        story.append(Spacer(1, 3))
        story.append(Paragraph("<strong>Echocardiogram (Cardiac Evaluation):</strong>", table_cell_bold))
        for ec in echo_studies:
            ec_dt = ec.echo_date.strftime('%d-%b-%Y') if ec.echo_date else '—'
            ef_str = f"{ec.ejection_fraction:g}%" if ec.ejection_fraction is not None else "—"
            f_str = ec.findings.strip() if ec.findings else "No additional findings recorded"
            story.append(Paragraph(f"&nbsp;&nbsp;&nbsp;&nbsp;<b>{ec_dt}:</b> LVEF: <b>{ef_str}</b> | Findings: {f_str}", table_cell_style))
    story.append(Spacer(1, 4))

    # ---------------------------------------------------------
    # 6. ONCOLOGY TREATMENT DETAILS
    # ---------------------------------------------------------
    story.append(Paragraph("5. ONCOLOGY TREATMENT DETAILS", sec_header_style))

    # A. NACT (Neoadjuvant Chemotherapy) - Plain Text Readable Summary
    nact_course = patient.nact_courses.filter(soft_deleted=False).first()
    nact_given = bool(nact_course and (nact_course.nact_received or nact_course.treatment_status != 'PLANNED'))
    
    if nact_given:
        # Determine start and end date
        start_d_val = nact_course.nact_start_date
        end_d_val = nact_course.nact_end_date
        cycles = nact_course.cycles.all().order_by('cycle_date', 'cycle_number')
        if not start_d_val and cycles.exists():
            start_d_val = cycles.first().cycle_date
        if not end_d_val and cycles.exists():
            end_d_val = cycles.last().cycle_date

        start_d = start_d_val.strftime('%d-%b-%Y') if start_d_val else "—"
        end_d = end_d_val.strftime('%d-%b-%Y') if end_d_val else "—"
        
        reg_name = str(nact_course.chemo_regimen) if nact_course.chemo_regimen else "NACT"
        freq_str = f"Every {nact_course.cycle_frequency_days} days" if nact_course.cycle_frequency_days else "—"
        resp_name = str(nact_course.response_to_nact) if nact_course.response_to_nact else "Evaluated"
        post_nact_stage_val = nact_course.post_nact_stage or "—"
        nact_st = nact_course.get_treatment_status_display()
        if nact_course.compliance_reason:
            nact_st += f" (Reason: {nact_course.compliance_reason.reason_name}{f' - {nact_course.compliance_reason_other}' if nact_course.compliance_reason_other else ''})"

        header_color = '#2e7d32' if nact_course.treatment_status == 'COMPLETED' else ('#b71c1c' if nact_course.treatment_status in ['DISCONTINUED', 'NOT_STARTED'] else '#003366')
        header_text = 'YES — Administered' if nact_course.nact_received else f"{nact_course.get_treatment_status_display()}"
        nact_lines = [
            f"<b>A. Neoadjuvant Chemotherapy (NACT):</b> <font color='{header_color}'><b>{header_text}</b></font><br/>"
            f"&nbsp;&nbsp;&nbsp;&nbsp;<b>Status:</b> <b>{nact_st}</b> &nbsp;|&nbsp; "
            f"<b>Regimen:</b> {reg_name} &nbsp;|&nbsp; "
            f"<b>Frequency:</b> {freq_str} &nbsp;|&nbsp; "
            f"<b>Cycles:</b> {nact_course.received_cycles} administered / {nact_course.planned_cycles} planned &nbsp;|&nbsp; "
            f"<b>Dates:</b> {start_d} to {end_d} &nbsp;|&nbsp; "
            f"<b>Response:</b> {resp_name} &nbsp;|&nbsp; "
            f"<b>Post NACT staging:</b> {post_nact_stage_val}"
        ]

        if cycles.exists():
            for cyc in cycles:
                c_date = cyc.cycle_date.strftime('%d-%b-%Y') if cyc.cycle_date else '—'
                drug_items = []
                for drg in cyc.drugs.all():
                    d_agent = drg.chemo_agent.agent_name if drg.chemo_agent else "Drug"
                    d_dose = f"{drg.dose:g}" if isinstance(drg.dose, float) and drg.dose.is_integer() else f"{drg.dose or ''}"
                    d_unit = drg.dose_unit.unit_name if drg.dose_unit else 'mg'
                    d_route = drg.chemo_route.route_name if drg.chemo_route else "IV Infusion"
                    d_days = f"{drg.no_of_days} day{'s' if drg.no_of_days and drg.no_of_days > 1 else ''}"
                    d_day_admin = f"Day {drg.day_of_administration}" if drg.day_of_administration else "Day 1"
                    drug_items.append(f"{d_agent} {d_dose} {d_unit} ({d_day_admin}, {d_days}, {d_route})")
                
                drugs_str = "; ".join(drug_items) if drug_items else "No drug details recorded"
                status_str = f" [{cyc.cycle_status}]" if cyc.cycle_status else ""
                nact_lines.append(
                    f"&nbsp;&nbsp;&nbsp;&nbsp;• <b>Cycle #{cyc.cycle_number} ({c_date}):</b> {drugs_str}{status_str}"
                )
        else:
            nact_lines.append("&nbsp;&nbsp;&nbsp;&nbsp;<em>No specific cycle administration records logged.</em>")

        t_nact_box = Table([[Paragraph("<br/>".join(nact_lines), table_cell_style)]], colWidths=[539])
        t_nact_box.setStyle(TableStyle([
            ('BOX', (0, 0), (-1, -1), 0.5, colors.HexColor("#c0c8d0")),
            ('BACKGROUND', (0, 0), (-1, -1), colors.HexColor("#fafffa")),
            ('TOPPADDING', (0, 0), (-1, -1), 2.5),
            ('BOTTOMPADDING', (0, 0), (-1, -1), 2.5),
            ('LEFTPADDING', (0, 0), (-1, -1), 6),
            ('RIGHTPADDING', (0, 0), (-1, -1), 6),
        ]))
        story.append(t_nact_box)
    else:
        story.append(Table([[Paragraph("<strong>A. NACT Administered:</strong> NO (Not Given / Not Indicated)", table_cell_style)]], colWidths=[539]))
    story.append(Spacer(1, 4))

    # B. EBRT (External Beam Radiotherapy)
    ebrt_courses = patient.ebrt_courses.filter(soft_deleted=False).order_by('course_sequence')
    if ebrt_courses.exists():
        for eb in ebrt_courses:
            eb_start = eb.ebrt_start_date.strftime('%d-%b-%Y') if eb.ebrt_start_date else "—"
            eb_end = eb.ebrt_end_date.strftime('%d-%b-%Y') if eb.ebrt_end_date else "—"
            eb_dose_val = f"{eb.total_dose_gy:g}" if eb.total_dose_gy is not None else "—"
            eb_fx_val = f"{eb.total_fractions}" if eb.total_fractions is not None else "—"

            # EBRT OTT (inclusive of both dates: end - start + 1)
            eb_ott_str = ""
            if eb.ebrt_start_date and eb.ebrt_end_date:
                eb_days = (eb.ebrt_end_date - eb.ebrt_start_date).days + 1
                eb_ott_str = f" (OTT: <b>{eb_days} days</b>"
                if eb.treatment_interrupted and eb.interruption_days:
                    eb_ott_str += f", {eb.interruption_days}d lost"
                eb_ott_str += ")"

            tech_str = str(eb.ebrt_technique) if eb.ebrt_technique else 'Not recorded'
            intent_str = str(eb.ebrt_intent) if eb.ebrt_intent else 'Not recorded'
            sites_str = ", ".join([s.ebrt_site.site_name for s in eb.sites.all()]) if eb.sites.exists() else "Not recorded"

            outside_centre_str = ""
            if eb.treatment_centre:
                c_code = (eb.treatment_centre.centre_code or "").strip().upper()
                c_name = (eb.treatment_centre.centre_name or "").strip()
                if c_code != "KMIO" and "kidwai" not in c_name.lower() and c_name:
                    outside_centre_str = f" | <b>Centre:</b> {c_name}"

            eb_st = eb.get_treatment_status_display()
            if eb.compliance_reason:
                eb_st += f" ({eb.compliance_reason.reason_name})"

            ebrt_summary_line = (
                f"{intent_str}, {tech_str}: <b>{eb_dose_val} Gy / {eb_fx_val} #</b> "
                f"from {eb_start} to {eb_end}{eb_ott_str}{outside_centre_str} | "
                f"Sites: {sites_str} | Status: <b>{eb_st}</b>"
            )

            # Check concurrent chemotherapy
            conc_course = eb.concurrent_chemo_courses.filter(soft_deleted=False).first()
            if not conc_course and ebrt_courses.count() == 1:
                conc_course = patient.concurrent_chemo_courses.filter(
                    soft_deleted=False, linked_ebrt_course__isnull=True
                ).first()

            if conc_course and conc_course.concurrent_received:
                cyc_items = []
                for idx, cyc in enumerate(conc_course.cycles.all().order_by('cycle_date', 'cycle_number'), 1):
                    c_dt = cyc.cycle_date.strftime('%d-%b-%Y') if cyc.cycle_date else '—'
                    drug_parts = []
                    for drg in cyc.drugs.all():
                        a_name = drg.chemo_agent.agent_name if drg.chemo_agent else "Chemo"
                        if drg.dose is not None:
                            d_val = f"{drg.dose:g}" if isinstance(drg.dose, (int, float)) else str(drg.dose)
                            d_unit = drg.dose_unit.unit_name if drg.dose_unit else "mg"
                            drug_parts.append(f"{a_name} {c_dt} - {d_val} {d_unit}")
                        else:
                            drug_parts.append(f"{a_name} {c_dt}")
                    if drug_parts:
                        cyc_items.append(f"{idx}. {', '.join(drug_parts)}")
                    else:
                        reg_fb = str(conc_course.chemo_regimen) if conc_course.chemo_regimen else "Concurrent Chemo"
                        cyc_items.append(f"{idx}. {reg_fb} {c_dt}")
                if cyc_items:
                    conc_info = ";  ".join(cyc_items)
                else:
                    reg_fb = str(conc_course.chemo_regimen) if conc_course.chemo_regimen else "Concurrent Chemo"
                    conc_info = f"YES — {reg_fb} ({conc_course.received_cycles} cycles)"
            else:
                conc_info = "NO"

            ebrt_rows = [
                [
                    Paragraph(f"<strong>B. EBRT Course #{eb.course_sequence}:</strong>", table_cell_bold),
                    Paragraph(ebrt_summary_line, table_cell_style),
                ],
                [
                    Paragraph("<strong>Conc Chemo:</strong>", table_cell_bold),
                    Paragraph(conc_info, table_cell_style),
                ]
            ]
            t_eb = Table(ebrt_rows, colWidths=[110, 429])
            t_eb.setStyle(TableStyle([
                ('BOX', (0, 0), (-1, -1), 0.5, colors.HexColor("#c0c8d0")),
                ('INNERGRID', (0, 0), (-1, -1), 0.5, colors.HexColor("#e0e6ed")),
                ('BACKGROUND', (0, 0), (-1, -1), colors.HexColor("#f8faff")),
                ('TOPPADDING', (0, 0), (-1, -1), 2.5),
                ('BOTTOMPADDING', (0, 0), (-1, -1), 2.5),
                ('VALIGN', (0, 0), (-1, -1), 'TOP'),
            ]))
            story.append(t_eb)
            story.append(Spacer(1, 4))
    else:
        story.append(Table([[Paragraph("<strong>B. EBRT Course:</strong>", table_cell_bold), Paragraph("NO (No EBRT Course recorded)", table_cell_style)]], colWidths=[110, 429]))
        story.append(Spacer(1, 4))

    # C. Brachytherapy (Brachy) + Pre-Brachy Clinical Findings & Investigations
    brachy_courses = patient.brachy_courses.filter(soft_deleted=False).order_by('course_sequence')
    preb_imgs, preb_echos = _partition_prebrachy_investigations(patient, preb_enc, ebrt_courses, brachy_courses)

    if preb_enc or preb_imgs or preb_echos:
        preb_rows = []
        if preb_enc:
            p_dt = preb_enc.encounter_date.strftime('%d-%b-%Y') if preb_enc.encounter_date else '—'
            p_body = _format_prebrachy_compact(preb_enc) + "."
            if preb_enc.examination_findings and preb_enc.examination_findings.strip():
                p_body += f"<br/><b>Notes:</b> {preb_enc.examination_findings.strip()}"
            preb_rows.append([
                Paragraph(f"<strong>Pre-Brachy Exam ({p_dt}):</strong>", table_cell_bold),
                Paragraph(p_body, table_cell_style),
                "", ""
            ])
        if preb_imgs or preb_echos:
            inv_lines = []
            for im in preb_imgs:
                mod_n = str(im.imaging_type) if im.imaging_type else (im.other_modality or "Imaging")
                d_s, imp_s = _extract_imaging_details(im)
                dt_s = im.imaging_date.strftime('%d-%b-%Y') if im.imaging_date else '—'
                inv_lines.append(f"<b>{dt_s} {mod_n} ({im.sites_display}):</b> {d_s} | Impression: {imp_s}")
            for ec in preb_echos:
                ec_dt = ec.echo_date.strftime('%d-%b-%Y') if ec.echo_date else '—'
                ef_s = f"{ec.ejection_fraction:g}%" if ec.ejection_fraction is not None else "—"
                inv_lines.append(f"<b>{ec_dt} Echocardiogram:</b> LVEF {ef_s} | {ec.findings or '—'}")
            preb_rows.append([
                Paragraph("<strong>Pre-Brachy Investigations:</strong>", table_cell_bold),
                Paragraph("<br/>".join(inv_lines), table_cell_style),
                "", ""
            ])
        t_preb = Table(preb_rows, colWidths=[115, 165, 100, 159])
        preb_styles = [
            ('BOX', (0, 0), (-1, -1), 0.5, colors.HexColor("#70a0d0")),
            ('INNERGRID', (0, 0), (-1, -1), 0.5, colors.HexColor("#d8e2ec")),
            ('BACKGROUND', (0, 0), (-1, -1), colors.HexColor("#f0f7ff")),
            ('TOPPADDING', (0, 0), (-1, -1), 2.5),
            ('BOTTOMPADDING', (0, 0), (-1, -1), 2.5),
            ('VALIGN', (0, 0), (-1, -1), 'TOP'),
        ]
        for r_idx, row in enumerate(preb_rows):
            if row[2] == "":
                preb_styles.append(('SPAN', (1, r_idx), (3, r_idx)))
        t_preb.setStyle(TableStyle(preb_styles))
        story.append(t_preb)
        story.append(Spacer(1, 4))

    if brachy_courses.exists():
        for bc in brachy_courses:
            # Determine start and end date of brachy
            first_brachy_date = None
            last_brachy_date = None
            for s in bc.sessions.all():
                if s.session_date:
                    if not first_brachy_date or s.session_date < first_brachy_date:
                        first_brachy_date = s.session_date
                    if not last_brachy_date or s.session_date > last_brachy_date:
                        last_brachy_date = s.session_date
                for f in s.fractions.all():
                    if f.fraction_date:
                        if not first_brachy_date or f.fraction_date < first_brachy_date:
                            first_brachy_date = f.fraction_date
                        if not last_brachy_date or f.fraction_date > last_brachy_date:
                            last_brachy_date = f.fraction_date
            if not first_brachy_date and bc.brachy_start_date:
                first_brachy_date = bc.brachy_start_date
            if not last_brachy_date and bc.brachy_end_date:
                last_brachy_date = bc.brachy_end_date

            bc_start_str = first_brachy_date.strftime('%d-%b-%Y') if first_brachy_date else "—"
            bc_end_str = last_brachy_date.strftime('%d-%b-%Y') if last_brachy_date else "—"
            if first_brachy_date and last_brachy_date:
                bc_days = (last_brachy_date - first_brachy_date).days + 1
                bc_ott_str = f"<b>{bc_days} days</b> ({first_brachy_date.strftime('%d-%b-%Y')} to {last_brachy_date.strftime('%d-%b-%Y')})"
            else:
                bc_ott_str = "—"

            dosing_str = bc.brachy_dosing.dosing_point if bc.brachy_dosing else (bc.sessions.first().brachy_dosing.dosing_point if bc.sessions.exists() and bc.sessions.first().brachy_dosing else "Not recorded")
            source_str = bc.brachy_source.source_name if bc.brachy_source else (bc.sessions.first().brachy_source.source_name if bc.sessions.exists() and bc.sessions.first().brachy_source else "Not recorded")
            centre_str = bc.treatment_centre.centre_name if bc.treatment_centre else "Not recorded"

            # Applicator summaries
            app_summaries = []
            app_clinical_notes = []
            for s in bc.sessions.all():
                meas = []
                if s.tandem_length_cm: meas.append(f"Tandem: {s.tandem_length_cm} cm")
                if s.ovoid_diameter_mm: meas.append(f"Ovoid: {s.ovoid_diameter_mm} cm")
                if s.ring_diameter_mm: meas.append(f"Ring: {s.ring_diameter_mm} mm")
                if s.needle_count: meas.append(f"Needles: {s.needle_count}")
                meas_str = f" ({', '.join(meas)})" if meas else ""
                app_date = s.session_date.strftime('%d-%b-%Y') if s.session_date else "—"
                app_name = s.applicator.name if s.applicator else "Applicator"
                app_summaries.append(f"<b>App #{s.session_number}</b> ({app_date}): {app_name}{meas_str}")

                if s.session_number > 1 or s.clinical_notes or s.clinical_encounter_id:
                    clin_parts = []
                    if s.clinical_notes:
                        clin_parts.append(f"Notes: {s.clinical_notes.strip()}")
                    if s.clinical_encounter:
                        ce = s.clinical_encounter
                        _, ce_dim, ce_org = _format_encounter_summary_fields(ce)
                        if ce_dim != "—":
                            clin_parts.append(f"Size: {ce_dim}")
                        if ce.rectal_invasion or ce.vaginal_invasion or ce.bladder_invasion:
                            clin_parts.append(ce_org)
                    if clin_parts:
                        app_clinical_notes.append(f"<b>App #{s.session_number} ({app_date}):</b> {' | '.join(clin_parts)}")
            app_desc = "; ".join(app_summaries) if app_summaries else "Applicators logged"

            # Fractions and Physical Totals
            all_fractions = []
            tot_physical_dose = 0.0
            has_physical_dose = False
            tot_hrctv = 0.0
            has_hrctv = False
            tot_rectum = 0.0
            has_rectum = False
            tot_bladder = 0.0
            has_bladder = False
            tot_sigmoid = 0.0
            has_sigmoid = False
            tot_point_a = 0.0
            has_point_a = False
            tot_trak = 0.0
            has_trak = False

            for s in bc.sessions.all():
                for f in s.fractions.all():
                    d_val = f.dose_delivered_gy if f.dose_delivered_gy is not None else f.prescribed_dose_gy
                    if d_val is not None:
                        tot_physical_dose += d_val
                        has_physical_dose = True
                    if f.hrctv_d90_gy is not None:
                        tot_hrctv += f.hrctv_d90_gy
                        has_hrctv = True
                    if f.rectum_dose_2cc_gy is not None:
                        tot_rectum += f.rectum_dose_2cc_gy
                        has_rectum = True
                    if f.bladder_dose_2cc_gy is not None:
                        tot_bladder += f.bladder_dose_2cc_gy
                        has_bladder = True
                    if f.sigmoid_dose_2cc_gy is not None:
                        tot_sigmoid += f.sigmoid_dose_2cc_gy
                        has_sigmoid = True
                    if getattr(f, 'point_a_dose_gy', None) is not None:
                        tot_point_a += f.point_a_dose_gy
                        has_point_a = True
                    if getattr(f, 'trak_gy_m2', None) is not None:
                        tot_trak += f.trak_gy_m2
                        has_trak = True

                    f_dt = f.fraction_date.strftime('%d-%b-%Y') if f.fraction_date else "—"
                    d_parts = [f"{d_val} Gy" if d_val is not None else "Dose N/R"]
                    if f.hrctv_d90_gy is not None: d_parts.append(f"D90: {f.hrctv_d90_gy}Gy")
                    if getattr(f, 'point_a_dose_gy', None) is not None: d_parts.append(f"PtA: {f.point_a_dose_gy}Gy")
                    if getattr(f, 'trak_gy_m2', None) is not None: d_parts.append(f"TRAK: {f.trak_gy_m2:.4f} Gy·m²")
                    if f.rectum_dose_2cc_gy is not None: d_parts.append(f"R2cc: {f.rectum_dose_2cc_gy}Gy")
                    if f.bladder_dose_2cc_gy is not None: d_parts.append(f"B2cc: {f.bladder_dose_2cc_gy}Gy")
                    if f.sigmoid_dose_2cc_gy is not None: d_parts.append(f"Sig2cc: {f.sigmoid_dose_2cc_gy}Gy")
                    all_fractions.append((f.overall_fraction_number, f"<strong>Fx #{f.overall_fraction_number}:</strong> {' | '.join(d_parts)} ({f_dt})"))

            all_fractions.sort(key=lambda x: x[0])
            fx_formatted_str = ";  ".join([x[1] for x in all_fractions]) if all_fractions else "Fractions in progress / pending log"

            num_apps = bc.sessions.count()
            planned_apps = bc.total_applications_planned or num_apps
            planned_fx = bc.total_fractions_planned or len(all_fractions)

            bc_st = bc.get_treatment_status_display()
            if bc.compliance_reason:
                bc_st += f" ({bc.compliance_reason.reason_name})"

            phys_parts = [
                f"Delivered Dose: <b>{tot_physical_dose:.1f} Gy</b>" if has_physical_dose else "Delivered Dose: <b>Not recorded</b>",
                f"HR-CTV D90: <b>{tot_hrctv:.1f} Gy</b>" if has_hrctv else "HR-CTV D90: <b>Not recorded</b>",
                f"Rectum 2cc: <b>{tot_rectum:.1f} Gy</b>" if has_rectum else "Rectum 2cc: <b>Not recorded</b>",
                f"Bladder 2cc: <b>{tot_bladder:.1f} Gy</b>" if has_bladder else "Bladder 2cc: <b>Not recorded</b>",
                f"Sigmoid 2cc: <b>{tot_sigmoid:.1f} Gy</b>" if has_sigmoid else "Sigmoid 2cc: <b>Not recorded</b>",
            ]
            if has_point_a:
                phys_parts.append(f"Point A: <b>{tot_point_a:.1f} Gy</b>")
            if has_trak:
                phys_parts.append(f"TRAK: <b>{tot_trak:.4f} Gy·m²</b>")

            brachy_rows = [
                [
                    Paragraph(f"<strong>C. Brachytherapy Course #{bc.course_sequence}:</strong>", table_cell_bold),
                    Paragraph(f"<strong>Dosing:</strong> {dosing_str} | <strong>Source:</strong> {source_str} | <strong>Facility:</strong> {centre_str}", table_cell_style),
                    Paragraph("<strong>Start Date:</strong>", table_cell_bold),
                    Paragraph(bc_start_str, table_cell_style),
                    Paragraph("<strong>End Date:</strong>", table_cell_bold),
                    Paragraph(bc_end_str, table_cell_style),
                ],
                [
                    Paragraph("<strong>Applications & Fractions:</strong>", table_cell_bold),
                    Paragraph(f"Apps: <b>{num_apps}/{planned_apps} planned</b> | Fx: <b>{len(all_fractions)}/{planned_fx} planned</b> | Status: <b>{bc_st}</b>", table_cell_style),
                    Paragraph("<strong>Brachy OTT:</strong>", table_cell_bold),
                    Paragraph(bc_ott_str, table_cell_style),
                    "", ""
                ],
                [
                    Paragraph("<strong>Applicators:</strong>", table_cell_bold),
                    Paragraph(app_desc, table_cell_style),
                    "", "", "", ""
                ],
                [
                    Paragraph("<strong>Delivered Fractions:</strong>", table_cell_bold),
                    Paragraph(fx_formatted_str, table_cell_style),
                    "", "", "", ""
                ],
                [
                    Paragraph("<strong>Physical Totals:</strong>", table_cell_bold),
                    Paragraph(" | ".join(phys_parts), table_cell_style),
                    "", "", "", ""
                ]
            ]
            if app_clinical_notes:
                brachy_rows.append([
                    Paragraph("<strong>Application Clinical Details:</strong>", table_cell_bold),
                    Paragraph("<br/>".join(app_clinical_notes), table_cell_style),
                    "", "", "", ""
                ])
            t_bc = Table(brachy_rows, colWidths=[105, 160, 65, 75, 55, 79])
            bc_styles = [
                ('SPAN', (3, 1), (5, 1)),
                ('SPAN', (1, 2), (5, 2)),
                ('SPAN', (1, 3), (5, 3)),
                ('SPAN', (1, 4), (5, 4)),
                ('BOX', (0, 0), (-1, -1), 0.5, colors.HexColor("#c0c8d0")),
                ('INNERGRID', (0, 0), (-1, -1), 0.5, colors.HexColor("#e0e6ed")),
                ('BACKGROUND', (0, 0), (-1, -1), colors.HexColor("#fffdf5")),
                ('TOPPADDING', (0, 0), (-1, -1), 2),
                ('BOTTOMPADDING', (0, 0), (-1, -1), 2),
                ('VALIGN', (0, 0), (-1, -1), 'TOP'),
            ]
            if app_clinical_notes:
                bc_styles.append(('SPAN', (1, 5), (5, 5)))
            t_bc.setStyle(TableStyle(bc_styles))
            story.append(t_bc)
            story.append(Spacer(1, 4))
    else:
        story.append(Table([[Paragraph("<strong>C. Brachytherapy:</strong>", table_cell_bold), Paragraph("NO (No Brachytherapy recorded)", table_cell_style)]], colWidths=[110, 429]))
        story.append(Spacer(1, 4))

    # --- D. Radiation Oncology Overall Treatment Time (OTT) & Cumulative Radiobiological Dosimetry (EQD2) ---
    if ebrt_courses.exists() or brachy_courses.exists():
        first_eb = ebrt_courses.first() if ebrt_courses.exists() else None
        
        # 1. Total Treatment OTT: Date of last fraction of Brachy - EBRT start date + 1, inclusive
        last_brachy_date = None
        for bc in brachy_courses:
            for s in bc.sessions.all():
                if s.session_date:
                    if not last_brachy_date or s.session_date > last_brachy_date:
                        last_brachy_date = s.session_date
                for fx in s.fractions.all():
                    if fx.fraction_date:
                        if not last_brachy_date or fx.fraction_date > last_brachy_date:
                            last_brachy_date = fx.fraction_date
            if not last_brachy_date and bc.brachy_end_date:
                last_brachy_date = bc.brachy_end_date

        if first_eb and first_eb.ebrt_start_date and last_brachy_date:
            tot_days = (last_brachy_date - first_eb.ebrt_start_date).days + 1
            total_ott_val = f"<strong>{tot_days} days</strong>"
        elif first_eb and first_eb.ebrt_start_date and first_eb.ebrt_end_date:
            eb_days = (first_eb.ebrt_end_date - first_eb.ebrt_start_date).days + 1
            total_ott_val = f"<strong>{eb_days} days</strong>"
        else:
            total_ott_val = "—"

        # 2. Separate EBRT, Separate Brachy, and Tagged Combined EQD2 calculations
        from radiotherapy.dosimetry import compute_patient_radiotherapy_summary
        rt_dos = compute_patient_radiotherapy_summary(ebrt_courses, brachy_courses)

        def _fmt_gy(val, sub):
            return f"<b>{val:.1f} Gy<sub>{sub}</sub></b>" if val is not None else "Not recorded"

        eqd2_parts = []
        for eb_dos in rt_dos['ebrt_eqd2_list']:
            if eb_dos['has_dose']:
                eqd2_parts.append(
                    f"<b>EBRT #{eb_dos['course'].course_sequence} (Alone):</b> "
                    f"Tumour {_fmt_gy(eb_dos['tumor_eqd2'], '10')} | "
                    f"OAR {_fmt_gy(eb_dos['oar_eqd2'], '3')}"
                )
            else:
                eqd2_parts.append(f"<b>EBRT #{eb_dos['course'].course_sequence} (Alone):</b> Dose not recorded")

        for br_dos in rt_dos['brachy_eqd2_list']:
            warn_txt = f" <font color='#b45309'>[Incomplete: {', '.join(br_dos['oar_warnings'])}]</font>" if br_dos['has_missing_oar'] else ""
            eqd2_parts.append(
                f"<b>Brachy #{br_dos['course'].course_sequence} (Alone):</b> "
                f"Tumour {_fmt_gy(br_dos['brachy_tumor_eqd2'], '10')} | "
                f"Bladder 2cc {_fmt_gy(br_dos['brachy_bladder_eqd2'], '3')} | "
                f"Rectum 2cc {_fmt_gy(br_dos['brachy_rectum_eqd2'], '3')} | "
                f"Sigmoid 2cc {_fmt_gy(br_dos['brachy_sigmoid_eqd2'], '3')}{warn_txt}"
            )
            if br_dos['is_linked']:
                eqd2_parts.append(
                    f"<b>Combined (EBRT #{br_dos['linked_ebrt'].course_sequence} + Brachy #{br_dos['course'].course_sequence}):</b> "
                    f"Tumour <font color='#166534'>{_fmt_gy(br_dos['combined_tumor_eqd2'], '10')}</font> | "
                    f"Bladder 2cc <font color='#9a3412'>{_fmt_gy(br_dos['combined_bladder_eqd2'], '3')}</font> | "
                    f"Rectum 2cc <font color='#9a3412'>{_fmt_gy(br_dos['combined_rectum_eqd2'], '3')}</font> | "
                    f"Sigmoid 2cc <font color='#9a3412'>{_fmt_gy(br_dos['combined_sigmoid_eqd2'], '3')}</font>"
                )
            elif ebrt_courses:
                eqd2_parts.append(
                    f"<b>Combined (Brachy #{br_dos['course'].course_sequence}):</b> "
                    f"Not calculated (course not tagged to an EBRT course)"
                )

        eqd2_str = "<br/>".join(eqd2_parts) if eqd2_parts else "Not recorded"

        ott_rows = [
            [
                Paragraph("<strong>D. Total Treatment OTT:</strong>", table_cell_bold),
                Paragraph(f"<font color='#003366' size='8.5'><b>{total_ott_val}</b></font>", table_cell_style),
            ],
            [
                Paragraph("<strong>EQD2 Summary:</strong>", table_cell_bold),
                Paragraph(eqd2_str, table_cell_style),
            ]
        ]
        t_ott = Table(ott_rows, colWidths=[120, 419])
        t_ott.setStyle(TableStyle([
            ('BOX', (0, 0), (-1, -1), 0.8, colors.HexColor("#2e7d32")),
            ('INNERGRID', (0, 0), (-1, -1), 0.5, colors.HexColor("#d5ebd5")),
            ('BACKGROUND', (0, 0), (-1, -1), colors.HexColor("#f0fdf4")),
            ('TOPPADDING', (0, 0), (-1, -1), 2.5),
            ('BOTTOMPADDING', (0, 0), (-1, -1), 2.5),
            ('VALIGN', (0, 0), (-1, -1), 'TOP'),
        ]))
        story.append(t_ott)
        story.append(Spacer(1, 4))

    # E. Adjuvant Chemotherapy
    adj_course = patient.adjuvant_courses.filter(soft_deleted=False).first()
    adj_given = bool(adj_course and (adj_course.adjuvant_received or adj_course.treatment_status != 'PLANNED'))
    if adj_given:
        adj_start_val = None
        adj_end_val = None
        if adj_course.cycles.exists():
            adj_start_val = adj_course.cycles.order_by('cycle_date').first().cycle_date
            adj_end_val = adj_course.cycles.order_by('cycle_date').last().cycle_date

        adj_start = adj_start_val.strftime('%d-%b-%Y') if adj_start_val else "—"
        adj_end = adj_end_val.strftime('%d-%b-%Y') if adj_end_val else "—"
        adj_drugs = []
        for cyc in adj_course.cycles.all():
            for drg in cyc.drugs.all():
                d_str = f"{drg.chemo_agent.agent_name} ({drg.dose or ''} {drg.dose_unit.unit_name if drg.dose_unit else 'mg'})"
                if d_str not in adj_drugs:
                    adj_drugs.append(d_str)
        adj_drugs_str = ", ".join(adj_drugs) if adj_drugs else "Regimen drugs logged in cycles"

        adj_st = adj_course.get_treatment_status_display()
        if adj_course.compliance_reason:
            adj_st += f" ({adj_course.compliance_reason.reason_name})"

        adj_rows = [
            [
                Paragraph("<strong>E. Adjuvant Chemo:</strong>", table_cell_bold),
                Paragraph(f"<strong>YES</strong> ({adj_course.received_cycles} / {adj_course.planned_cycles} cycles)", table_cell_style),
                Paragraph("<strong>Start:</strong>", table_cell_bold),
                Paragraph(adj_start, table_cell_style),
                Paragraph("<strong>End:</strong>", table_cell_bold),
                Paragraph(adj_end, table_cell_style),
            ],
            [
                Paragraph("<strong>Regimen & Drugs:</strong>", table_cell_bold),
                Paragraph(f"Adjuvant: {adj_drugs_str} | Status: <b>{adj_st}</b>", table_cell_style),
                "", "", "", ""
            ]
        ]
        t_adj = Table(adj_rows, colWidths=[95, 115, 45, 80, 40, 164])
        t_adj.setStyle(TableStyle([
            ('SPAN', (1, 1), (5, 1)),
            ('BOX', (0, 0), (-1, -1), 0.5, colors.HexColor("#c0c8d0")),
            ('INNERGRID', (0, 0), (-1, -1), 0.5, colors.HexColor("#e0e6ed")),
            ('BACKGROUND', (0, 0), (-1, -1), colors.HexColor("#fafffa")),
            ('TOPPADDING', (0, 0), (-1, -1), 2),
            ('BOTTOMPADDING', (0, 0), (-1, -1), 2),
            ('VALIGN', (0, 0), (-1, -1), 'TOP'),
        ]))
        story.append(t_adj)
    else:
        story.append(Table([[Paragraph("<strong>E. Adjuvant Chemo:</strong>", table_cell_bold), Paragraph("NO (Not Given / Not Indicated)", table_cell_style)]], colWidths=[110, 429]))
    story.append(Spacer(1, 6))


    # ---------------------------------------------------------
    # 7. FOLLOW-UP DETAILS (INCLUDING FOLLOW-UP IMAGING)
    # ---------------------------------------------------------
    story.append(Paragraph("6. LONGITUDINAL FOLLOW-UP & SURVEILLANCE DETAILS", sec_header_style))
    followups = patient.follow_up_records.filter(soft_deleted=False).order_by('-follow_up_date')
    if followups.exists():
        fu_table_data = [
            [
                Paragraph("Visit Date", table_header_style),
                Paragraph("Contact Type", table_header_style),
                Paragraph("Vital & Disease Status", table_header_style),
                Paragraph("Recurrence Status & Surveillance Notes", table_header_style),
            ]
        ]
        for fu in followups:
            v_date = fu.follow_up_date.strftime('%d-%b-%Y') if fu.follow_up_date else "—"
            c_type = str(fu.contact_type) if fu.contact_type else "Clinic Visit"
            d_status = str(fu.disease_status) if fu.disease_status else "Status Evaluated"
            
            rec_info = []
            if fu.recurrence_detected:
                rec_site = fu.recurrence_sites_display or (str(fu.recurrence_site) if fu.recurrence_site else "Recurrence")
                rec_info.append(f"<strong>⚠️ RECURRENCE:</strong> {rec_site}")
                if fu.recurrence_confirmed_by: rec_info.append(f"Confirmed by: {fu.recurrence_confirmed_by}")
                if fu.recurrence_treatment_plan: rec_info.append(f"Plan: {fu.recurrence_treatment_plan}")
            else:
                rec_info.append("No recurrence detected")

            if fu.performance_notes:
                rec_info.append(fu.performance_notes)

            fu_table_data.append([
                Paragraph(v_date, table_cell_style),
                Paragraph(c_type, table_cell_style),
                Paragraph(d_status, table_cell_bold),
                Paragraph("<br/>".join(rec_info), table_cell_style),
            ])
        t_fu = Table(fu_table_data, colWidths=[65, 80, 135, 259])
        t_fu.setStyle(TableStyle([
            ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor("#e8eef4")),
            ('BOX', (0, 0), (-1, -1), 0.5, colors.HexColor("#c0c8d0")),
            ('INNERGRID', (0, 0), (-1, -1), 0.5, colors.HexColor("#e0e6ed")),
            ('TOPPADDING', (0, 0), (-1, -1), 2),
            ('BOTTOMPADDING', (0, 0), (-1, -1), 2),
            ('VALIGN', (0, 0), (-1, -1), 'TOP'),
        ]))
        story.append(t_fu)
    else:
        story.append(Paragraph("<em>No longitudinal follow-up records logged yet.</em>", body_style))

    # Follow-Up / Surveillance Imaging Details
    # (Scans performed post-treatment or during surveillance)
    treatment_dates = []
    if nact_course and nact_course.nact_end_date: treatment_dates.append(nact_course.nact_end_date)
    for eb in ebrt_courses:
        if eb.ebrt_end_date: treatment_dates.append(eb.ebrt_end_date)
    for bc in brachy_courses:
        if bc.brachy_end_date:
            treatment_dates.append(bc.brachy_end_date)
        for s in bc.sessions.all():
            if s.session_date:
                treatment_dates.append(s.session_date)
            for fx in s.fractions.all():
                if fx.fraction_date:
                    treatment_dates.append(fx.fraction_date)

    last_tx_date = max(treatment_dates) if treatment_dates else None
    if last_tx_date:
        surveillance_scans = patient.imaging_studies.filter(soft_deleted=False, imaging_date__gt=last_tx_date).order_by('-imaging_date')
        if surveillance_scans.exists():
            story.append(Spacer(1, 4))
            story.append(Paragraph("<strong>Surveillance & Follow-Up Imaging:</strong>", ParagraphStyle('SubSec', fontName='Helvetica-Bold', fontSize=8, textColor=colors.HexColor("#003366"))))
            for s_img in surveillance_scans:
                m_name = str(s_img.imaging_type) if s_img.imaging_type else (s_img.other_modality or "Scan")
                r_name = s_img.sites_display
                s_date = s_img.imaging_date.strftime('%d-%b-%Y') if s_img.imaging_date else '—'
                s_det, s_imp = _extract_imaging_details(s_img)
                s_html = (
                    f"<b>{s_date} {m_name} ({r_name})</b><br/>"
                    f"&nbsp;&nbsp;&nbsp;&nbsp;<b>Details:</b> {s_det}<br/>"
                    f"&nbsp;&nbsp;&nbsp;&nbsp;<b>Impression:</b> {s_imp}"
                )
                story.append(Paragraph(s_html, table_cell_style))
                story.append(Spacer(1, 2))

    # Attach patient meta to canvas for running header on every page
    def make_canvas(*args, **kwargs):
        c = NumberedCanvas(*args, **kwargs)
        c._patient_mr = patient.mr_no
        c._patient_name = patient.pt_name
        c._patient_age_sex = f"{patient.age or '—'} yrs / {patient.sex}"
        c._patient_consultant = str(patient.primary_consultant) if patient.primary_consultant else "Unassigned"
        c._patient_diag = full_diag_display
        c._patient_stage = f"{stage_str} ({tnm_str})" if curr_diag else stage_str
        c._patient_phone = f"{patient.phone}{' / ' + patient.phone_alternate if patient.phone_alternate else ''}"
        return c

    doc.build(story, canvasmaker=make_canvas)
    buffer.seek(0)
    return buffer
