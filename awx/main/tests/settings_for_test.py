# Python
import sys
import uuid

try:
    import sqlean
except ImportError:
    pass
else:
    sys.modules['sqlite3'] = sqlean

# Load development settings for base variables.
from awx.settings.development import *  # NOQA

# Some things make decisions based on settings.SETTINGS_MODULE, so this is done for that
SETTINGS_MODULE = 'awx.settings.development'

# Use SQLite for unit tests instead of PostgreSQL.  If the lines below are
# commented out, Django will create the test_awx-dev database in PostgreSQL to
# run unit tests.
CACHES = {'default': {'BACKEND': 'django.core.cache.backends.locmem.LocMemCache', 'LOCATION': 'unique-{}'.format(str(uuid.uuid4()))}}
DATABASES = {
    'default': {
        # Use DAB's SQLite backend so bulk_create(ignore_conflicts=True) compiles to
        # ON CONFLICT DO NOTHING (skipping only uniqueness conflicts, matching PostgreSQL)
        # instead of the stock engine's INSERT OR IGNORE (which also swallows NOT NULL and
        # CHECK violations). Keeps RBAC/bulk-insert tests faithful to production semantics.
        'ENGINE': 'ansible_base.backends.sqlite3',
        'NAME': os.path.join(BASE_DIR, 'awx.sqlite3'),  # noqa
        'TEST': {
            # Test database cannot be :memory: for inventory tests.
            'NAME': os.path.join(BASE_DIR, 'awx_test.sqlite3')  # noqa
        },
    }
}
