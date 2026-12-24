"""Tests for the requirements hash tasks in awx/playbooks/project_update.yml.

The tasks "Find all requirements files" and "Build combined requirements hash"
are extracted from the real playbook and run with ansible-playbook against a
temporary project directory, so these tests break if the playbook changes in a
way that regresses the behavior.
"""

import json
import os
import shutil
import subprocess

import pytest
import yaml

PLAYBOOK = os.path.join(os.path.dirname(__file__), '..', '..', '..', '..', 'playbooks', 'project_update.yml')
HASH_TASKS = ('Find all requirements files', 'Build combined requirements hash')

needs_ansible = pytest.mark.skipif(shutil.which('ansible-playbook') is None, reason='ansible-playbook is not installed')


def _hash_tasks():
    with open(PLAYBOOK) as f:
        plays = yaml.safe_load(f)
    found = {}
    for play in plays:
        for task in play.get('tasks', []):
            for inner in task.get('block', []):
                if inner.get('name') in HASH_TASKS:
                    found[inner['name']] = inner
    assert set(found) == set(HASH_TASKS), f'Could not find {HASH_TASKS} in {PLAYBOOK}'
    return [found[name] for name in HASH_TASKS]


def _run_hash_tasks(tmp_path, project_path):
    """Run the hash tasks for project_path and return the resulting facts."""
    result_file = tmp_path / 'result.json'
    playbook = [
        {
            'hosts': 'localhost',
            'connection': 'local',
            'gather_facts': False,
            'vars': {'project_path': str(project_path)},
            'tasks': _hash_tasks()
            + [
                {
                    'name': 'Record facts',
                    'ansible.builtin.copy': {
                        'content': '{{ {"requirements_hash": requirements_hash, "has_requirements": has_requirements} | to_json }}',
                        'dest': str(result_file),
                    },
                }
            ],
        }
    ]
    playbook_file = tmp_path / 'play.yml'
    playbook_file.write_text(yaml.safe_dump(playbook))
    env = dict(os.environ, ANSIBLE_LOCALHOST_WARNING='False', ANSIBLE_INVENTORY_UNPARSED_WARNING='False', ANSIBLE_HOME=str(tmp_path / 'ansible_home'))
    proc = subprocess.run(['ansible-playbook', '-i', 'localhost,', str(playbook_file)], capture_output=True, text=True, env=env, cwd=str(tmp_path))
    assert proc.returncode == 0, proc.stdout + proc.stderr
    return json.loads(result_file.read_text())


def _project(tmp_path, name):
    path = tmp_path / name
    path.mkdir()
    return path


REQUIREMENTS = 'collections:\n  - name: community.general\n    version: 11.0.0\n'


class TestRequirementsHashPlaybook:
    def test_requirements_stat_follows_symlinks(self):
        """Without follow, stat of a symlink has no checksum and the hash task fails (AAP-106090)."""
        stat_task = _hash_tasks()[0]
        assert stat_task['ansible.builtin.stat']['follow'] is True


@needs_ansible
class TestRequirementsHash:
    def test_no_requirements_files(self, tmp_path):
        project = _project(tmp_path, 'project')
        facts = _run_hash_tasks(tmp_path, project)
        assert facts['has_requirements'] is False

    def test_regular_requirements_file(self, tmp_path):
        project = _project(tmp_path, 'project')
        (project / 'collections').mkdir()
        (project / 'collections' / 'requirements.yml').write_text(REQUIREMENTS)
        facts = _run_hash_tasks(tmp_path, project)
        assert facts['has_requirements'] is True
        assert len(facts['requirements_hash']) == 64

    def test_hash_changes_with_content(self, tmp_path):
        project = _project(tmp_path, 'project')
        (project / 'requirements.yml').write_text(REQUIREMENTS)
        first = _run_hash_tasks(tmp_path, project)
        (project / 'requirements.yml').write_text(REQUIREMENTS.replace('11.0.0', '11.1.0'))
        second = _run_hash_tasks(tmp_path, project)
        assert first['requirements_hash'] != second['requirements_hash']

    def test_symlinked_requirements_file(self, tmp_path):
        """collections/requirements.yml -> ../requirements.yml must not fail the sync (AAP-106090)."""
        project = _project(tmp_path, 'project')
        (project / 'requirements.yml').write_text(REQUIREMENTS)
        (project / 'collections').mkdir()
        (project / 'collections' / 'requirements.yml').symlink_to('../requirements.yml')
        facts = _run_hash_tasks(tmp_path, project)
        assert facts['has_requirements'] is True

    def test_symlink_target_change_changes_hash(self, tmp_path):
        project = _project(tmp_path, 'project')
        (project / 'requirements.yml').write_text(REQUIREMENTS)
        (project / 'collections').mkdir()
        (project / 'collections' / 'requirements.yml').symlink_to('../requirements.yml')
        first = _run_hash_tasks(tmp_path, project)
        (project / 'requirements.yml').write_text(REQUIREMENTS.replace('11.0.0', '11.1.0'))
        second = _run_hash_tasks(tmp_path, project)
        assert first['requirements_hash'] != second['requirements_hash']

    def test_broken_symlink_is_ignored(self, tmp_path):
        project = _project(tmp_path, 'project')
        (project / 'collections').mkdir()
        (project / 'collections' / 'requirements.yml').symlink_to('../does-not-exist.yml')
        facts = _run_hash_tasks(tmp_path, project)
        assert facts['has_requirements'] is False
