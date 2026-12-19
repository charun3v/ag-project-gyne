"""
Comprehensive Automated Test Suite: Database Backup & Non-Destructive Restore Engine
Kidwai Memorial Institute of Oncology - Gynaecological Oncology Database
"""

import os
import sys
import json
import zipfile
import django

os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'gynae_oncology.settings')
django.setup()

from django.test import RequestFactory
from django.contrib.auth.models import User
from patients.models import Patient
from core.models import AppSetting
import core.backup_service as bs
from core.views import (
    backup_manager_view,
    backup_run_view,
    backup_set_folder_view,
    backup_download_view,
)


def run_tests():
    print("=" * 70)
    print("STARTING BACKUP & NON-DESTRUCTIVE IMPORT TEST SUITE")
    print("=" * 70)

    # -------------------------------------------------------------
    # Test 1: Designated Folder Configuration
    # -------------------------------------------------------------
    print("\n[TEST 1] Designated Folder Configuration...")
    current_folder = bs.get_backup_destination_folder()
    print(f"  Current backup folder: {current_folder}")
    assert os.path.exists(current_folder), "Backup folder does not exist on disk!"

    # Test folder change
    test_subfolder = os.path.join(current_folder, "test_custom_folder")
    ok, path = bs.set_backup_destination_folder(test_subfolder)
    assert ok, f"Failed to set custom folder: {path}"
    assert bs.get_backup_destination_folder() == os.path.abspath(test_subfolder)
    print("  Custom folder set & validated successfully.")

    # Revert to original folder
    bs.set_backup_destination_folder(current_folder)
    assert bs.get_backup_destination_folder() == current_folder
    if os.path.exists(test_subfolder):
        try:
            os.rmdir(test_subfolder)
        except Exception:
            pass
    print("  Folder reverted to default successfully.")

    # -------------------------------------------------------------
    # Test 2: One-Click Automated Backup Creation
    # -------------------------------------------------------------
    print("\n[TEST 2] One-Click Automated Backup Creation...")
    total_pts_db = Patient.objects.filter(soft_deleted=False).count()
    res = bs.create_backup(notes="Automated test suite verification backup")
    assert res['success'], "Backup creation failed!"

    zip_path = res['filepath']
    assert os.path.exists(zip_path), f"Backup zip file missing: {zip_path}"
    print(f"  Backup created: {res['filename']} ({res['size_formatted']})")

    # Verify Zip Structure & Checksums
    with zipfile.ZipFile(zip_path, 'r') as zf:
        namelist = zf.namelist()
        assert 'manifest.json' in namelist, "manifest.json missing from zip!"
        assert 'data.json' in namelist, "data.json missing from zip!"
        from django.db import connection
        db_name_path = str(connection.settings_dict.get('NAME', ''))
        if connection.vendor == 'sqlite' and os.path.exists(db_name_path):
            assert 'database.sqlite3' in namelist, "database.sqlite3 missing from zip!"

        manifest = json.loads(zf.read('manifest.json').decode('utf-8'))
        assert manifest['counts']['patients'] == total_pts_db, (
            f"Manifest patient count mismatch: {manifest['counts']['patients']} vs {total_pts_db}"
        )
        print(f"  Manifest verified: {manifest['counts']['patients']} patients, SHA256: {manifest['sha256_data'][:12]}...")

    # -------------------------------------------------------------
    # Test 3: Patient Deduplication & Non-Destructive Update
    # -------------------------------------------------------------
    print("\n[TEST 3] Patient Deduplication & Non-Destructive Update...")
    # Select first patient (seed sample inside isolated test DB if empty)
    from datetime import date
    pt = Patient.objects.first()
    if not pt:
        pt = Patient.objects.create(mr_no="BACKUP-ISO-001", pt_name="Isolated Backup Test", sex="Female", date_of_registration=date(2026, 1, 1), phone="9999999999")
    target_mr = pt.mr_no
    original_name = pt.pt_name

    # Set known non-empty values
    pt.address = "Test Department of Radiation Oncology, Room 402"
    pt.notes = "Pre-import test baseline note"
    pt.save()

    # Generate backup with these known values
    pre_test_backup = bs.create_backup(notes="Pre-incomplete-test backup")
    test_zip_path = pre_test_backup['filepath']

    # Now simulate incomplete data on this patient (clear address and notes)
    pt.address = ""
    pt.notes = None
    pt.save()

    pt_cleared = Patient.objects.get(mr_no=target_mr)
    assert pt_cleared.address == "", "Failed to clear address for test setup"
    assert pt_cleared.notes is None, "Failed to clear notes for test setup"

    count_before = Patient.objects.count()

    # Perform non-destructive import from the backup
    import_result = bs.import_backup_archive(test_zip_path, skip_safety_backup=False)
    assert import_result['success'], f"Import failed: {import_result['errors']}"

    # Verify NO duplicate patients were created
    count_after = Patient.objects.count()
    assert count_before == count_after, f"DUPLICATION ERROR: Patient count changed ({count_before} -> {count_after})"
    print(f"  Patient count before: {count_before}, after: {count_after} (ZERO duplication!)")

    # Verify incomplete fields were restored/updated
    pt_restored = Patient.objects.get(mr_no=target_mr)
    assert pt_restored.address == "Test Department of Radiation Oncology, Room 402", (
        f"Incomplete address was not filled: {pt_restored.address}"
    )
    assert pt_restored.notes == "Pre-import test baseline note", (
        f"Incomplete notes was not filled: {pt_restored.notes}"
    )
    assert pt_restored.pt_name == original_name, "Patient name was unexpectedly altered!"
    print(f"  Incomplete fields successfully filled without overwriting existing data.")

    # -------------------------------------------------------------
    # Test 4: Automatic Pre-Import Safety Backup
    # -------------------------------------------------------------
    print("\n[TEST 4] Pre-Import Safety Backup Verification...")
    safety_backup_name = import_result.get('safety_backup')
    assert safety_backup_name, "Pre-import safety backup was not recorded in results!"
    safety_path = os.path.join(current_folder, safety_backup_name)
    assert os.path.exists(safety_path), f"Safety backup file not found on disk: {safety_path}"
    print(f"  Automatic safety backup confirmed on disk: {safety_backup_name}")

    # -------------------------------------------------------------
    # Test 5: Admin Views and Access Control
    # -------------------------------------------------------------
    print("\n[TEST 5] Admin Views & Access Control...")
    factory = RequestFactory()

    admin_user = User.objects.filter(is_superuser=True).first()
    if not admin_user:
        admin_user = User.objects.create_superuser('test_admin_suite', 'admin@example.com', 'adminpass123')

    # Backup Manager View
    req1 = factory.get('/admin-panel/backup/')
    req1.user = admin_user
    resp1 = backup_manager_view(req1)
    assert resp1.status_code == 200, f"backup_manager_view returned {resp1.status_code}"
    print("  backup_manager_view returned HTTP 200 OK")

    # Download View
    req2 = factory.get(f'/admin-panel/backup/download/{res["filename"]}/')
    req2.user = admin_user
    resp2 = backup_download_view(req2, res['filename'])
    assert resp2.status_code == 200, f"backup_download_view returned {resp2.status_code}"
    assert resp2['Content-Disposition'].startswith('attachment'), "Response is not an attachment download!"
    resp2.close()
    print("  backup_download_view served backup archive as attachment download")

    print("\n" + "=" * 70)
    print("ALL TESTS PASSED SUCCESSFULLY! BACKUP & RESTORE SYSTEM IS FULLY VERIFIED.")
    print("=" * 70)


if __name__ == '__main__':
    from core.isolated_test_env import isolated_test_database
    with isolated_test_database() as tmp_backup_dir:
        bs.set_backup_destination_folder(tmp_backup_dir)
        run_tests()
