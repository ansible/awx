#!/bin/bash
set +x

# Move to the source directory so we can bootstrap
if [[ -f "/awx_devel/manage.py" ]]; then
    cd /awx_devel
else
    echo "Failed to find awx source tree, map your development tree volume"
fi

make awx-link

# AWX bootstrapping
make version_file

if [[ -n "$RUN_MIGRATIONS" ]]; then
    # wait for the database to be ready (connection facts come from the
    # compose environment for the mssql profile; postgres is the default)
    while ! nc -z "${DATABASE_HOST:-postgres}" "${DATABASE_PORT:-5432}"; do
        echo "Waiting for ${DATABASE_HOST:-postgres} to be ready to accept connections"; sleep 1;
    done;
    if [[ "${DATABASE_HOST:-}" == "mssql" ]]; then
        # Nothing provisions the dev database before the first migrate; the
        # SQL Server image only creates system databases at startup. Create
        # it idempotently against master.
        python3 - <<'PYEOF'
import os

import pyodbc

server = f"{os.environ['DATABASE_HOST']},{os.environ['DATABASE_PORT']}"
conn_str = (
    f"DRIVER={{ODBC Driver 18 for SQL Server}};SERVER={server};DATABASE=master;"
    f"UID={os.environ['DATABASE_USER']};PWD={os.environ['MSSQL_SA_PASSWORD']};"
    "Encrypt=yes;TrustServerCertificate=yes"
)
conn = pyodbc.connect(conn_str, autocommit=True)
dbname = os.environ['DATABASE_NAME']
conn.cursor().execute(f"IF DB_ID('{dbname}') IS NULL CREATE DATABASE [{dbname}]")
print(f"database {dbname} ready")
PYEOF
    fi
    make migrate
else
    wait-for-migrations
fi


# Make sure that the UI statifc file directory exists, if UI is not built yet put a placeholder file in it.
if [[ ! -d "/awx_devel/awx/ui/build/awx" ]]; then
    mkdir -p /awx_devel/awx/ui/build/awx
    cp /awx_devel/awx/ui/placeholder_index_awx.html /awx_devel/awx/ui/build/awx/index_awx.html
fi

if output=$(ANSIBLE_REVERSE_RESOURCE_SYNC=false awx-manage createsuperuser --noinput --username=admin --email=admin@localhost 2> /dev/null); then
    echo $output
fi
echo "Admin password: ${DJANGO_SUPERUSER_PASSWORD}"

# Configure awx-tui to connect to the local AWX instance
AWX_TUI_CONFIG_DIR="${HOME}/.config/awx-tui"
AWX_TUI_CONFIG_FILE="${AWX_TUI_CONFIG_DIR}/config.yaml"
mkdir -p "${AWX_TUI_CONFIG_DIR}"
python3 -c "
import yaml, os
config = {
    'instances': {
        'local': {
            'url': 'https://localhost:8043',
            'auth': {
                'method': 'password',
                'username': 'admin',
                'password': os.environ['DJANGO_SUPERUSER_PASSWORD'],
            },
            'verify_ssl': False,
        }
    }
}
with open('${AWX_TUI_CONFIG_FILE}', 'w') as f:
    yaml.dump(config, f, default_flow_style=False)
"
chmod 600 "${AWX_TUI_CONFIG_FILE}"

ANSIBLE_REVERSE_RESOURCE_SYNC=false awx-manage create_preload_data
awx-manage register_default_execution_environments

awx-manage provision_instance --hostname="$(hostname)" --node_type="$MAIN_NODE_TYPE"
awx-manage add_receptor_address --instance="$(hostname)" --address="$(hostname)" --port=2222 --canonical

awx-manage register_queue --queuename=controlplane --instance_percent=100
awx-manage register_queue --queuename=default --instance_percent=100

if [[ -n "$RUN_MIGRATIONS" ]]; then
    for (( i=1; i<$CONTROL_PLANE_NODE_COUNT; i++ )); do
        for (( j=i + 1; j<=$CONTROL_PLANE_NODE_COUNT; j++ )); do
            awx-manage register_peers "awx-$i" --peers "awx-$j"
        done
    done

    if [[ $EXECUTION_NODE_COUNT > 0 ]]; then
        HOP_INSTANCE="receptor-hop"
        awx-manage provision_instance --hostname="$HOP_INSTANCE" --node_type="hop"
        awx-manage add_receptor_address --instance="$HOP_INSTANCE" --address="$HOP_INSTANCE" --port=5555 --canonical
        awx-manage register_peers "$HOP_INSTANCE" --peers "awx-1"
        for (( e=1; e<=$EXECUTION_NODE_COUNT; e++ )); do
            awx-manage provision_instance --hostname="receptor-$e" --node_type="execution"
            awx-manage register_peers "receptor-$e" --peers "$HOP_INSTANCE"
        done
    fi
fi

# Create resource entries when using Minikube
if [[ -n "$MINIKUBE_CONTAINER_GROUP" ]]; then
    awx-manage shell < /awx_devel/tools/docker-compose-minikube/_sources/bootstrap_minikube.py
fi
