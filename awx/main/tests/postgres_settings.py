"""PostgreSQL migration tests: make test_migrations MIGRATION_TEST_SETTINGS=awx.main.tests.postgres_settings.

Connection settings are independent of the development server's database. Django
creates a separate test database; the configured user needs CREATEDB permission.
"""

import os

from awx.main.tests.settings_for_test import *  # noqa: F403

DATABASES = {
    'default': {
        'ENGINE': 'django.db.backends.postgresql',
        'HOST': os.getenv('AWX_TEST_DB_HOST', '127.0.0.1'),
        'PORT': os.getenv('AWX_TEST_DB_PORT', '5432'),
        'NAME': os.getenv('AWX_TEST_DB_NAME', 'awx_migrations'),
        'USER': os.getenv('AWX_TEST_DB_USER', 'awx'),
        'PASSWORD': os.getenv('AWX_TEST_DB_PASSWORD', 'awx'),
    },
}
