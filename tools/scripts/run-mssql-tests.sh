#!/usr/bin/env bash
# Runs the AWX test suite against the local SQL Server container (see `make mssql`).
# Executed inside a one-shot awx_devel container by the Makefile mssql-test target.
set -euo pipefail

dnf install -y -q unixODBC
pip install -q --only-binary :all: -r requirements/requirements_mssql.txt

# Register the MS ODBC driver (mssql-python-odbc pip wheel) with unixODBC so
# pyodbc can load "ODBC Driver 18 for SQL Server".
bash tools/scripts/register_msodbc_driver.sh

# App initialization on a real backend reads awx.conf settings backed by the
# Setting model (e.g. get_auto_max_workers during dispatcherd config); the
# app-init RuntimeWarning it trips is ignored in pytest.ini.
pytest --ds awx.main.tests.mssql_settings "$@"
