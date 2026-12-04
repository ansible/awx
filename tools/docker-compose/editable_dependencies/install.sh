for file in `ls /editable_dependencies`; do
    echo "Installing $file"
    uv pip install --python /var/lib/awx/venv/awx/bin/python -e /editable_dependencies/$file
done
