"""SQL Server test settings for the AWX suite (ANSTRAT-1887 / AAP-98734).

Usage: pytest --ds awx.main.tests.mssql_settings ...
Requires `make mssql` and `pip install -r requirements/requirements_mssql.txt`.
"""

import os

from awx.main.tests.settings_for_test import *  # noqa: F403

# "python_driver" selects mssql-python, which bundles its own SQL Server driver
# (mssql-python-odbc), so no system-wide "ODBC Driver 18 for SQL Server" install
# is required (the awx_devel image does not carry one). django-ansible-base's own
# test settings use the system driver instead ("driver": "ODBC Driver 18 for SQL Server").
_MSSQL_OPTIONS = {
    "python_driver": "mssql_python",
    "extra_params": "Encrypt=yes;TrustServerCertificate=yes",
}

DATABASES = {
    "default": {
        "ENGINE": "ansible_base.backends.mssql",
        "HOST": os.getenv("AWX_TEST_DB_HOST", "127.0.0.1"),
        "PORT": int(os.getenv("AWX_TEST_DB_PORT", "14433")),
        "NAME": os.getenv("AWX_TEST_DB_NAME", "master"),
        "USER": "sa",
        "PASSWORD": os.getenv("MSSQL_SA_PASSWORD", "YourStrong!Passw0rd"),
        "OPTIONS": _MSSQL_OPTIONS,
        "CONN_MAX_AGE": 0,
        "TEST": {"NAME": "test_awx_mssql"},
    },
}
