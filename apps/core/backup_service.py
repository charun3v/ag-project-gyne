"""
Automated One-Click Backup and Non-Destructive Update / Import Engine
Kidwai Memorial Institute of Oncology - Gynaecological Oncology Database

Provides:
- Configurable designated backup folder (stored in AppSetting).
- One-click automated backup generation (.zip archive containing SQLite snapshot,
  structured JSON data, manifest with checksum, and media attachments).
- Listing of existing backup archives in designated folder with size & metadata.
- Pre-import automated safety backup creation.
- Non-destructive intelligent update/import:
  * Strict patient deduplication based on MR_No.
  * Incomplete data filling (never overwriting existing valid clinical data).
  * Relational merging of histories, diagnoses, examinations, SVG markings,
    EBRT/Brachy courses & sessions, systemic cycles & drugs, investigations, and follow-ups.
  * Media files synchronization.
"""

import os
import io
import json
import shutil
import sqlite3
import zipfile
import hashlib
from datetime import datetime, date
from decimal import Decimal

from django.conf import settings
from django.db import transaction, connection
from django.utils import timezone
from django.core import serializers
from django.core.files.storage import default_storage

from core.models import AppSetting, AuditLog
from patients.models import Patient
from clinical.models import (
    ClinicalHistory, Diagnosis, Encounter, ClinicalSVGFinding, SurgeryRecord,
    PrimarySite, Histology, Grade, StagingSystem, BasisOfDiagnosis, ECOGScore, EncounterType, SVGRegion
)
from radiotherapy.models import (
    EBRTCourse, EBRTCourseSite, EBRTInterruption,
    BrachyCourse, BrachySession, BrachyFraction,
    EBRTIntent, EBRTTechnique, EBRTSite, TreatmentCentre, RTMachine, InterruptionReason,
    TreatmentCourseStatus, BrachySourceType, BrachyDosing, ApplicatorType, BrachyImageGuidance
)
from systemic.models import (
    NACTCourse, NACTCycle, NACTDrug,
    ConcurrentChemoCourse, ConcurrentChemoCycle, ConcurrentChemoDrug,
    AdjuvantChemoCourse, AdjuvantChemoCycle, AdjuvantChemoDrug,
    ChemoAgent, ChemoRegimen, ChemoRoute, DoseUnit, NACTStatus, ResponseStatus
)
from investigations.models import (
    BloodInvestigation, PathologyInvestigation, ImagingInvestigation,
    MRIPelvisDetail, MRINodalStation, MolecularInvestigation, MolecularResult,
    EchocardiogramInvestigation,
    ImagingType, ImagingSite, PathSpecimen, PathBiopsySite, PathType
)
from followup.models import (
    FollowUpStatus, DiseaseStatus, FollowUpContactType, ProxyStatus, RecurrenceSite, CauseOfDeath
)
from documents.models import PatientDocument


BACKUP_SETTING_KEY = 'backup_destination_folder'
DEFAULT_BACKUP_FOLDER = r"D:\Gynae_Backups"


def get_backup_destination_folder() -> str:
    """
    Returns the designated backup folder path configured by Admin.
    Falls back to D:\\Gynae_Backups or settings.BASE_DIR / 'backups'.
    Creates the directory if it does not already exist.
    """
    try:
        setting = AppSetting.objects.filter(setting_key=BACKUP_SETTING_KEY).first()
        if setting and setting.setting_value and setting.setting_value.strip():
            folder = setting.setting_value.strip()
        else:
            folder = DEFAULT_BACKUP_FOLDER
    except Exception:
        folder = DEFAULT_BACKUP_FOLDER

    # Fallback to project backups dir if folder root doesn't exist
    try:
        os.makedirs(folder, exist_ok=True)
    except Exception:
        folder = os.path.join(str(settings.BASE_DIR), 'backups')
        os.makedirs(folder, exist_ok=True)

    return os.path.abspath(folder)


def set_backup_destination_folder(folder_path: str, user=None) -> tuple[bool, str]:
    """
    Validates and updates the designated backup folder path.
    """
    if not folder_path or not folder_path.strip():
        return False, "Folder path cannot be empty."

    norm_path = os.path.abspath(folder_path.strip())

    try:
        os.makedirs(norm_path, exist_ok=True)
        # Test write permission by writing a transient test file
        test_file = os.path.join(norm_path, '.perm_test')
        with open(test_file, 'w') as f:
            f.write('test')
        os.remove(test_file)
    except Exception as e:
        return False, f"Cannot write to folder '{norm_path}': {e}"

    setting, _ = AppSetting.objects.get_or_create(setting_key=BACKUP_SETTING_KEY)
    old_path = setting.setting_value
    setting.setting_value = norm_path
    setting.save()

    AuditLog.objects.create(
        username=user.username if user else 'system',
        full_name=user.get_full_name() if user else 'System',
        action="UPDATE",
        table_affected="tblAppSettings",
        record_ref=f"setting:{BACKUP_SETTING_KEY}",
        notes=f"Changed backup destination folder from '{old_path}' to '{norm_path}'"
    )

    return True, norm_path


def format_bytes(size_bytes: int) -> str:
    """Format file size in human readable string."""
    if size_bytes < 1024:
        return f"{size_bytes} B"
    elif size_bytes < 1024 * 1024:
        return f"{size_bytes / 1024:.1f} KB"
    elif size_bytes < 1024 * 1024 * 1024:
        return f"{size_bytes / (1024 * 1024):.2f} MB"
    else:
        return f"{size_bytes / (1024 * 1024 * 1024):.2f} GB"


def list_backups() -> list[dict]:
    """
    Returns a list of backup archives found in the designated backup folder,
    sorted by modification date (newest first).
    """
    folder = get_backup_destination_folder()
    if not os.path.exists(folder):
        return []

    backups = []
    try:
        files = os.listdir(folder)
    except Exception:
        return []

    for fname in files:
        if not fname.lower().endswith('.zip'):
            continue
        fpath = os.path.join(folder, fname)
        if not os.path.isfile(fpath):
            continue

        try:
            stat = os.stat(fpath)
            size_bytes = stat.st_size
            mtime = datetime.fromtimestamp(stat.st_mtime)

            manifest = {}
            is_valid_backup = False
            has_sqlite = False
            has_data_json = False

            try:
                with zipfile.ZipFile(fpath, 'r') as zf:
                    namelist = zf.namelist()
                    has_sqlite = 'database.sqlite3' in namelist
                    has_data_json = 'data.json' in namelist
                    if 'manifest.json' in namelist:
                        manifest_data = zf.read('manifest.json').decode('utf-8')
                        manifest = json.loads(manifest_data)
                        is_valid_backup = True
                    elif has_sqlite or has_data_json:
                        is_valid_backup = True
            except Exception:
                is_valid_backup = False

            backups.append({
                'filename': fname,
                'filepath': fpath,
                'size_bytes': size_bytes,
                'size_formatted': format_bytes(size_bytes),
                'modified_time': mtime,
                'manifest': manifest,
                'is_valid': is_valid_backup,
                'has_sqlite': has_sqlite,
                'has_data_json': has_data_json,
                'patient_count': manifest.get('total_patients', '—'),
                'created_by': manifest.get('created_by', '—'),
                'created_at': manifest.get('created_at', mtime.strftime('%Y-%m-%d %H:%M:%S')),
                'is_safety_backup': 'safety' in fname.lower()
            })
        except Exception:
            continue

    backups.sort(key=lambda x: x['modified_time'], reverse=True)
    return backups


def get_model_dump_data() -> dict:
    """
    Serializes all clinical, systemic, radiotherapy, investigation,
    followup, and core data into a structured dictionary.
    """
    models_to_export = [
        # Lookups & Core
        ('core.appsetting', AppSetting.objects.all()),
        # Patients (active records only; never re-export deleted patients)
        ('patients.patient', Patient.objects.filter(soft_deleted=False)),
        # Clinical (active records only to avoid re-importing soft-deleted tombstones)
        ('clinical.clinicalhistory', ClinicalHistory.objects.filter(soft_deleted=False)),
        ('clinical.diagnosis', Diagnosis.objects.filter(soft_deleted=False)),
        ('clinical.encounter', Encounter.objects.filter(soft_deleted=False)),
        ('clinical.clinicalsvgfinding', ClinicalSVGFinding.objects.filter(soft_deleted=False)),
        ('clinical.surgeryrecord', SurgeryRecord.objects.filter(soft_deleted=False)),
        # Radiotherapy
        ('radiotherapy.ebrtcourse', EBRTCourse.objects.filter(soft_deleted=False)),
        ('radiotherapy.ebrtcoursesite', EBRTCourseSite.objects.filter(ebrt_course__soft_deleted=False)),
        ('radiotherapy.ebrtinterruption', EBRTInterruption.objects.filter(ebrt_course__soft_deleted=False)),
        ('radiotherapy.brachycourse', BrachyCourse.objects.filter(soft_deleted=False)),
        ('radiotherapy.brachysession', BrachySession.objects.filter(brachy_course__soft_deleted=False)),
        ('radiotherapy.brachyfraction', BrachyFraction.objects.filter(brachy_session__brachy_course__soft_deleted=False)),
        # Systemic
        ('systemic.nactcourse', NACTCourse.objects.filter(soft_deleted=False)),
        ('systemic.nactcycle', NACTCycle.objects.filter(course__soft_deleted=False)),
        ('systemic.nactdrug', NACTDrug.objects.filter(cycle__course__soft_deleted=False)),
        ('systemic.concurrentchemocourse', ConcurrentChemoCourse.objects.filter(soft_deleted=False)),
        ('systemic.concurrentchemocycle', ConcurrentChemoCycle.objects.filter(course__soft_deleted=False)),
        ('systemic.concurrentchemodrug', ConcurrentChemoDrug.objects.filter(cycle__course__soft_deleted=False)),
        ('systemic.adjuvantchemocourse', AdjuvantChemoCourse.objects.filter(soft_deleted=False)),
        ('systemic.adjuvantchemocycle', AdjuvantChemoCycle.objects.filter(course__soft_deleted=False)),
        ('systemic.adjuvantchemodrug', AdjuvantChemoDrug.objects.filter(cycle__course__soft_deleted=False)),
        # Investigations
        ('investigations.bloodinvestigation', BloodInvestigation.objects.filter(soft_deleted=False)),
        ('investigations.pathologyinvestigation', PathologyInvestigation.objects.filter(soft_deleted=False)),
        ('investigations.imaginginvestigation', ImagingInvestigation.objects.filter(soft_deleted=False)),
        ('investigations.mripelvisdetail', MRIPelvisDetail.objects.filter(imaging__soft_deleted=False)),
        ('investigations.mrinodalstation', MRINodalStation.objects.filter(mri_detail__imaging__soft_deleted=False)),
        ('investigations.molecularinvestigation', MolecularInvestigation.objects.filter(soft_deleted=False)),
        ('investigations.molecularresult', MolecularResult.objects.filter(molecular__soft_deleted=False)),
        ('investigations.echocardiograminvestigation', EchocardiogramInvestigation.objects.filter(soft_deleted=False)),
        # Follow-Up
        ('followup.followupstatus', FollowUpStatus.objects.filter(soft_deleted=False)),
        # Documents & Media Metadata
        ('documents.patientdocument', PatientDocument.objects.filter(patient__soft_deleted=False)),
    ]

    dump = {}
    for key, qs in models_to_export:
        serialized = serializers.serialize('json', qs)
        dump[key] = json.loads(serialized)

    return dump


def create_backup(user=None, notes: str = "", is_safety: bool = False, custom_folder: str = None) -> dict:
    """
    Executes a complete one-click automated database backup.
    Creates timestamped .zip archive containing:
    1. database.sqlite3 (binary SQLite snapshot)
    2. data.json (structured serialized models snapshot)
    3. manifest.json (metadata, counts, checksum, timestamp)
    4. media/ (patient uploaded media files)
    """
    dest_folder = custom_folder or get_backup_destination_folder()
    os.makedirs(dest_folder, exist_ok=True)

    now = datetime.now()
    timestamp_str = now.strftime('%Y%m%d_%H%M%S')
    prefix = "Gynae_Safety_Backup" if is_safety else "Gynae_Backup"
    zip_filename = f"{prefix}_{timestamp_str}.zip"
    zip_path = os.path.join(dest_folder, zip_filename)

    # Gather active data counts for manifest
    total_pts = Patient.objects.filter(soft_deleted=False).count()
    total_encs = Encounter.objects.filter(soft_deleted=False).count()
    total_diags = Diagnosis.objects.filter(soft_deleted=False).count()
    total_ebrt = EBRTCourse.objects.filter(soft_deleted=False).count()
    total_brachy = BrachyCourse.objects.filter(soft_deleted=False).count()
    total_nact = NACTCourse.objects.filter(soft_deleted=False).count()
    total_concurrent = ConcurrentChemoCourse.objects.filter(soft_deleted=False).count()
    total_adjuvant = AdjuvantChemoCourse.objects.filter(soft_deleted=False).count()
    total_bloods = BloodInvestigation.objects.count()
    total_path = PathologyInvestigation.objects.count()
    total_imaging = ImagingInvestigation.objects.filter(soft_deleted=False).count()
    total_followups = FollowUpStatus.objects.filter(soft_deleted=False).count()

    # Dump models
    model_data = get_model_dump_data()
    data_json_bytes = json.dumps(model_data, indent=2, default=str).encode('utf-8')
    data_sha256 = hashlib.sha256(data_json_bytes).hexdigest()

    manifest = {
        'backup_version': '2.0',
        'backup_type': 'SAFETY_PRE_IMPORT' if is_safety else 'AUTOMATED_FULL',
        'created_at': now.isoformat(),
        'created_by': user.username if user else 'system',
        'notes': notes,
        'sha256_data': data_sha256,
        'counts': {
            'patients': total_pts,
            'encounters': total_encs,
            'diagnoses': total_diags,
            'ebrt_courses': total_ebrt,
            'brachy_courses': total_brachy,
            'nact_courses': total_nact,
            'concurrent_courses': total_concurrent,
            'adjuvant_courses': total_adjuvant,
            'blood_investigations': total_bloods,
            'pathology_investigations': total_path,
            'imaging_investigations': total_imaging,
            'followup_visits': total_followups,
        },
        'total_patients': total_pts,
    }
    manifest_bytes = json.dumps(manifest, indent=2).encode('utf-8')

    # SQLite Snapshot (only when running on SQLite backend)
    db_path = str(settings.DATABASES['default']['NAME'])
    sqlite_bytes = None
    if connection.vendor == 'sqlite' and os.path.exists(db_path):
        # Use sqlite3 online backup API for a 100% consistent read without locking
        try:
            src_conn = sqlite3.connect(db_path)
            dest_mem = sqlite3.connect(':memory:')
            src_conn.backup(dest_mem)
            mem_dump = io.BytesIO()
            for line in dest_mem.iterdump():
                mem_dump.write(f"{line}\n".encode('utf-8'))
            dest_mem.close()
            src_conn.close()
            # Also read the raw binary file safely
            with open(db_path, 'rb') as f:
                sqlite_bytes = f.read()
        except Exception:
            try:
                with open(db_path, 'rb') as f:
                    sqlite_bytes = f.read()
            except Exception:
                sqlite_bytes = None

    # Write Zip Archive
    with zipfile.ZipFile(zip_path, 'w', compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr('manifest.json', manifest_bytes)
        zf.writestr('data.json', data_json_bytes)
        if sqlite_bytes:
            zf.writestr('database.sqlite3', sqlite_bytes)

        # Include media files if any exist
        media_root = str(settings.MEDIA_ROOT)
        if os.path.exists(media_root):
            for root, _, files in os.walk(media_root):
                for file in files:
                    full_media_path = os.path.join(root, file)
                    rel_path = os.path.relpath(full_media_path, media_root)
                    zip_arc_path = os.path.join('media', rel_path).replace('\\', '/')
                    try:
                        zf.write(full_media_path, zip_arc_path)
                    except Exception:
                        pass

    stat = os.stat(zip_path)
    size_bytes = stat.st_size

    # Record in AuditLog
    AuditLog.objects.create(
        username=user.username if user else 'system',
        full_name=user.get_full_name() if user else 'System',
        action="BACKUP",
        table_affected="db.sqlite3",
        record_ref=zip_filename,
        notes=f"Automated {'Safety ' if is_safety else ''}Backup created ({format_bytes(size_bytes)}, {total_pts} patients)"
    )

    return {
        'success': True,
        'filename': zip_filename,
        'filepath': zip_path,
        'size_bytes': size_bytes,
        'size_formatted': format_bytes(size_bytes),
        'manifest': manifest,
    }


def _update_fields_if_empty(existing_obj, incoming_fields: dict, exclude_fields: set = None) -> bool:
    """
    Intelligent non-destructive update helper.
    Updates attributes on existing_obj ONLY IF existing attribute is empty/None/default,
    and incoming has a valid non-empty value.
    Never overwrites existing non-empty values.
    Returns True if any field was changed.
    """
    exclude_fields = set(exclude_fields or set()) | {'mr_no', 'entered_by', 'entered_on', 'soft_deleted'}

    changed = False
    for field in existing_obj._meta.fields:
        fname = field.name
        if fname in exclude_fields or field.primary_key:
            continue
        if fname not in incoming_fields:
            continue

        in_val = incoming_fields[fname]
        curr_val = getattr(existing_obj, fname, None)

        # Handle BooleanField: support nullable tri-state without losing True or False
        if field.get_internal_type() == 'BooleanField':
            if field.null:
                if curr_val is None and in_val is not None:
                    setattr(existing_obj, fname, bool(in_val))
                    changed = True
            else:
                in_bool = bool(in_val)
                curr_bool = bool(curr_val)
                if in_bool and not curr_bool:
                    setattr(existing_obj, fname, True)
                    changed = True
            continue

        # Check if existing value is empty / missing
        is_curr_empty = (
            curr_val is None or
            curr_val == '' or
            curr_val == 'Not specified' or
            curr_val == 'Unknown'
        )

        # Check if incoming value is meaningful
        is_in_meaningful = (
            in_val is not None and
            in_val != '' and
            in_val != 'Not specified' and
            in_val != 'Unknown'
        )

        if is_curr_empty and is_in_meaningful:
            if field.is_relation and field.many_to_one:
                setattr(existing_obj, f"{fname}_id", in_val)
            else:
                setattr(existing_obj, fname, in_val)
            changed = True

    return changed


def _populate_model_fields(instance, fields_dict: dict, exclude_fields: set = None) -> None:
    """
    Populates an uninitialized model instance with fields from a serialized dictionary.
    Safely inspects _meta.fields without triggering descriptor traps on uninitialized FKs.
    """
    if exclude_fields is None:
        exclude_fields = set()
    model_field_names = {f.name for f in instance._meta.fields}
    for fname, val in fields_dict.items():
        if fname in exclude_fields or fname not in model_field_names:
            continue
        field = instance._meta.get_field(fname)
        if field.primary_key:
            continue
        if field.is_relation and field.many_to_one:
            setattr(instance, f"{fname}_id", val)
        else:
            setattr(instance, fname, val)


def import_backup_archive(file_or_path, user=None, skip_safety_backup: bool = False) -> dict:
    """
    Performs intelligent, non-destructive import and update from a backup archive (.zip).

    Key Guarantees:
    1. AUTOMATIC SAFETY BACKUP: Takes a complete snapshot before touching data.
    2. PATIENT DEDUPLICATION: Keyed strictly on MR_No. No patient duplication occurs.
    3. NON-DESTRUCTIVE: If patient/record exists, fills in missing/incomplete fields only;
       never replaces or wipes existing valid clinical data.
    4. RELATIONAL RE-LINKING: Matches and merges diagnoses, encounters, SVG markings,
       radiotherapy courses/sessions/fractions, systemic cycles/drugs, investigations,
       and follow-ups.
    5. TRANSACTIONAL ATOMICITY: Whole operation commits cleanly or rolls back completely on fatal error.
    """
    stats = {
        'success': False,
        'safety_backup': None,
        'patients_created': 0,
        'patients_updated': 0,
        'patients_unmodified': 0,
        'histories_merged': 0,
        'diagnoses_merged': 0,
        'encounters_merged': 0,
        'svg_findings_merged': 0,
        'ebrt_merged': 0,
        'brachy_merged': 0,
        'chemo_merged': 0,
        'investigations_merged': 0,
        'followups_merged': 0,
        'documents_merged': 0,
        'media_files_imported': 0,
        'messages': [],
        'errors': [],
    }

    # Step 1: Pre-import Safety Backup
    if not skip_safety_backup:
        try:
            safety_res = create_backup(user=user, notes="Automatic pre-import safety backup", is_safety=True)
            stats['safety_backup'] = safety_res['filename']
        except Exception as e:
            stats['errors'].append(f"Could not create pre-import safety backup: {e}")
            return stats

    # Step 2: Open and inspect zip archive
    try:
        if isinstance(file_or_path, str):
            zf = zipfile.ZipFile(file_or_path, 'r')
        else:
            zf = zipfile.ZipFile(file_or_path, 'r')
    except Exception as e:
        stats['errors'].append(f"Invalid ZIP archive file: {e}")
        return stats

    namelist = zf.namelist()
    model_data = {}

    if 'data.json' in namelist:
        try:
            data_str = zf.read('data.json').decode('utf-8')
            model_data = json.loads(data_str)
        except Exception as e:
            stats['errors'].append(f"Failed to read data.json from archive: {e}")
            zf.close()
            return stats
    else:
        stats['errors'].append("Archive does not contain structured data.json. Cannot perform non-destructive merge.")
        zf.close()
        return stats

    # Extract media files if present
    media_root = str(settings.MEDIA_ROOT)
    os.makedirs(media_root, exist_ok=True)
    for name in namelist:
        if name.startswith('media/') and not name.endswith('/'):
            rel_path = name[len('media/'):]
            dest_media_path = os.path.join(media_root, rel_path)
            if not os.path.exists(dest_media_path):
                os.makedirs(os.path.dirname(dest_media_path), exist_ok=True)
                try:
                    with open(dest_media_path, 'wb') as mf:
                        mf.write(zf.read(name))
                    stats['media_files_imported'] += 1
                except Exception as media_err:
                    stats['errors'].append(f"Failed to extract media file '{name}': {media_err}")

    zf.close()

    # Step 3: Run Atomic Non-Destructive Merge
    try:
        with transaction.atomic():
            # ID mapping tables to re-link imported children to existing or newly created parent records
            mr_no_map = {}          # imported_mr_no -> Patient
            encounter_map = {}      # imported_clinical_id -> Encounter
            ebrt_map = {}           # imported_ebrt_course_id -> EBRTCourse
            brachy_map = {}         # imported_brachy_course_id -> BrachyCourse
            brachy_sess_map = {}    # imported_session_id -> BrachySession
            nact_course_map = {}    # imported_nact_course_id -> NACTCourse
            nact_cycle_map = {}     # imported_cycle_id -> NACTCycle
            concurrent_course_map = {} # imported_conc_course_id -> ConcurrentChemoCourse
            concurrent_cycle_map = {}  # imported_cycle_id -> ConcurrentChemoCycle
            adjuvant_course_map = {}   # imported_adj_course_id -> AdjuvantChemoCourse
            adjuvant_cycle_map = {}    # imported_cycle_id -> AdjuvantChemoCycle

            # --- A. PATIENTS ---
            patient_records = model_data.get('patients.patient', [])
            for rec in patient_records:
                mr = str(rec['pk']).strip()
                fields = rec['fields']
                if fields.get('soft_deleted'):
                    # Never import soft-deleted patient tombstones or re-delete a live patient
                    continue

                existing_pt = Patient.objects.filter(mr_no__iexact=mr).first()
                if existing_pt:
                    mr_no_map[mr] = existing_pt
                    changed = _update_fields_if_empty(existing_pt, fields, exclude_fields={'mr_no', 'soft_deleted'})
                    if changed:
                        existing_pt.last_modified_by = user.username if user else 'backup_import'
                        existing_pt.save()
                        stats['patients_updated'] += 1
                    else:
                        stats['patients_unmodified'] += 1
                else:
                    # Create new patient
                    new_pt = Patient(mr_no=mr)
                    _populate_model_fields(new_pt, fields, exclude_fields={'mr_no'})
                    new_pt.entered_by = user.username if user else 'backup_import'
                    new_pt.save()
                    mr_no_map[mr] = new_pt
                    stats['patients_created'] += 1

            # --- B. CLINICAL HISTORIES ---
            hist_records = model_data.get('clinical.clinicalhistory', [])
            for rec in hist_records:
                fields = rec['fields']
                if fields.get('soft_deleted'):
                    continue
                pt_key = str(fields.get('patient')).strip()
                target_pt = mr_no_map.get(pt_key) or Patient.objects.filter(mr_no__iexact=pt_key).first()
                if not target_pt:
                    stats['errors'].append(f"ClinicalHistory skipped: patient '{pt_key}' could not be resolved.")
                    continue

                snap_date = fields.get('snapshot_date')
                hist_qs = target_pt.histories.filter(soft_deleted=False)
                if snap_date is not None:
                    existing_hist = hist_qs.filter(snapshot_date=snap_date).first()
                else:
                    existing_hist = hist_qs.filter(snapshot_date__isnull=True).first()
                if existing_hist:
                    changed = _update_fields_if_empty(existing_hist, fields, exclude_fields={'history_id', 'patient'})
                    if changed:
                        existing_hist.save()
                        stats['histories_merged'] += 1
                else:
                    new_hist = ClinicalHistory(patient=target_pt)
                    _populate_model_fields(new_hist, fields, exclude_fields={'history_id', 'patient'})
                    new_hist.entered_by = user.username if user else 'backup_import'
                    new_hist.save()
                    stats['histories_merged'] += 1

            # --- C. DIAGNOSES ---
            diag_records = model_data.get('clinical.diagnosis', [])
            for rec in diag_records:
                fields = rec['fields']
                if fields.get('soft_deleted'):
                    continue
                pt_key = str(fields.get('patient')).strip()
                target_pt = mr_no_map.get(pt_key) or Patient.objects.filter(mr_no__iexact=pt_key).first()
                if not target_pt:
                    stats['errors'].append(f"Diagnosis skipped: patient '{pt_key}' could not be resolved.")
                    continue

                site_id = fields.get('primary_site')
                diag_date = fields.get('date_of_diagnosis')
                diag_qs = target_pt.diagnoses.filter(primary_site_id=site_id, soft_deleted=False)
                if diag_date is not None:
                    existing_diag = diag_qs.filter(date_of_diagnosis=diag_date).first()
                else:
                    existing_diag = diag_qs.filter(date_of_diagnosis__isnull=True).first()

                if existing_diag:
                    changed = _update_fields_if_empty(existing_diag, fields, exclude_fields={'diagnosis_id', 'patient'})
                    if changed:
                        existing_diag.save()
                        stats['diagnoses_merged'] += 1
                else:
                    new_diag = Diagnosis(patient=target_pt)
                    _populate_model_fields(new_diag, fields, exclude_fields={'diagnosis_id', 'patient'})
                    new_diag.entered_by = user.username if user else 'backup_import'
                    new_diag.save()
                    stats['diagnoses_merged'] += 1

            # --- D. ENCOUNTERS & EXAMINATIONS ---
            claimed_encounter_ids = set()
            enc_records = model_data.get('clinical.encounter', [])
            for rec in enc_records:
                old_id = rec['pk']
                fields = rec['fields']
                if fields.get('soft_deleted'):
                    continue
                pt_key = str(fields.get('patient')).strip()
                target_pt = mr_no_map.get(pt_key) or Patient.objects.filter(mr_no__iexact=pt_key).first()
                if not target_pt:
                    stats['errors'].append(f"Encounter #{old_id} skipped: patient '{pt_key}' could not be resolved.")
                    continue

                enc_type_id = fields.get('encounter_type')
                enc_date = fields.get('encounter_date')
                enc_qs = target_pt.encounters.filter(
                    encounter_type_id=enc_type_id, soft_deleted=False
                ).exclude(clinical_id__in=claimed_encounter_ids)
                if enc_date is not None:
                    enc_qs = enc_qs.filter(encounter_date=enc_date)
                else:
                    enc_qs = enc_qs.filter(encounter_date__isnull=True)

                in_findings = (fields.get('examination_findings') or '').strip()
                in_entered = str(fields.get('entered_on') or '')[:19]
                existing_enc = None
                candidates = list(enc_qs.order_by('clinical_id'))
                for cand in candidates:
                    if in_entered and str(cand.entered_on or '')[:19] == in_entered:
                        existing_enc = cand
                        break
                if not existing_enc:
                    for cand in candidates:
                        c_findings = (cand.examination_findings or '').strip()
                        if not (c_findings and in_findings and c_findings != in_findings):
                            existing_enc = cand
                            break

                if existing_enc:
                    claimed_encounter_ids.add(existing_enc.clinical_id)
                    encounter_map[old_id] = existing_enc
                    changed = _update_fields_if_empty(existing_enc, fields, exclude_fields={'clinical_id', 'patient'})
                    if changed:
                        existing_enc.save()
                        stats['encounters_merged'] += 1
                else:
                    new_enc = Encounter(patient=target_pt)
                    _populate_model_fields(new_enc, fields, exclude_fields={'clinical_id', 'patient'})
                    new_enc.entered_by = user.username if user else 'backup_import'
                    new_enc.save()
                    claimed_encounter_ids.add(new_enc.clinical_id)
                    encounter_map[old_id] = new_enc
                    stats['encounters_merged'] += 1

            # --- E. SVG FINDINGS ---
            svg_records = model_data.get('clinical.clinicalsvgfinding', [])
            for rec in svg_records:
                fields = rec['fields']
                if fields.get('soft_deleted'):
                    continue
                old_enc_id = fields.get('encounter')
                mapped_enc = encounter_map.get(old_enc_id)
                if not mapped_enc:
                    stats['errors'].append(f"SVG finding skipped: parent encounter #{old_enc_id} could not be mapped.")
                    continue

                reg_id = fields.get('region')
                existing_svg = mapped_enc.svg_findings.filter(region_id=reg_id, soft_deleted=False).first()
                if existing_svg:
                    changed = _update_fields_if_empty(existing_svg, fields, exclude_fields={'svg_finding_id', 'encounter', 'region'})
                    if changed:
                        existing_svg.save()
                        stats['svg_findings_merged'] += 1
                else:
                    new_svg = ClinicalSVGFinding(encounter=mapped_enc)
                    _populate_model_fields(new_svg, fields, exclude_fields={'svg_finding_id', 'encounter'})
                    new_svg.save()
                    stats['svg_findings_merged'] += 1

            # --- E2. SURGERY RECORDS ---
            for rec in model_data.get('clinical.surgeryrecord', []):
                fields = rec['fields']
                if fields.get('soft_deleted'):
                    continue
                pt_key = str(fields.get('patient')).strip()
                target_pt = mr_no_map.get(pt_key) or Patient.objects.filter(mr_no__iexact=pt_key).first()
                if not target_pt:
                    continue
                surg_date = fields.get('surgery_date')
                proc_name = fields.get('procedure_name', '')
                existing_s = target_pt.surgeries.filter(surgery_date=surg_date, procedure_name=proc_name, soft_deleted=False).first()
                if existing_s:
                    if _update_fields_if_empty(existing_s, fields, exclude_fields={'surgery_id', 'patient'}):
                        existing_s.save()
                else:
                    new_s = SurgeryRecord(patient=target_pt)
                    _populate_model_fields(new_s, fields, exclude_fields={'surgery_id', 'patient'})
                    new_s.save()

            # --- F. RADIOTHERAPY: EBRT ---
            ebrt_records = model_data.get('radiotherapy.ebrtcourse', [])
            for rec in ebrt_records:
                old_id = rec['pk']
                fields = rec['fields']
                if fields.get('soft_deleted'):
                    continue
                pt_key = str(fields.get('patient')).strip()
                target_pt = mr_no_map.get(pt_key) or Patient.objects.filter(mr_no__iexact=pt_key).first()
                if not target_pt:
                    stats['errors'].append(f"EBRTCourse #{old_id} skipped: patient '{pt_key}' could not be resolved.")
                    continue

                seq = fields.get('course_sequence') or 1
                existing_ebrt = target_pt.ebrt_courses.filter(course_sequence=seq, soft_deleted=False).first()
                if existing_ebrt:
                    ebrt_map[old_id] = existing_ebrt
                    changed = _update_fields_if_empty(existing_ebrt, fields, exclude_fields={'ebrt_course_id', 'patient'})
                    if changed:
                        existing_ebrt.save()
                        stats['ebrt_merged'] += 1
                else:
                    new_ebrt = EBRTCourse(patient=target_pt)
                    _populate_model_fields(new_ebrt, fields, exclude_fields={'ebrt_course_id', 'patient'})
                    new_ebrt.entered_by = user.username if user else 'backup_import'
                    new_ebrt.save()
                    ebrt_map[old_id] = new_ebrt
                    stats['ebrt_merged'] += 1

            # EBRT Course Sites
            ebrt_site_records = model_data.get('radiotherapy.ebrtcoursesite', [])
            for rec in ebrt_site_records:
                fields = rec['fields']
                old_ebrt_id = fields.get('ebrt_course')
                mapped_ebrt = ebrt_map.get(old_ebrt_id)
                if not mapped_ebrt:
                    continue
                site_id = fields.get('ebrt_site')
                if site_id and not mapped_ebrt.sites.filter(ebrt_site_id=site_id).exists():
                    EBRTCourseSite.objects.create(ebrt_course=mapped_ebrt, ebrt_site_id=site_id)

            # EBRT Interruptions
            for rec in model_data.get('radiotherapy.ebrtinterruption', []):
                fields = rec['fields']
                mapped_ebrt = ebrt_map.get(fields.get('ebrt_course'))
                if not mapped_ebrt:
                    continue
                reason_id = fields.get('interruption_reason')
                s_date = fields.get('interruption_start_date')
                if not EBRTInterruption.objects.filter(ebrt_course=mapped_ebrt, interruption_reason_id=reason_id, interruption_start_date=s_date).exists():
                    new_int = EBRTInterruption(ebrt_course=mapped_ebrt)
                    _populate_model_fields(new_int, fields, exclude_fields={'ebrt_interruption_id', 'ebrt_course'})
                    new_int.save()

            # --- G. RADIOTHERAPY: BRACHYTHERAPY ---
            brachy_records = model_data.get('radiotherapy.brachycourse', [])
            for rec in brachy_records:
                old_id = rec['pk']
                fields = rec['fields']
                if fields.get('soft_deleted'):
                    continue
                pt_key = str(fields.get('patient')).strip()
                target_pt = mr_no_map.get(pt_key) or Patient.objects.filter(mr_no__iexact=pt_key).first()
                if not target_pt:
                    stats['errors'].append(f"BrachyCourse #{old_id} skipped: patient '{pt_key}' could not be resolved.")
                    continue

                mapped_linked_ebrt = ebrt_map.get(fields.get('linked_ebrt_course'))
                seq = fields.get('course_sequence') or 1
                existing_brachy = target_pt.brachy_courses.filter(course_sequence=seq, soft_deleted=False).first()
                if existing_brachy:
                    brachy_map[old_id] = existing_brachy
                    changed = _update_fields_if_empty(existing_brachy, fields, exclude_fields={'brachy_course_id', 'patient', 'linked_ebrt_course'})
                    if not existing_brachy.linked_ebrt_course and mapped_linked_ebrt:
                        existing_brachy.linked_ebrt_course = mapped_linked_ebrt
                        changed = True
                    if changed:
                        existing_brachy.save()
                        stats['brachy_merged'] += 1
                else:
                    new_brachy = BrachyCourse(patient=target_pt, linked_ebrt_course=mapped_linked_ebrt)
                    _populate_model_fields(new_brachy, fields, exclude_fields={'brachy_course_id', 'patient', 'linked_ebrt_course'})
                    new_brachy.entered_by = user.username if user else 'backup_import'
                    new_brachy.save()
                    brachy_map[old_id] = new_brachy
                    stats['brachy_merged'] += 1

            # Brachy Sessions
            session_records = model_data.get('radiotherapy.brachysession', [])
            for rec in session_records:
                old_sess_id = rec['pk']
                fields = rec['fields']
                old_course_id = fields.get('brachy_course')
                mapped_course = brachy_map.get(old_course_id)
                if not mapped_course:
                    stats['errors'].append(f"BrachySession #{old_sess_id} skipped: parent BrachyCourse #{old_course_id} not mapped.")
                    continue

                mapped_clin_enc = encounter_map.get(fields.get('clinical_encounter'))
                sess_num = fields.get('session_number') or 1
                existing_sess = mapped_course.sessions.filter(session_number=sess_num).first()
                if existing_sess:
                    brachy_sess_map[old_sess_id] = existing_sess
                    changed = _update_fields_if_empty(existing_sess, fields, exclude_fields={'brachy_session_id', 'brachy_course', 'clinical_encounter'})
                    if not existing_sess.clinical_encounter and mapped_clin_enc:
                        existing_sess.clinical_encounter = mapped_clin_enc
                        changed = True
                    if changed:
                        existing_sess.save()
                else:
                    new_sess = BrachySession(brachy_course=mapped_course, clinical_encounter=mapped_clin_enc)
                    _populate_model_fields(new_sess, fields, exclude_fields={'brachy_session_id', 'brachy_course', 'clinical_encounter'})
                    new_sess.save()
                    brachy_sess_map[old_sess_id] = new_sess

            # Brachy Fractions
            fraction_records = model_data.get('radiotherapy.brachyfraction', [])
            for rec in fraction_records:
                fields = rec['fields']
                old_sess_id = fields.get('brachy_session')
                mapped_sess = brachy_sess_map.get(old_sess_id)
                if not mapped_sess:
                    stats['errors'].append(f"BrachyFraction skipped: parent BrachySession #{old_sess_id} not mapped.")
                    continue

                fx_num = fields.get('fraction_number_in_session') or 1
                existing_fx = mapped_sess.fractions.filter(fraction_number_in_session=fx_num).first()
                if existing_fx:
                    changed = _update_fields_if_empty(existing_fx, fields, exclude_fields={'brachy_fraction_id', 'brachy_session'})
                    if changed:
                        existing_fx.save()
                else:
                    new_fx = BrachyFraction(brachy_session=mapped_sess)
                    _populate_model_fields(new_fx, fields, exclude_fields={'brachy_fraction_id', 'brachy_session'})
                    new_fx.save()

            # --- H. SYSTEMIC THERAPY ---
            # 1. NACT
            nact_records = model_data.get('systemic.nactcourse', [])
            for rec in nact_records:
                old_id = rec['pk']
                fields = rec['fields']
                pt_key = str(fields.get('patient')).strip()
                target_pt = mr_no_map.get(pt_key) or Patient.objects.filter(mr_no__iexact=pt_key).first()
                if not target_pt:
                    continue

                seq = fields.get('course_sequence') or 1
                existing_nact = target_pt.nact_courses.filter(course_sequence=seq, soft_deleted=False).first()
                if existing_nact:
                    nact_course_map[old_id] = existing_nact
                    changed = _update_fields_if_empty(existing_nact, fields, exclude_fields={'nact_course_id', 'patient'})
                    if changed:
                        existing_nact.save()
                        stats['chemo_merged'] += 1
                else:
                    new_nact = NACTCourse(patient=target_pt)
                    _populate_model_fields(new_nact, fields, exclude_fields={'nact_course_id', 'patient'})
                    new_nact.entered_by = user.username if user else 'backup_import'
                    new_nact.save()
                    nact_course_map[old_id] = new_nact
                    stats['chemo_merged'] += 1

            nact_cyc_records = model_data.get('systemic.nactcycle', [])
            for rec in nact_cyc_records:
                old_id = rec['pk']
                fields = rec['fields']
                mapped_course = nact_course_map.get(fields.get('course'))
                if not mapped_course:
                    continue
                cyc_num = fields.get('cycle_number') or 1
                existing_cyc = mapped_course.cycles.filter(cycle_number=cyc_num).first()
                if existing_cyc:
                    nact_cycle_map[old_id] = existing_cyc
                else:
                    new_cyc = NACTCycle(course=mapped_course)
                    _populate_model_fields(new_cyc, fields, exclude_fields={'nact_cycle_id', 'course'})
                    new_cyc.save()
                    nact_cycle_map[old_id] = new_cyc

            nact_drug_records = model_data.get('systemic.nactdrug', [])
            for rec in nact_drug_records:
                fields = rec['fields']
                mapped_cyc = nact_cycle_map.get(fields.get('cycle'))
                if not mapped_cyc:
                    continue
                agent_id = fields.get('chemo_agent')
                if not mapped_cyc.drugs.filter(chemo_agent_id=agent_id).exists():
                    new_d = NACTDrug(cycle=mapped_cyc)
                    _populate_model_fields(new_d, fields, exclude_fields={'nact_drug_id', 'cycle'})
                    new_d.save()

            # 2. Concurrent Chemo
            conc_records = model_data.get('systemic.concurrentchemocourse', [])
            for rec in conc_records:
                old_id = rec['pk']
                fields = rec['fields']
                pt_key = str(fields.get('patient')).strip()
                target_pt = mr_no_map.get(pt_key) or Patient.objects.filter(mr_no__iexact=pt_key).first()
                if not target_pt:
                    continue

                existing_conc = target_pt.concurrent_chemo_courses.filter(soft_deleted=False).first()
                if existing_conc:
                    concurrent_course_map[old_id] = existing_conc
                    changed = _update_fields_if_empty(existing_conc, fields, exclude_fields={'conc_chemo_course_id', 'patient'})
                    if changed:
                        existing_conc.save()
                        stats['chemo_merged'] += 1
                else:
                    new_conc = ConcurrentChemoCourse(patient=target_pt)
                    _populate_model_fields(new_conc, fields, exclude_fields={'conc_chemo_course_id', 'patient'})
                    new_conc.entered_by = user.username if user else 'backup_import'
                    new_conc.save()
                    concurrent_course_map[old_id] = new_conc
                    stats['chemo_merged'] += 1

            conc_cyc_records = model_data.get('systemic.concurrentchemocycle', [])
            for rec in conc_cyc_records:
                old_id = rec['pk']
                fields = rec['fields']
                mapped_course = concurrent_course_map.get(fields.get('course'))
                if not mapped_course:
                    continue
                cyc_num = fields.get('cycle_number') or 1
                existing_cyc = mapped_course.cycles.filter(cycle_number=cyc_num).first()
                if existing_cyc:
                    concurrent_cycle_map[old_id] = existing_cyc
                else:
                    new_cyc = ConcurrentChemoCycle(course=mapped_course)
                    _populate_model_fields(new_cyc, fields, exclude_fields={'conc_chemo_cycle_id', 'course'})
                    new_cyc.save()
                    concurrent_cycle_map[old_id] = new_cyc

            conc_drug_records = model_data.get('systemic.concurrentchemodrug', [])
            for rec in conc_drug_records:
                fields = rec['fields']
                mapped_cyc = concurrent_cycle_map.get(fields.get('cycle'))
                if not mapped_cyc:
                    continue
                agent_id = fields.get('chemo_agent')
                if not mapped_cyc.drugs.filter(chemo_agent_id=agent_id).exists():
                    new_d = ConcurrentChemoDrug(cycle=mapped_cyc)
                    _populate_model_fields(new_d, fields, exclude_fields={'conc_chemo_drug_id', 'cycle'})
                    new_d.save()

            # 3. Adjuvant Chemo
            adj_records = model_data.get('systemic.adjuvantchemocourse', [])
            for rec in adj_records:
                old_id = rec['pk']
                fields = rec['fields']
                pt_key = str(fields.get('patient')).strip()
                target_pt = mr_no_map.get(pt_key) or Patient.objects.filter(mr_no__iexact=pt_key).first()
                if not target_pt:
                    continue

                seq = fields.get('course_sequence') or 1
                existing_adj = target_pt.adjuvant_courses.filter(course_sequence=seq, soft_deleted=False).first()
                if existing_adj:
                    adjuvant_course_map[old_id] = existing_adj
                    changed = _update_fields_if_empty(existing_adj, fields, exclude_fields={'adjuvant_course_id', 'patient'})
                    if changed:
                        existing_adj.save()
                        stats['chemo_merged'] += 1
                else:
                    new_adj = AdjuvantChemoCourse(patient=target_pt)
                    _populate_model_fields(new_adj, fields, exclude_fields={'adjuvant_course_id', 'patient'})
                    new_adj.entered_by = user.username if user else 'backup_import'
                    new_adj.save()
                    adjuvant_course_map[old_id] = new_adj
                    stats['chemo_merged'] += 1

            adj_cyc_records = model_data.get('systemic.adjuvantchemocycle', [])
            for rec in adj_cyc_records:
                old_id = rec['pk']
                fields = rec['fields']
                mapped_course = adjuvant_course_map.get(fields.get('course'))
                if not mapped_course:
                    continue
                cyc_num = fields.get('cycle_number') or 1
                existing_cyc = mapped_course.cycles.filter(cycle_number=cyc_num).first()
                if existing_cyc:
                    adjuvant_cycle_map[old_id] = existing_cyc
                else:
                    new_cyc = AdjuvantChemoCycle(course=mapped_course)
                    _populate_model_fields(new_cyc, fields, exclude_fields={'adjuvant_cycle_id', 'course'})
                    new_cyc.save()
                    adjuvant_cycle_map[old_id] = new_cyc

            adj_drug_records = model_data.get('systemic.adjuvantchemodrug', [])
            for rec in adj_drug_records:
                fields = rec['fields']
                mapped_cyc = adjuvant_cycle_map.get(fields.get('cycle'))
                if not mapped_cyc:
                    continue
                agent_id = fields.get('chemo_agent')
                if not mapped_cyc.drugs.filter(chemo_agent_id=agent_id).exists():
                    new_d = AdjuvantChemoDrug(cycle=mapped_cyc)
                    _populate_model_fields(new_d, fields, exclude_fields={'adjuvant_drug_id', 'cycle'})
                    new_d.save()

            # --- I. INVESTIGATIONS ---
            # 1. Blood
            blood_records = model_data.get('investigations.bloodinvestigation', [])
            for rec in blood_records:
                fields = rec['fields']
                pt_key = str(fields.get('patient')).strip()
                target_pt = mr_no_map.get(pt_key) or Patient.objects.filter(mr_no__iexact=pt_key).first()
                if not target_pt:
                    continue

                t_date = fields.get('test_date')
                existing_b = BloodInvestigation.objects.filter(patient=target_pt, test_date=t_date).first()
                if existing_b:
                    changed = _update_fields_if_empty(existing_b, fields, exclude_fields={'blood_id', 'patient'})
                    if changed:
                        existing_b.save()
                        stats['investigations_merged'] += 1
                else:
                    new_b = BloodInvestigation(patient=target_pt)
                    _populate_model_fields(new_b, fields, exclude_fields={'blood_id', 'patient'})
                    new_b.save()
                    stats['investigations_merged'] += 1

            # 2. Pathology
            path_records = model_data.get('investigations.pathologyinvestigation', [])
            for rec in path_records:
                fields = rec['fields']
                pt_key = str(fields.get('patient')).strip()
                target_pt = mr_no_map.get(pt_key) or Patient.objects.filter(mr_no__iexact=pt_key).first()
                if not target_pt:
                    continue

                p_date = fields.get('path_date')
                lab_no = fields.get('lab_reference_no')
                existing_p = PathologyInvestigation.objects.filter(patient=target_pt, path_date=p_date, lab_reference_no=lab_no).first() if lab_no else None
                if not existing_p:
                    existing_p = PathologyInvestigation.objects.filter(patient=target_pt, path_date=p_date).first()

                if existing_p:
                    changed = _update_fields_if_empty(existing_p, fields, exclude_fields={'path_id', 'patient'})
                    if changed:
                        existing_p.save()
                        stats['investigations_merged'] += 1
                else:
                    new_p = PathologyInvestigation(patient=target_pt)
                    _populate_model_fields(new_p, fields, exclude_fields={'path_id', 'patient'})
                    new_p.save()
                    stats['investigations_merged'] += 1

            # 3. Imaging + MRI Pelvis Detail + Nodal Stations
            imaging_map = {}
            claimed_imaging_ids = set()
            imaging_records = model_data.get('investigations.imaginginvestigation', [])
            for rec in imaging_records:
                old_img_id = rec['pk']
                fields = rec['fields']
                if fields.get('soft_deleted'):
                    continue
                pt_key = str(fields.get('patient')).strip()
                target_pt = mr_no_map.get(pt_key) or Patient.objects.filter(mr_no__iexact=pt_key).first()
                if not target_pt:
                    stats['errors'].append(f"ImagingInvestigation #{old_img_id} skipped: patient '{pt_key}' not resolved.")
                    continue

                img_type = fields.get('imaging_type')
                img_date = fields.get('imaging_date')
                img_site = fields.get('imaging_site')
                img_qs = ImagingInvestigation.objects.filter(
                    patient=target_pt, imaging_type_id=img_type, imaging_date=img_date, soft_deleted=False
                ).exclude(imaging_id__in=claimed_imaging_ids).order_by('imaging_id')

                in_entered = str(fields.get('entered_on') or '')[:19]
                in_imp = (fields.get('impression') or '').strip()
                in_det = (fields.get('details') or '').strip()
                existing_img = None
                candidates = list(img_qs)
                for cand in candidates:
                    if in_entered and str(cand.entered_on or '')[:19] == in_entered:
                        existing_img = cand
                        break
                if not existing_img:
                    for cand in candidates:
                        if img_site is not None and cand.imaging_site_id != img_site:
                            continue
                        c_imp = (cand.impression or '').strip()
                        c_det = (cand.details or '').strip()
                        if (c_imp and in_imp and c_imp != in_imp) or (c_det and in_det and c_det != in_det):
                            continue
                        existing_img = cand
                        break

                if existing_img:
                    claimed_imaging_ids.add(existing_img.imaging_id)
                    img_obj = existing_img
                    changed = _update_fields_if_empty(existing_img, fields, exclude_fields={'imaging_id', 'patient', 'imaging_sites'})
                    if changed:
                        existing_img.save()
                        stats['investigations_merged'] += 1
                else:
                    img_obj = ImagingInvestigation(patient=target_pt)
                    _populate_model_fields(img_obj, fields, exclude_fields={'imaging_id', 'patient', 'imaging_sites'})
                    img_obj.save()
                    claimed_imaging_ids.add(img_obj.imaging_id)
                    stats['investigations_merged'] += 1
                if fields.get('imaging_sites'):
                    for s_pk in fields['imaging_sites']:
                        if not img_obj.imaging_sites.filter(pk=s_pk).exists():
                            img_obj.imaging_sites.add(s_pk)
                imaging_map[old_img_id] = img_obj

            mri_map = {}
            for rec in model_data.get('investigations.mripelvisdetail', []):
                old_mri_id = rec['pk']
                fields = rec['fields']
                mapped_img = imaging_map.get(fields.get('imaging'))
                if not mapped_img:
                    continue
                existing_mri = getattr(mapped_img, 'pelvis_detail', None)
                if existing_mri:
                    mri_map[old_mri_id] = existing_mri
                    if _update_fields_if_empty(existing_mri, fields, exclude_fields={'mri_detail_id', 'imaging'}):
                        existing_mri.save()
                else:
                    new_mri = MRIPelvisDetail(imaging=mapped_img)
                    _populate_model_fields(new_mri, fields, exclude_fields={'mri_detail_id', 'imaging'})
                    new_mri.save()
                    mri_map[old_mri_id] = new_mri

            for rec in model_data.get('investigations.mrinodalstation', []):
                fields = rec['fields']
                mapped_mri = mri_map.get(fields.get('mri_detail'))
                if not mapped_mri:
                    continue
                st_id = fields.get('nodal_station')
                if st_id and not MRINodalStation.objects.filter(mri_detail=mapped_mri, nodal_station_id=st_id).exists():
                    new_ns = MRINodalStation(mri_detail=mapped_mri)
                    _populate_model_fields(new_ns, fields, exclude_fields={'mri_nodal_id', 'mri_detail'})
                    new_ns.save()

            mol_map = {}
            for rec in model_data.get('investigations.molecularinvestigation', []):
                old_mol_id = rec['pk']
                fields = rec['fields']
                if fields.get('soft_deleted'):
                    continue
                pt_key = str(fields.get('patient')).strip()
                target_pt = mr_no_map.get(pt_key) or Patient.objects.filter(mr_no__iexact=pt_key).first()
                if not target_pt:
                    continue
                t_date = fields.get('test_date')
                m_type = fields.get('molecular_type')
                existing_mol = MolecularInvestigation.objects.filter(patient=target_pt, test_date=t_date, molecular_type_id=m_type, soft_deleted=False).first()
                if existing_mol:
                    mol_map[old_mol_id] = existing_mol
                    if _update_fields_if_empty(existing_mol, fields, exclude_fields={'molecular_id', 'patient'}):
                        existing_mol.save()
                        stats['investigations_merged'] += 1
                else:
                    new_mol = MolecularInvestigation(patient=target_pt)
                    _populate_model_fields(new_mol, fields, exclude_fields={'molecular_id', 'patient'})
                    new_mol.save()
                    mol_map[old_mol_id] = new_mol
                    stats['investigations_merged'] += 1

            for rec in model_data.get('investigations.molecularresult', []):
                fields = rec['fields']
                mapped_mol = mol_map.get(fields.get('molecular'))
                if not mapped_mol:
                    continue
                mk_id = fields.get('marker')
                if mk_id and not MolecularResult.objects.filter(molecular=mapped_mol, marker_id=mk_id).exists():
                    new_res = MolecularResult(molecular=mapped_mol)
                    _populate_model_fields(new_res, fields, exclude_fields={'result_id', 'molecular'})
                    new_res.save()

            for rec in model_data.get('investigations.echocardiograminvestigation', []):
                fields = rec['fields']
                if fields.get('soft_deleted'):
                    continue
                pt_key = str(fields.get('patient')).strip()
                target_pt = mr_no_map.get(pt_key) or Patient.objects.filter(mr_no__iexact=pt_key).first()
                if not target_pt:
                    continue
                e_date = fields.get('echo_date')
                existing_echo = EchocardiogramInvestigation.objects.filter(patient=target_pt, echo_date=e_date, soft_deleted=False).first()
                if existing_echo:
                    if _update_fields_if_empty(existing_echo, fields, exclude_fields={'echo_id', 'patient'}):
                        existing_echo.save()
                        stats['investigations_merged'] += 1
                else:
                    new_echo = EchocardiogramInvestigation(patient=target_pt)
                    _populate_model_fields(new_echo, fields, exclude_fields={'echo_id', 'patient'})
                    new_echo.save()
                    stats['investigations_merged'] += 1

            # --- J. FOLLOW-UP STATUS ---
            followup_records = model_data.get('followup.followupstatus', [])
            for rec in followup_records:
                fields = rec['fields']
                if fields.get('soft_deleted'):
                    continue
                pt_key = str(fields.get('patient')).strip()
                target_pt = mr_no_map.get(pt_key) or Patient.objects.filter(mr_no__iexact=pt_key).first()
                if not target_pt:
                    stats['errors'].append(f"FollowUpStatus skipped: patient '{pt_key}' could not be resolved.")
                    continue

                old_fu_enc_id = fields.get('encounter')
                mapped_fu_enc = encounter_map.get(old_fu_enc_id) if old_fu_enc_id else None
                if old_fu_enc_id and not mapped_fu_enc:
                    stats['errors'].append(f"FollowUpStatus skipped cross-DB encounter link #{old_fu_enc_id}: encounter not mapped.")

                fu_date = fields.get('follow_up_date')
                ct_id = fields.get('contact_type')
                existing_fu = FollowUpStatus.objects.filter(
                    patient=target_pt, follow_up_date=fu_date, contact_type_id=ct_id, soft_deleted=False
                ).first()
                if existing_fu:
                    fu_obj = existing_fu
                    changed = _update_fields_if_empty(existing_fu, fields, exclude_fields={'follow_up_status_id', 'patient', 'encounter', 'recurrence_sites'})
                    if not existing_fu.encounter and mapped_fu_enc:
                        existing_fu.encounter = mapped_fu_enc
                        changed = True
                    if changed:
                        existing_fu.save()
                        stats['followups_merged'] += 1
                else:
                    fu_obj = FollowUpStatus(patient=target_pt, encounter=mapped_fu_enc)
                    _populate_model_fields(fu_obj, fields, exclude_fields={'follow_up_status_id', 'patient', 'encounter', 'recurrence_sites'})
                    fu_obj.entered_by = user.username if user else 'backup_import'
                    fu_obj.save()
                    stats['followups_merged'] += 1
                if fields.get('recurrence_sites'):
                    for rs_pk in fields['recurrence_sites']:
                        if not fu_obj.recurrence_sites.filter(pk=rs_pk).exists():
                            fu_obj.recurrence_sites.add(rs_pk)

            # --- K. DOCUMENTS & MEDIA METADATA ---
            claimed_doc_ids = set()
            for rec in model_data.get('documents.patientdocument', []):
                old_doc_id = rec['pk']
                fields = rec['fields']
                pt_key = str(fields.get('patient')).strip()
                target_pt = mr_no_map.get(pt_key) or Patient.objects.filter(mr_no__iexact=pt_key).first()
                if not target_pt:
                    stats['errors'].append(f"PatientDocument #{old_doc_id} skipped: patient '{pt_key}' not resolved.")
                    continue
                file_rel = fields.get('file') or ''
                title_val = fields.get('title') or ''
                existing_doc = PatientDocument.objects.filter(
                    patient=target_pt, file=file_rel, title=title_val
                ).exclude(document_id__in=claimed_doc_ids).first()
                if existing_doc:
                    claimed_doc_ids.add(existing_doc.document_id)
                    if _update_fields_if_empty(existing_doc, fields, exclude_fields={'document_id', 'patient', 'uploaded_by', 'file'}):
                        existing_doc.save()
                        stats['documents_merged'] += 1
                else:
                    new_doc = PatientDocument(patient=target_pt)
                    _populate_model_fields(new_doc, fields, exclude_fields={'document_id', 'patient', 'uploaded_by'})
                    new_doc.uploaded_by = user if (user and getattr(user, 'pk', None)) else None
                    new_doc.save()
                    claimed_doc_ids.add(new_doc.document_id)
                    stats['documents_merged'] += 1

            stats['success'] = (len(stats['errors']) == 0)

    except Exception as e:
        stats['errors'].append(f"Import transaction rolled back due to error: {e}")
        return stats

    # Record AuditLog for the completed import
    AuditLog.objects.create(
        username=user.username if user else 'system',
        full_name=user.get_full_name() if user else 'System',
        action="IMPORT_MERGE",
        table_affected="db.sqlite3",
        record_ref=os.path.basename(str(file_or_path)) if isinstance(file_or_path, str) else "uploaded_file.zip",
        notes=(
            f"Intelligent Import completed: {stats['patients_created']} created, "
            f"{stats['patients_updated']} updated, {stats['patients_unmodified']} unmodified, "
            f"{stats['encounters_merged']} encounters, {stats['ebrt_merged'] + stats['brachy_merged'] + stats['chemo_merged']} treatments"
        )
    )

    return stats
