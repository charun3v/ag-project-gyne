"""Audit trail helpers for recording auth events and per-field old/new diffs."""
from core.models import AuditLog


def _serialize_audit_val(val):
    if val is None or val == '':
        return None
    return str(val)


def snapshot_fields(instance, field_names):
    """Capture a dictionary of current field values prior to applying edits."""
    if not instance or not instance.pk:
        return {}
    return {f: _serialize_audit_val(getattr(instance, f, None)) for f in field_names}


def log_field_changes(user, table_affected, record_ref, old_snap, instance, field_names, action=None, notes="", reason=None):
    """Write AuditLog rows with field_name, old_value, and new_value for modified fields."""
    username = getattr(user, 'username', '') or 'system'
    full_name = getattr(user, 'first_name', '') or ''
    is_insert = (action == 'INSERT') or not old_snap
    resolved_action = action or ('INSERT' if not old_snap else 'UPDATE')

    entries = []
    for f in field_names:
        old_v = old_snap.get(f)
        new_v = _serialize_audit_val(getattr(instance, f, None))
        if is_insert:
            if new_v is not None:
                entries.append(
                    AuditLog(
                        username=username,
                        full_name=full_name,
                        action='INSERT',
                        table_affected=table_affected,
                        record_ref=record_ref,
                        field_name=f,
                        old_value=None,
                        new_value=new_v,
                        notes=notes,
                        reason=reason,
                    )
                )
        elif old_v != new_v:
            entries.append(
                AuditLog(
                    username=username,
                    full_name=full_name,
                    action=resolved_action,
                    table_affected=table_affected,
                    record_ref=record_ref,
                    field_name=f,
                    old_value=old_v,
                    new_value=new_v,
                    notes=notes,
                    reason=reason,
                )
            )

    if entries:
        AuditLog.objects.bulk_create(entries)
    else:
        AuditLog.objects.create(
            username=username,
            full_name=full_name,
            action=resolved_action,
            table_affected=table_affected,
            record_ref=record_ref,
            notes=notes or "Record saved (no tracked field changes)",
            reason=reason,
        )


def log_auth_event(action, username, full_name="", notes=""):
    """Record LOGIN, LOGIN_FAIL, LOCKOUT, or LOGOUT into AuditLog."""
    AuditLog.objects.create(
        username=(username or '')[:100] or 'anonymous',
        full_name=(full_name or '')[:150],
        action=action,
        table_affected='tblUsers',
        record_ref=(username or '')[:100],
        notes=notes,
    )
