#!/usr/bin/env bash
# Runs the AWX test suite against the local SQL Server container (see `make mssql`).
# Executed inside a one-shot awx_devel container by the Makefile mssql-test target.
set -euo pipefail

dnf install -y -q unixODBC
pip install -q --only-binary :all: -r requirements/requirements_mssql.txt

# Register the MS ODBC driver library shipped by the mssql-python-odbc pip
# package with unixODBC, so pyodbc (used by dispatcherd's sql_server broker)
# can load "ODBC Driver 18 for SQL Server" without a system-wide driver
# install.
driver_lib=$(find /var/lib/awx/venv -path '*mssql_python_odbc/libs/linux/rhel*' -name 'libmsodbcsql*.so*' | head -1)
if [[ -z "${driver_lib}" ]]; then
    echo "ERROR: could not locate the MS ODBC driver library (mssql-python-odbc)" >&2
    exit 1
fi
cat > /etc/odbcinst.ini <<DRIVER_INI
[ODBC Driver 18 for SQL Server]
Description=Microsoft ODBC Driver 18 for SQL Server (pip mssql-python-odbc)
Driver=${driver_lib}
DRIVER_INI

# App initialization on a real backend reads awx.conf settings backed by the
# Setting model (e.g. get_auto_max_workers during dispatcherd config);
# PostgreSQL production has always done this, and the SQL Server suite
# exercises the same path. Scoped here (-W outranks filterwarnings in
# pytest.ini) so the repo-wide "error" filter still catches app-init database
# access regressions on the sqlite/PostgreSQL suites.
pytest -W "ignore:Accessing the database during app initialization:RuntimeWarning" \
    --ds awx.main.tests.mssql_settings "$@"
