"""
Safety helper ensuring standalone root test/verification scripts run exclusively
against an ephemeral isolated Django test database rather than the live DB.
"""
from contextlib import contextmanager
import tempfile

from django.db import connection
from django.test.runner import DiscoverRunner
from django.test.utils import setup_test_environment, teardown_test_environment


@contextmanager
def isolated_test_database(load_lookups=False):
    """Creates and tears down an isolated test database, refusing to run on the live DB."""
    from django.core.management import call_command
    setup_test_environment()
    runner = DiscoverRunner(verbosity=0)
    old_config = runner.setup_databases()
    try:
        db_name = str(connection.settings_dict.get('NAME', ''))
        if 'db.sqlite3' in db_name and not db_name.startswith('file:memorydb'):
            raise RuntimeError(f"SAFETY ABORT: Refusing to run tests against live DB '{db_name}'!")
        if load_lookups:
            call_command('loaddata', 'reference_lookups', verbosity=0)
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp_backup_dir:
            yield tmp_backup_dir
    finally:
        runner.teardown_databases(old_config)
        teardown_test_environment()
