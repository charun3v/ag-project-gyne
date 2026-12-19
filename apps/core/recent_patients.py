"""
Recent Patients Tracking Engine.
Tracks the most recent patient records opened by each user for a personalized dashboard worklist.
Ensures the main patient dashboard displays the 15 most recent patients accessed by the active user.
"""

from django.db import connection
from django.utils import timezone


def _actual_recent_table_name(cursor):
    tables = {t.lower(): t for t in connection.introspection.table_names(cursor)}
    return tables.get('tbluserrecentpatients')


def ensure_recent_patient_table():
    """Idempotently ensures tblUserRecentPatients table exists (SQLite and PostgreSQL safe)."""
    qn = connection.ops.quote_name
    with connection.cursor() as cursor:
        existing = _actual_recent_table_name(cursor)
        if existing:
            return existing

        table_qn = qn('tblUserRecentPatients')
        mr_qn = qn('MR_No')
        pt_table_qn = qn('tblPtDetails')
        if connection.vendor == 'postgresql':
            cursor.execute(f"""
                CREATE TABLE IF NOT EXISTS {table_qn} (
                    id SERIAL PRIMARY KEY,
                    user_id INTEGER NOT NULL REFERENCES auth_user(id) ON DELETE CASCADE,
                    {mr_qn} VARCHAR(64) NOT NULL REFERENCES {pt_table_qn}({mr_qn}) ON DELETE CASCADE,
                    last_accessed TIMESTAMP WITH TIME ZONE NOT NULL,
                    UNIQUE(user_id, {mr_qn})
                )
            """)
        else:
            cursor.execute(f"""
                CREATE TABLE IF NOT EXISTS {table_qn} (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL REFERENCES auth_user(id) ON DELETE CASCADE,
                    {mr_qn} VARCHAR(64) NOT NULL REFERENCES {pt_table_qn}({mr_qn}) ON DELETE CASCADE,
                    last_accessed DATETIME NOT NULL,
                    UNIQUE(user_id, {mr_qn})
                )
            """)
        return 'tblUserRecentPatients'


def record_patient_opened(user, mr_no):
    """
    Records or updates the timestamp when an authenticated user opens/accesses a patient record.
    Safe against non-existent patients, unauthenticated users, or database locks.
    """
    if not user or not getattr(user, 'is_authenticated', False) or not mr_no:
        return

    mr_str = str(mr_no).strip()
    if not mr_str:
        return

    try:
        from patients.models import Patient
        if not Patient.objects.filter(mr_no=mr_str).exists():
            return
        table_name = ensure_recent_patient_table()
        qn = connection.ops.quote_name
        cols = {
            c.name.lower(): c.name
            for c in connection.introspection.get_table_description(connection.cursor(), table_name)
        }
        mr_col = cols.get('mr_no', 'MR_No')
        now_val = timezone.now() if connection.vendor == 'postgresql' else timezone.now().strftime('%Y-%m-%d %H:%M:%S.%f')
        with connection.cursor() as cursor:
            cursor.execute(f"""
                INSERT INTO {qn(table_name)} (user_id, {qn(mr_col)}, last_accessed)
                VALUES (%s, %s, %s)
                ON CONFLICT(user_id, {qn(mr_col)}) DO UPDATE SET last_accessed = EXCLUDED.last_accessed
            """, [user.id, mr_str, now_val])
    except Exception:
        pass


def get_user_recent_mr_nos(user, limit=15):
    """
    Returns an ordered list of MR numbers for the most recent 15 patients opened by the specified user.
    If the user has opened fewer than 15 patients, backfills with the most recently registered
    non-deleted patients up to limit=15.
    """
    from patients.models import Patient

    table_name = ensure_recent_patient_table()
    qn = connection.ops.quote_name
    mr_nos = []

    if user and getattr(user, 'is_authenticated', False):
        try:
            with connection.cursor() as cursor:
                cols = {
                    c.name.lower(): c.name
                    for c in connection.introspection.get_table_description(cursor, table_name)
                }
                mr_col = cols.get('mr_no', 'MR_No')
                cursor.execute(f"""
                    SELECT {qn(mr_col)}
                    FROM {qn(table_name)}
                    WHERE user_id = %s
                    ORDER BY last_accessed DESC, id DESC
                    LIMIT %s
                """, [user.id, limit * 2])
                raw_mrs = [r[0] for r in cursor.fetchall()]
            if raw_mrs:
                active_set = set(
                    Patient.objects.filter(mr_no__in=raw_mrs, soft_deleted=False)
                    .values_list('mr_no', flat=True)
                )
                mr_nos = [m for m in raw_mrs if m in active_set][:limit]
        except Exception:
            mr_nos = []

    if len(mr_nos) < limit:
        needed = limit - len(mr_nos)
        try:
            backfill = list(
                Patient.objects.filter(soft_deleted=False)
                .exclude(mr_no__in=mr_nos)
                .order_by('-date_of_registration', '-entered_on')
                .values_list('mr_no', flat=True)[:needed]
            )
            mr_nos.extend(backfill)
        except Exception:
            pass

    return mr_nos[:limit]


class RecentPatientMiddleware:
    """
    Django middleware that intercepts any request where `mr_no` is present in view kwargs
    and automatically records the patient as opened by the current user.
    """
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        return self.get_response(request)

    def process_view(self, request, view_func, view_args, view_kwargs):
        if getattr(request, 'user', None) and request.user.is_authenticated:
            mr_no = view_kwargs.get('mr_no')
            if mr_no:
                record_patient_opened(request.user, mr_no)
        return None
