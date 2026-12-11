#!/usr/bin/env bash
# Runs the AWX test suite against the local SQL Server container (see `make mssql`).
# Executed inside a one-shot awx_devel container by the Makefile mssql-test target.
set -euo pipefail

dnf install -y -q unixODBC
pip install -q --only-binary :all: -r requirements/requirements_mssql.txt

# Register the MS ODBC driver (mssql-python-odbc pip wheel) with unixODBC so
# pyodbc can load "ODBC Driver 18 for SQL Server".
bash tools/scripts/register_msodbc_driver.sh

# The awx package metadata: dev containers normally get awx.egg-info from the
# entrypoint's `make awx-link` bootstrap; this script bypasses the entrypoint,
# so generate it when the mounted checkout has none (importlib.metadata lookups
# in awx.conf fail otherwise on freshly built images without an sdist install).
[[ -d "/awx_devel/awx.egg-info" ]] || python3 /awx_devel/tools/scripts/egg_info_dev > /dev/null

# App initialization on a real backend reads awx.conf settings backed by the
# Setting model (e.g. get_auto_max_workers during dispatcherd config); the
# app-init RuntimeWarning it trips is ignored in pytest.ini.
pytest --ds awx.main.tests.mssql_settings "$@"
