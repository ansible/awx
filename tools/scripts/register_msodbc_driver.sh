#!/usr/bin/env bash
# Register the MS ODBC driver library shipped by the mssql-python-odbc pip
# package with unixODBC, so pyodbc (used by dispatcherd's sql_server broker)
# can load "ODBC Driver 18 for SQL Server" without a system-wide driver
# install.
#
# Callers:
# - tools/scripts/run-mssql-tests.sh — test and CI containers
# - the awx image build (tools/ansible/roles/dockerfile/templates/Dockerfile.j2),
#   so every container that may run against SQL Server (wsrelay and the
#   dispatcherd broker in web and task pods) has the driver registered.
#
# Usage: register_msodbc_driver.sh [venv-root]   (default /var/lib/awx/venv,
# which is where the awx virtualenv lives both in the devel image and in the
# production image).
set -euo pipefail

VENV_ROOT="${1:-/var/lib/awx/venv}"

driver_lib=$(find "$VENV_ROOT" -path '*mssql_python_odbc/libs/linux/rhel*' -name 'libmsodbcsql*.so*' | head -1)
if [[ -z "${driver_lib}" ]]; then
    echo "ERROR: could not locate the MS ODBC driver library (mssql-python-odbc) under $VENV_ROOT" >&2
    exit 1
fi
cat > /etc/odbcinst.ini <<DRIVER_INI
[ODBC Driver 18 for SQL Server]
Description=Microsoft ODBC Driver 18 for SQL Server (pip mssql-python-odbc)
Driver=${driver_lib}
DRIVER_INI
echo "Registered ODBC Driver 18 for SQL Server: ${driver_lib}"
