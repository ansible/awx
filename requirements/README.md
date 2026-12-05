# Dependency Management

AWX's Python dependencies are managed with [uv](https://docs.astral.sh/uv/).

| File | What it is |
| --- | --- |
| `pyproject.toml` | **Input.** Direct dependencies (`[project].dependencies`), the `dev` and `mssql` dependency groups, and the git sources in `[tool.uv.sources]`. Edit this file. |
| `uv.lock` | Generated. The full resolution, including the commit each git dependency is pinned to. |
| `requirements.txt` | Generated with `uv export`. The base layer installed into the AWX venv, git dependencies included as `name @ git+...@<commit>`. |
| `requirements_dev.txt` | Generated. The `dev` group, pinned to the same versions as the base layer. |
| `requirements_mssql.txt` | Generated. The opt-in SQL Server layer (`mssql` group), installed on top of `requirements.txt`. |
| `requirements_tower_uninstall.txt` | Hand-maintained. Packages removed from the venv after install. |

Never edit the generated files by hand. `pyproject.toml` here is not the awx package (that is `setup.cfg` at the repo root); it only exists so uv can lock AWX's dependencies.

## Prerequisites

`uv` must be installed and on PATH, at the version in `required-version` in `pyproject.toml` or newer. The commands below can be run from any checkout; they don't need the awx container.

## How To Use

All commands are run from the repository root.

### Adding or changing a dependency

Edit `pyproject.toml`, then run:

`make update_requirements`

This runs `uv lock`, which keeps every existing pin unless the change requires moving it, and re-exports the `requirements*.txt` files. Commit `pyproject.toml`, `uv.lock` and the exported files together.

#### Upgrading Unpinned Dependency

If you require a new version of a dependency that does not have a pinned version
for a fix or feature, either pin a minimum version in `pyproject.toml` and run `make update_requirements`
(consider leaving a note), or upgrade just that package with:

`make update_requirements UV_LOCK_ARGS="--upgrade-package <name>"`

### Upgrading Dependencies

To upgrade everything to the newest versions allowed by `pyproject.toml`:

`make upgrade_requirements`

### Git dependencies

ansible-runner, django-ansible-base, awx-plugins-core, awx-plugins-interfaces and certifi (system-certifi)
are installed from git. `pyproject.toml` names the branch they track; `uv.lock` pins the exact commit,
so builds are reproducible. To move them to the newest commit on their branch:

`make bump_git_requirements`

The "Bump git requirements" workflow does this weekly and opens a pull request, so CI tests the new commits before they land.

### Checking for drift

`make check_requirements` fails if `uv.lock` doesn't match `pyproject.toml` or the exported files are out of date. CI runs it on pull requests that touch `requirements/`.

## Licenses and Source Files

If any library has a change to its license with the upgrade, then the license for that library
inside of `licenses` needs to be updated.

For libraries that have source distribution requirements (LGPL as an example),
a tarball of the library is kept along with the license.
To download the PyPI tarball, you can run this command:

```
pip download <pypi library name> -d licenses/ --no-binary :all: --no-deps
```

Make sure to delete the old tarball if it is an upgrade.

## UPGRADE BLOCKERs

Anything pinned in `pyproject.toml` involves additional manual work in
order to upgrade. Some information related to that work is outlined here.

### pip, setuptools and setuptools_scm, wheel, cython

If modifying these libraries make sure testing with the offline build is performed to confirm 
they are functionally working. Versions need to match the versions used in the pip bootstrapping
 step in the top-level Makefile.

Verify ansible-runner's build dependency doesn't conflict with the changes made.

### OPA-python-client
OPA-python-client v2.0.3+ requires urllib3 v2.5.0+ but has other compatibility issues that need investigation.

## djangorestframework
Upgrading to 3.16.1 introduced errors on the tests around CredentialInputSource. We have several
fields on that model set to default=null but in the serializer they're set to required: true which causes
a conflict.
