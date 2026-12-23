# Python
from collections import OrderedDict
import errno
import functools
import fcntl
import json
import logging
import os
from pathlib import Path
import shutil
import stat
import tarfile
import yaml
import tempfile
import traceback
import time
import urllib.parse as urlparse

# Django
from django.conf import settings

# Shared code for the AWX platform
from awx_plugins.interfaces._temporary_private_container_api import CONTAINER_ROOT, get_incontainer_path
from django.utils.translation import gettext_lazy as _
from rest_framework.exceptions import PermissionDenied

# Runner
import ansible_runner

# GitPython
import git
from gitdb.exc import BadName as BadGitName

# Dispatcherd
from dispatcherd.publish import task
from dispatcherd.utils import serialize_task

# AWX
from awx.main.dispatch import get_task_queuename
from awx.main.constants import (
    PRIVILEGE_ESCALATION_METHODS,
    STANDARD_INVENTORY_UPDATE_ENV,
    JOB_FOLDER_PREFIX,
    MAX_ISOLATED_PATH_COLON_DELIMITER,
    CONTAINER_VOLUMES_MOUNT_TYPES,
    HOST_FACTS_FIELDS,
)

SCM_REVISION_FILE = '.scm_revision'
from awx.main.models import (
    Instance,
    InventorySource,
    UnifiedJob,
    Job,
    AdHocCommand,
    ProjectUpdate,
    InventoryUpdate,
    SystemJob,
    JobEvent,
    ProjectUpdateEvent,
    InventoryUpdateEvent,
    AdHocCommandEvent,
    SystemJobEvent,
    build_safe_env,
)
from awx.main.tasks.callback import (
    RunnerCallback,
    RunnerCallbackForAdHocCommand,
    RunnerCallbackForInventoryUpdate,
    RunnerCallbackForProjectUpdate,
    RunnerCallbackForSystemJob,
)
from awx.main.tasks import host_map
from awx.main.tasks.policy import evaluate_policy
from awx.main.tasks.signals import with_signal_handling, signal_callback
from awx.main.tasks.receptor import AWXReceptorJob
from awx.main.tasks.facts import start_fact_cache, finish_fact_cache
from awx.main.tasks.system import update_smart_memberships_for_inventory, update_inventory_computed_fields, events_processed_hook
from awx.main.exceptions import AwxTaskError, PolicyEvaluationError, PostRunError, ReceptorNodeNotFound
from awx.main.utils.ansible import read_ansible_config
from awx.main.utils.safe_yaml import safe_dump, sanitize_jinja
from awx.main.utils.common import (
    update_scm_url,
    extract_ansible_vars,
    get_awx_version,
    create_partition,
    ScheduleWorkflowManager,
    ScheduleTaskManager,
    getattr_dne,
)
from awx.conf.license import get_license
from awx.main.utils.handlers import SpecialInventoryHandler
from awx.main.utils.update_model import NotOwner, update_model

# Django flags
from flags.state import flag_enabled

# Workload Identity
from ansible_base.lib.workload_identity.controller import AutomationControllerJobScope
from awx.main.utils.workload_identity import retrieve_workload_identity_jwt_with_claims

logger = logging.getLogger('awx.main.tasks.jobs')


def populate_claims_for_workload(unified_job) -> dict:
    """
    Extract JWT claims from a Controller workload for the aap_controller_automation_job scope.
    """

    claims = {
        AutomationControllerJobScope.CLAIM_JOB_ID: unified_job.id,
        AutomationControllerJobScope.CLAIM_JOB_NAME: unified_job.name,
        AutomationControllerJobScope.CLAIM_LAUNCH_TYPE: unified_job.launch_type,
    }

    # Related objects in the UnifiedJob model, applies to all job types
    # null cases are omitted because of OIDC
    if organization := getattr_dne(unified_job, 'organization'):
        claims[AutomationControllerJobScope.CLAIM_ORGANIZATION_NAME] = organization.name
        claims[AutomationControllerJobScope.CLAIM_ORGANIZATION_ID] = organization.id

    if ujt := getattr_dne(unified_job, 'unified_job_template'):
        claims[AutomationControllerJobScope.CLAIM_UNIFIED_JOB_TEMPLATE_NAME] = ujt.name
        claims[AutomationControllerJobScope.CLAIM_UNIFIED_JOB_TEMPLATE_ID] = ujt.id

    if instance_group := getattr_dne(unified_job, 'instance_group'):
        claims[AutomationControllerJobScope.CLAIM_INSTANCE_GROUP_NAME] = instance_group.name
        claims[AutomationControllerJobScope.CLAIM_INSTANCE_GROUP_ID] = instance_group.id

    # Related objects on concrete models, may not be valid for type of unified_job
    if inventory := getattr_dne(unified_job, 'inventory', None):
        claims[AutomationControllerJobScope.CLAIM_INVENTORY_NAME] = inventory.name
        claims[AutomationControllerJobScope.CLAIM_INVENTORY_ID] = inventory.id

    if execution_environment := getattr_dne(unified_job, 'execution_environment', None):
        claims[AutomationControllerJobScope.CLAIM_EXECUTION_ENVIRONMENT_NAME] = execution_environment.name
        claims[AutomationControllerJobScope.CLAIM_EXECUTION_ENVIRONMENT_ID] = execution_environment.id

    if project := getattr_dne(unified_job, 'project', None):
        claims[AutomationControllerJobScope.CLAIM_PROJECT_NAME] = project.name
        claims[AutomationControllerJobScope.CLAIM_PROJECT_ID] = project.id

    if jt := getattr_dne(unified_job, 'job_template', None):
        claims[AutomationControllerJobScope.CLAIM_JOB_TEMPLATE_NAME] = jt.name
        claims[AutomationControllerJobScope.CLAIM_JOB_TEMPLATE_ID] = jt.id

    # Only valid for job templates
    if hasattr(unified_job, 'playbook'):
        claims[AutomationControllerJobScope.CLAIM_PLAYBOOK_NAME] = unified_job.playbook

    # Not valid for inventory updates and system jobs
    if hasattr(unified_job, 'job_type'):
        claims[AutomationControllerJobScope.CLAIM_JOB_TYPE] = unified_job.job_type

    launched_by: dict = unified_job.launched_by
    if 'name' in launched_by:
        claims[AutomationControllerJobScope.CLAIM_LAUNCHED_BY_NAME] = launched_by['name']
    if 'id' in launched_by:
        claims[AutomationControllerJobScope.CLAIM_LAUNCHED_BY_ID] = launched_by['id']

    return claims


def retrieve_workload_identity_jwt(
    unified_job: UnifiedJob,
    audience: str,
    scope: str,
    workload_ttl_seconds: int | None = None,
) -> str:
    """Retrieve JWT token from workload claims.
    Raises:
        RuntimeError: if the workload identity client is not configured.
    """
    return retrieve_workload_identity_jwt_with_claims(
        populate_claims_for_workload(unified_job),
        audience,
        scope,
        workload_ttl_seconds,
    )


def with_path_cleanup(f):
    @functools.wraps(f)
    def _wrapped(self, *args, **kwargs):
        try:
            return f(self, *args, **kwargs)
        finally:
            for p in self.cleanup_paths:
                try:
                    if os.path.isdir(p):
                        shutil.rmtree(p, ignore_errors=True)
                    elif os.path.exists(p):
                        os.remove(p)
                except OSError:
                    logger.exception("Failed to remove tmp file: {}".format(p))
            self.cleanup_paths = []

    return _wrapped


@task(on_duplicate='queue_one', bind=True, queue=get_task_queuename)
def dispatch_waiting_jobs(binder):
    for uj in UnifiedJob.objects.filter(status='waiting', controller_node=settings.CLUSTER_HOST_ID).only('id', 'status', 'polymorphic_ctype', 'celery_task_id'):
        kwargs = uj.get_start_kwargs()
        if not kwargs:
            kwargs = {}
        binder.control('run', data={'task': serialize_task(uj._get_task_class()), 'args': [uj.id], 'kwargs': kwargs, 'uuid': uj.celery_task_id})
        UnifiedJob.objects.filter(pk=uj.pk, status='waiting').update(status='running', start_args='')


def _finalize_job_run(model, pk, runner_callback, status, extra_fields=None, owner_task_id=None, _required_status=None):
    """Commit terminal status, trigger notifications, and emit websocket status.

    Shared by BaseTask.run() (normal path) and adoption (reattach_to_work_unit path).
    Uses duck typing on the instance to schedule dependent task/workflow managers.

    With owner_task_id, nothing is written and NotOwner is raised if another task has
    taken the job over (adoption records its own task id in celery_task_id).

    _required_status: when set, the write is skipped and None is returned if the row's
    current status does not match. Both final status paths, BaseTask.run() and adoption,
    pass 'running', so a job that something else already ended, such as a reap, keeps that
    one terminal status and sends no second notification.
    """
    all_fields = runner_callback.get_delayed_update_fields()
    if extra_fields:
        all_fields.update(extra_fields)
    instance = update_model(model, pk, status=status, select_for_update=True, owner_task_id=owner_task_id, _required_status=_required_status, **all_fields)
    if not instance:
        return None
    if (instance.host_status_counts is not None) or (not runner_callback.wrapup_event_dispatched):
        events_processed_hook(instance)
    instance.websocket_emit_status(status)

    # Schedule dependent task/workflow managers via duck typing on the instance.
    # This works for all job types: Job, ProjectUpdate, InventoryUpdate, etc.
    instance.log_lifecycle("finalize_run")

    if hasattr(instance, 'unifiedjob_blocked_jobs') and instance.unifiedjob_blocked_jobs.exists():
        ScheduleTaskManager().schedule()

    if hasattr(instance, 'spawned_by_workflow') and instance.spawned_by_workflow:
        ScheduleWorkflowManager().schedule()

    # For jobs with inventory, schedule computed fields update (RunJob-specific finalization)
    if hasattr(instance, 'inventory_id') and instance.inventory_id:
        try:
            update_inventory_computed_fields.delay(instance.inventory_id)
        except Exception:
            logger.exception(f'{instance.log_format} Error scheduling inventory computed fields update')

    return instance


def env_flag_enabled(env, name):
    """Return True when env maps name to a common truthy string.

    Missing and unrecognized values are False (does not raise). Truthy spellings
    match distutils.util.strtobool: 1, true, yes, on, y, t.
    """
    return str(env.get(name, '')).strip().lower() in ('1', 'true', 'yes', 'on', 'y', 't')


class BaseTask(object):
    model = None
    event_model = None
    abstract = True
    callback_class = RunnerCallback

    def __init__(self):
        self.instance = None
        self.cleanup_paths = []
        self.update_attempts = int(getattr(settings, 'DISPATCHER_DB_DOWNTOWN_TOLLERANCE', settings.DISPATCHER_DB_DOWNTIME_TOLERANCE) / 5)
        self.runner_callback = self.callback_class(model=self.model)

    @functools.cached_property
    def _credentials(self):
        """
        Credentials for the task execution.
        Fetches credentials once using build_credentials_list() and stores
        them for the duration of the task to avoid redundant database queries.
        """
        credentials_list = self.build_credentials_list(self.instance)
        # Convert to list to prevent re-evaluation of QuerySet
        return list(credentials_list)

    def populate_workload_identity_tokens(self, additional_credentials=None):
        """
        Populate credentials with workload identity tokens.

        Sets the context on Credential objects that have input sources
        using compatible external credential types.
        """
        credentials = list(self._credentials)
        if additional_credentials:
            credentials.extend(additional_credentials)
        credential_input_sources = (
            (credential.context, src)
            for credential in credentials
            for src in credential.input_sources.all()
            if any(
                field.get('id') == 'workload_identity_token' and field.get('internal')
                for field in src.source_credential.credential_type.inputs.get('fields', [])
            )
        )
        for credential_ctx, input_src in credential_input_sources:
            if flag_enabled("FEATURE_OIDC_WORKLOAD_IDENTITY_ENABLED"):
                effective_timeout = self.get_instance_timeout(self.instance)
                workload_ttl = effective_timeout if effective_timeout else None
                try:
                    jwt = retrieve_workload_identity_jwt(
                        self.instance,
                        audience=input_src.source_credential.get_input('url'),
                        scope=AutomationControllerJobScope.name,
                        workload_ttl_seconds=workload_ttl,
                    )
                    # Store token keyed by input source PK, since a credential can have
                    # multiple input sources (one per field), each potentially with a different audience
                    credential_ctx[input_src.pk] = {"workload_identity_token": jwt}
                except Exception as e:
                    self.instance.job_explanation = (
                        f'Could not generate workload identity token for credential {input_src.source_credential.name} used in this job. Error:\n{e}'
                    )
                    self.instance.status = 'error'
                    self.instance.save()
            else:
                self.instance.job_explanation = (
                    f'Flag FEATURE_OIDC_WORKLOAD_IDENTITY_ENABLED is not enabled, required for credential {input_src.source_credential.name} used in this job.'
                )
                self.instance.status = 'error'
                self.instance.save()

    def update_model(self, pk, _attempt=0, **updates):
        return update_model(self.model, pk, _attempt=0, _max_attempts=self.update_attempts, **updates)

    def write_private_data_file(self, private_data_dir, file_name, data, sub_dir=None, file_permissions=0o600):
        base_path = private_data_dir
        if sub_dir:
            base_path = os.path.join(private_data_dir, sub_dir)
            os.makedirs(base_path, mode=0o700, exist_ok=True)

        # If we got a file name create it, otherwise we want a temp file
        if file_name:
            file_path = os.path.join(base_path, file_name)
        else:
            handle, file_path = tempfile.mkstemp(dir=base_path)
            os.close(handle)

        file = Path(file_path)
        file.touch(mode=file_permissions, exist_ok=True)
        with open(file_path, 'w') as f:
            f.write(data)
        return file_path

    def get_path_to(self, *args):
        """
        Return absolute path relative to this file.
        """
        return os.path.abspath(os.path.join(os.path.dirname(__file__), *args))

    def build_execution_environment_params(self, instance, private_data_dir):
        """
        Return params structure to be executed by the container runtime
        """
        if settings.IS_K8S and instance.instance_group.is_container_group:
            return {}

        image = instance.execution_environment.image
        params = {
            "container_image": image,
            "process_isolation": True,
            "process_isolation_executable": "podman",  # need to provide, runner enforces default via argparse
            "container_options": ['--user=root'],
        }

        if settings.DEFAULT_CONTAINER_RUN_OPTIONS:
            params['container_options'].extend(settings.DEFAULT_CONTAINER_RUN_OPTIONS)

        if instance.execution_environment.credential:
            cred = instance.execution_environment.credential
            if all([cred.has_input(field_name) for field_name in ('host', 'username', 'password')]):
                host = cred.get_input('host')
                username = cred.get_input('username')
                password = cred.get_input('password')
                verify_ssl = cred.get_input('verify_ssl')
                params['container_auth_data'] = {'host': host, 'username': username, 'password': password, 'verify_ssl': verify_ssl}
            else:
                raise RuntimeError('Please recheck that your host, username, and password fields are all filled.')

        pull = instance.execution_environment.pull
        if pull:
            params['container_options'].append(f'--pull={pull}')

        if settings.AWX_ISOLATION_SHOW_PATHS:
            params['container_volume_mounts'] = []
            for this_path in settings.AWX_ISOLATION_SHOW_PATHS:
                # Verify if a mount path and SELinux context has been passed
                # Using z allows the dir to be mounted by multiple containers
                # Uppercase Z restricts access (in weird ways) to 1 container at a time
                if this_path.count(':') == MAX_ISOLATED_PATH_COLON_DELIMITER:
                    src, dest, mount_option = this_path.split(':')

                    # mount_option validation via performed via API, but since this can be overriden via settings.py
                    if mount_option not in CONTAINER_VOLUMES_MOUNT_TYPES:
                        mount_option = 'z'
                        logger.warning(f'The path {this_path} has volume mount type {mount_option} which is not supported. Using "z" instead.')

                    params['container_volume_mounts'].append(f'{src}:{dest}:{mount_option}')
                elif this_path.count(':') == MAX_ISOLATED_PATH_COLON_DELIMITER - 1:
                    src, dest = this_path.split(':')
                    params['container_volume_mounts'].append(f'{src}:{dest}:z')
                else:
                    params['container_volume_mounts'].append(f'{this_path}:{this_path}:z')
        return params

    def build_private_data(self, instance, private_data_dir):
        """
        Return SSH private key data (only if stored in DB as ssh_key_data).
        Return structure is a dict of the form:
        """

    def build_private_data_dir(self, instance):
        """
        Create a temporary directory for job-related files.
        """
        path = tempfile.mkdtemp(prefix=JOB_FOLDER_PREFIX % instance.pk, dir=settings.AWX_ISOLATION_BASE_PATH)
        os.chmod(path, stat.S_IRUSR | stat.S_IWUSR | stat.S_IXUSR)
        if settings.AWX_CLEANUP_PATHS:
            self.cleanup_paths.append(path)
        # We will write files in these folders later
        for subfolder in ('inventory', 'env'):
            runner_subfolder = os.path.join(path, subfolder)
            if not os.path.exists(runner_subfolder):
                os.mkdir(runner_subfolder)
        return path

    def build_project_dir(self, instance, private_data_dir):
        """
        Create the ansible-runner project subdirectory. In many cases this is the source checkout.
        In cases that do not even need the source checkout, we create an empty dir to be the workdir.
        """
        project_dir = os.path.join(private_data_dir, 'project')
        if not os.path.exists(project_dir):
            os.mkdir(project_dir)

    def build_private_data_files(self, instance, private_data_dir):
        """
        Creates temporary files containing the private data.
        Returns a dictionary i.e.,

        {
            'credentials': {
                <awx.main.models.Credential>: '/path/to/decrypted/data',
                <awx.main.models.Credential>: '/path/to/decrypted/data',
                ...
            },
            'certificates': {
                <awx.main.models.Credential>: /path/to/signed/ssh/certificate,
                <awx.main.models.Credential>: /path/to/signed/ssh/certificate,
                ...
            }
        }
        """
        private_data = self.build_private_data(instance, private_data_dir)
        private_data_files = {'credentials': {}}
        ssh_key_data = None
        if private_data is not None:
            for credential, data in private_data.get('credentials', {}).items():
                # OpenSSH formatted keys must have a trailing newline to be
                # accepted by ssh-add.
                if 'OPENSSH PRIVATE KEY' in data and not data.endswith('\n'):
                    data += '\n'
                # For credentials used with ssh-add, write to a named pipe which
                # will be read then closed, instead of leaving the SSH key on disk.
                if credential and credential.credential_type.namespace in ('ssh', 'scm'):
                    ssh_key_data = data
                # Ansible network modules do not yet support ssh-agent.
                # Instead, ssh private key file is explicitly passed via an
                # env variable.
                else:
                    private_data_files['credentials'][credential] = self.write_private_data_file(private_data_dir, None, data, sub_dir='env')
            for credential, data in private_data.get('certificates', {}).items():
                self.write_private_data_file(private_data_dir, 'ssh_key_data-cert.pub', data, sub_dir=os.path.join('artifacts', str(self.instance.id)))

        # Copy vendor collections to private_data_dir for indirect node counting
        # This makes external query files available to the callback plugin in EEs
        if settings.INDIRECT_NODE_COUNTING_ENABLED:
            vendor_src = '/var/lib/awx/vendor_collections'
            vendor_dest = os.path.join(private_data_dir, 'vendor_collections')
            if os.path.exists(vendor_src):
                try:
                    shutil.copytree(vendor_src, vendor_dest)
                    logger.debug(f"Copied vendor collections from {vendor_src} to {vendor_dest}")
                except Exception as e:
                    logger.warning(f"Failed to copy vendor collections: {e}")

        return private_data_files, ssh_key_data

    def build_passwords(self, instance, runtime_passwords):
        """
        Build a dictionary of passwords for responding to prompts.
        """
        return {
            'yes': 'yes',
            'no': 'no',
            '': '',
        }

    def build_extra_vars_file(self, instance, private_data_dir):
        """
        Build ansible yaml file filled with extra vars to be passed via -e@file.yml
        """

    def _write_extra_vars_file(self, private_data_dir, vars, safe_dict={}):
        if settings.ALLOW_JINJA_IN_EXTRA_VARS == 'always':
            content = yaml.safe_dump(vars)
        else:
            content = safe_dump(vars, safe_dict)
        return self.write_private_data_file(private_data_dir, 'extravars', content, sub_dir='env')

    def build_env(self, instance, private_data_dir, private_data_files=None):
        """
        Build environment dictionary for ansible-playbook.
        """
        env = {}
        # Add ANSIBLE_* settings to the subprocess environment.
        for attr in dir(settings):
            if attr == attr.upper() and attr.startswith('ANSIBLE_') and not attr.startswith('ANSIBLE_BASE_'):
                if attr == 'ANSIBLE_STANDARD_SETTINGS_FILES':
                    continue  # special case intended only for dynaconf use
                env[attr] = str(getattr(settings, attr))
        # Also set environment variables configured in AWX_TASK_ENV setting.
        for key, value in settings.AWX_TASK_ENV.items():
            env[key] = str(value)

        env['AWX_PRIVATE_DATA_DIR'] = private_data_dir

        if self.instance.execution_environment is None:
            raise RuntimeError(f'The {self.model.__name__} could not run because there is no Execution Environment.')

        return env

    def write_inventory_file(self, inventory, private_data_dir, file_name, script_params):
        """Write the inventory script file and record its host map on the callback.

        The map is built from the script_data being written, so the callback does not fetch
        its own copy, which is what the adoption path has to do.
        """
        script_data = inventory.get_script_data(**script_params)
        self.runner_callback.host_map = host_map.host_map_from(script_data)
        file_content = '#! /usr/bin/env python3\n# -*- coding: utf-8 -*-\nprint(%r)\n' % json.dumps(script_data)
        return self.write_private_data_file(private_data_dir, file_name, file_content, sub_dir='inventory', file_permissions=0o700)

    def build_inventory(self, instance, private_data_dir):
        return self.write_inventory_file(instance.inventory, private_data_dir, 'hosts', host_map.script_params(instance))

    def build_args(self, instance, private_data_dir, passwords):
        raise NotImplementedError

    def write_args_file(self, private_data_dir, args):
        return self.write_private_data_file(private_data_dir, 'cmdline', ansible_runner.utils.args2cmdline(*args), sub_dir='env')

    def build_credentials_list(self, instance):
        return []

    def get_instance_timeout(self, instance):
        """Return the effective job timeout in seconds."""
        global_timeout_setting_name = instance._global_timeout_setting()
        if global_timeout_setting_name:
            global_timeout = getattr(settings, global_timeout_setting_name, 0)
            local_timeout = getattr(instance, 'timeout', 0)
            job_timeout = global_timeout if local_timeout == 0 else local_timeout
            job_timeout = 0 if local_timeout < 0 else job_timeout
        else:
            job_timeout = 0
        return job_timeout

    def get_password_prompts(self, passwords={}):
        """
        Return a dictionary where keys are strings or regular expressions for
        prompts, and values are password lookup keys (keys that are returned
        from build_passwords).
        """
        return OrderedDict()

    def create_expect_passwords_data_struct(self, password_prompts, passwords):
        expect_passwords = {}
        for k, v in password_prompts.items():
            expect_passwords[k] = passwords.get(v, '') or ''
        return expect_passwords

    def release_lock(self, project):
        if getattr(self, 'lock_fd', None) is None:
            return  # never taken, e.g. post_run_hook run by an adopter that skipped pre_run_hook
        try:
            fcntl.lockf(self.lock_fd, fcntl.LOCK_UN)
        except IOError as e:
            logger.error("I/O error({0}) while trying to release lock file [{1}]: {2}".format(e.errno, project.get_lock_file(), e.strerror))
            os.close(self.lock_fd)
            raise

        os.close(self.lock_fd)
        self.lock_fd = None

    def acquire_lock(self, project, unified_job_id=None, exclusive=True):
        """Acquire a file lock on the project's local source tree.

        Uses LOCK_EX (exclusive) when the tree will be modified, or LOCK_SH (shared)
        when only reading (e.g. copying). Polls until the lock is granted, checking
        for cancellation on each iteration.
        """
        if not os.path.exists(settings.PROJECTS_ROOT):
            os.mkdir(settings.PROJECTS_ROOT)

        lock_path = project.get_lock_file()
        if lock_path is None:
            # If from migration or someone blanked local_path for any other reason, recoverable by save
            project.save()
            lock_path = project.get_lock_file()
            if lock_path is None:
                raise RuntimeError('Invalid lock file path')

        try:
            self.lock_fd = os.open(lock_path, os.O_RDWR | os.O_CREAT)
        except OSError as e:
            logger.error("I/O error({0}) while trying to open lock file [{1}]: {2}".format(e.errno, lock_path, e.strerror))
            raise

        lock_type = fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH
        emitted_lockfile_log = False
        start_time = time.time()
        while True:
            try:
                fcntl.lockf(self.lock_fd, lock_type | fcntl.LOCK_NB)
                break
            except IOError as e:
                if e.errno not in (errno.EAGAIN, errno.EACCES):
                    os.close(self.lock_fd)
                    logger.error("I/O error({0}) while trying to acquire lock on file [{1}]: {2}".format(e.errno, lock_path, e.strerror))
                    raise
                else:
                    if not emitted_lockfile_log:
                        logger.info(f"exception acquiring lock {lock_path}: {e}")
                        emitted_lockfile_log = True
                    time.sleep(1.0)
            self.instance.refresh_from_db(fields=['cancel_flag'])
            if self.instance.cancel_flag or signal_callback():
                logger.debug(f"Unified job {self.instance.id} was canceled while waiting for project file lock")
                return
        waiting_time = time.time() - start_time

        if waiting_time > 1.0:
            logger.info(f'Job {unified_job_id} waited {waiting_time} to acquire lock for local source tree for path {lock_path}.')

    def pre_run_hook(self, instance, private_data_dir):
        """
        Hook for any steps to run before the job/task starts
        """
        instance.log_lifecycle("pre_run")

        # Before task is started, ensure that job_event partitions exist
        create_partition(instance.event_class._meta.db_table, start=instance.created)

    def post_run_hook(self, instance, status):
        """
        Hook for any steps to run before job/task is marked as complete.
        """
        instance.log_lifecycle("post_run")

    def should_use_fact_cache(self):
        return False

    def _finalize_and_release(self, pk, status, receptor_job, owner_task_id):
        """Write the job's final status, then release its work unit.

        Return False when another task adopted the job while it ran; its final status
        and work unit are then that task's, so neither is touched here.
        """
        release_work = True
        try:
            # owner_task_id refuses the write if an adoption claimed the job (NotOwner below).
            # _required_status='running' skips it if something that took no ownership, such as a
            # reap, already ended the job; self.instance is then None, and run() stops without a
            # second terminal notification. Only once the work was submitted: a failure before
            # that (pre_run_hook) has already written failed/error itself and still needs this write
            # for the traceback, the websocket status and the manager scheduling.
            required_status = 'running' if receptor_job is not None else None
            self.instance = _finalize_job_run(self.model, pk, self.runner_callback, status, owner_task_id=owner_task_id, _required_status=required_status)
        except NotOwner as exc:
            logger.warning(f'{self.instance.log_format} was taken over by task {exc.current_task_id}; not writing status {status} or releasing its work unit')
            release_work = False
        finally:
            # Guarantee work unit release even if finalization throws
            if release_work and receptor_job and getattr(receptor_job, 'work', None):
                try:
                    receptor_job._receptor_release_work(receptor_job.work, status)
                except Exception:
                    logger.exception(f'Failed to release work unit {getattr(receptor_job, "unit_id", "unknown")}')
        return release_work

    @with_path_cleanup
    @with_signal_handling
    def run(self, pk, **kwargs):
        """
        Run the job/task and capture its output.
        """

        if not self.instance:  # Used to skip fetch for local runs
            # Load the instance
            self.instance = self.update_model(pk)

        # status should be "running" from dispatch_waiting_jobs,
        # but may still be "waiting" if the worker picked this up before the status update landed.
        if self.instance.status == 'waiting':
            UnifiedJob.objects.filter(pk=pk).update(status="running", start_args='')
            self.instance.refresh_from_db()

        if self.instance.status != 'running':
            logger.error(f'Not starting {self.instance.status} task pk={pk} because its status "{self.instance.status}" is not expected')
            return

        if self.instance.cancel_flag:
            self.instance = self.update_model(pk, status='canceled')
            self.instance.websocket_emit_status('canceled')
            return

        self.instance.websocket_emit_status("running")
        # The task id this run was dispatched under. If adoption records a different one,
        # this run no longer owns the job and must not write its final status.
        owner_task_id = self.instance.celery_task_id or None
        status, rc = 'error', None
        self.runner_callback.event_ct = 0

        '''
        Needs to be an object property because status_handler uses it in a callback context
        '''

        self.safe_cred_env = {}
        private_data_dir = None
        receptor_job = None

        try:
            if self.instance.execution_environment_id is None:
                from awx.main.signals import disable_activity_stream

                with disable_activity_stream():
                    self.instance = self.update_model(self.instance.pk, execution_environment=self.instance.resolve_execution_environment())

            self.instance.send_notification_templates("running")
            private_data_dir = self.build_private_data_dir(self.instance)
            self.pre_run_hook(self.instance, private_data_dir)
            evaluate_policy(self.instance)
            self.build_project_dir(self.instance, private_data_dir)
            self.instance.log_lifecycle("preparing_playbook")
            if self.instance.cancel_flag or signal_callback():
                logger.debug(f'detected pre-run cancel flag for {self.instance.log_format}')
                self.instance = self.update_model(self.instance.pk, status='canceled')

            if self.instance.status != 'running':
                # Stop the task chain and prevent starting the job if it has
                # already been canceled.
                self.instance = self.update_model(pk)
                status = self.instance.status
                raise RuntimeError('not starting %s task' % self.instance.status)

            if not os.path.exists(settings.AWX_ISOLATION_BASE_PATH):
                raise RuntimeError('AWX_ISOLATION_BASE_PATH=%s does not exist' % settings.AWX_ISOLATION_BASE_PATH)

            if flag_enabled("FEATURE_OIDC_WORKLOAD_IDENTITY_ENABLED"):
                logger.info(f'Generating workload identity tokens for {self.instance.log_format}')
                self.populate_workload_identity_tokens()
                if self.instance.status == 'error':
                    raise RuntimeError('not starting %s task' % self.instance.status)

            # May have to serialize the value
            private_data_files, ssh_key_data = self.build_private_data_files(self.instance, private_data_dir)
            passwords = self.build_passwords(self.instance, kwargs)
            self.build_extra_vars_file(self.instance, private_data_dir)
            args = self.build_args(self.instance, private_data_dir, passwords)
            env = self.build_env(self.instance, private_data_dir, private_data_files=private_data_files)
            # Initialize common callback fields so that the normal job path exercises
            # the same configuration code as adoption.
            self.runner_callback.configure_for_job(self.instance, safe_env=build_safe_env(env))

            credentials = self._credentials

            container_root = None
            if settings.IS_K8S and isinstance(self.instance, ProjectUpdate):
                container_root = private_data_dir

            for credential in credentials:
                if credential:
                    credential.credential_type.inject_credential(credential, env, self.safe_cred_env, args, private_data_dir, container_root=container_root)

            self.runner_callback.safe_env.update(self.safe_cred_env)

            self.write_args_file(private_data_dir, args)

            password_prompts = self.get_password_prompts(passwords)
            expect_passwords = self.create_expect_passwords_data_struct(password_prompts, passwords)

            params = {
                'ident': self.instance.id,
                'private_data_dir': private_data_dir,
                'playbook': self.build_playbook_path_relative_to_cwd(self.instance, private_data_dir),
                'inventory': self.build_inventory(self.instance, private_data_dir),
                'passwords': expect_passwords,
                'suppress_env_files': getattr(settings, 'AWX_RUNNER_OMIT_ENV_FILES', True),
                'envvars': env,
                # ansible-runner overwrites RUNNER_OMIT_EVENTS / RUNNER_ONLY_FAILED_EVENTS from
                # these kwargs after merging envvars, so AWX_TASK_ENV flags only take effect here.
                # Project updates need event metadata for SCM credential redaction and revision tracking.
                'omit_event_data': (not isinstance(self.instance, ProjectUpdate) and env_flag_enabled(env, 'RUNNER_OMIT_EVENTS')),
                'only_failed_event_data': (not isinstance(self.instance, ProjectUpdate) and env_flag_enabled(env, 'RUNNER_ONLY_FAILED_EVENTS')),
            }

            if ssh_key_data is not None:
                params['ssh_key'] = ssh_key_data

            if isinstance(self.instance, AdHocCommand):
                params['module'] = self.build_module_name(self.instance)
                params['module_args'] = self.build_module_args(self.instance)

            # TODO: refactor into a better BasTask method
            if self.should_use_fact_cache():
                # Enable Ansible fact cache.
                params['fact_cache_type'] = 'jsonfile'
            else:
                # Disable Ansible fact cache.
                params['fact_cache_type'] = ''

            if self.instance.is_container_group_task or settings.IS_K8S:
                params['envvars'].pop('HOME', None)

            '''
            Delete parameters if the values are None or empty array
            '''
            for v in ['passwords', 'playbook', 'inventory']:
                if not params[v]:
                    del params[v]

            runner_settings = {
                'job_timeout': self.get_instance_timeout(self.instance),
                'suppress_ansible_output': True,
                'suppress_output_file': getattr(settings, 'AWX_RUNNER_SUPPRESS_OUTPUT_FILE', True),
            }

            idle_timeout = getattr(settings, 'DEFAULT_JOB_IDLE_TIMEOUT', 0)
            if idle_timeout > 0:
                runner_settings['idle_timeout'] = idle_timeout

            # Write out our own settings file
            self.write_private_data_file(private_data_dir, 'settings', json.dumps(runner_settings), sub_dir='env')

            self.instance.log_lifecycle("running_playbook")
            if isinstance(self.instance, SystemJob):
                res = ansible_runner.interface.run(
                    project_dir=settings.BASE_DIR,
                    event_handler=self.runner_callback.event_handler,
                    finished_callback=self.runner_callback.finished_callback,
                    status_handler=self.runner_callback.status_handler,
                    cancel_callback=signal_callback,
                    **params,
                )
            else:
                receptor_job = AWXReceptorJob(self, params)
                res = receptor_job.run()
                self.unit_id = receptor_job.unit_id

                if receptor_job.detached:
                    # This controller is shutting down while the EE keeps working. Leave the
                    # job 'running' with its work_unit_id: that pair is the only thing the
                    # orphan scan matches on, so finalizing it, running post-run hooks or
                    # releasing the unit here would each on their own strand a live EE that
                    # nothing can ever reach again.
                    logger.info(f'{self.instance.log_format} detached from work unit {receptor_job.unit_id} on shutdown, leaving it to be adopted')
                    return

                if not res:
                    # res is None when quota exceeded or other early-return condition.
                    # Must release work unit here before returning, or it will leak.
                    if receptor_job and getattr(receptor_job, 'work', None):
                        try:
                            receptor_job._receptor_release_work(receptor_job.work, 'error')
                        except Exception:
                            logger.exception(f'Failed to release work unit {getattr(receptor_job, "unit_id", "unknown")} on early return')
                    return

            status = res.status
            rc = res.rc

            if status in ('timeout', 'error'):
                self.runner_callback.delay_update(skip_if_already_set=True, job_explanation=f"Job terminated due to {status}")
                if status == 'timeout':
                    status = 'failed'
            elif status == 'canceled':
                self.instance = self.update_model(pk)
                cancel_flag_value = getattr(self.instance, 'cancel_flag', False)
                if cancel_flag_value is False:
                    self.runner_callback.delay_update(skip_if_already_set=True, job_explanation="Task was canceled due to receiving a shutdown signal.")
                    status = 'failed'
        except PolicyEvaluationError as exc:
            self.runner_callback.delay_update(job_explanation=str(exc), result_traceback=str(exc))
        except ReceptorNodeNotFound as exc:
            self.runner_callback.delay_update(job_explanation=str(exc))
        except Exception:
            if receptor_job is not None and receptor_job.detached:
                # The decision to walk away from a still-running EE was already made; an
                # exception after that point is the shutdown taking the sockets down with
                # it, not a failed job. Recording 'error' here would clear the 'running' +
                # work_unit_id pair that is the only thing the orphan scan matches on, so
                # the same reasoning as the clean detach above applies — leave it alone.
                logger.info(
                    f'{self.instance.log_format} detached from work unit {receptor_job.unit_id} during shutdown and then errored, leaving it to be adopted',
                    exc_info=True,
                )
                return
            # this could catch programming or file system errors
            self.runner_callback.delay_update(result_traceback=traceback.format_exc())
            logger.exception('%s Exception occurred while running task', self.instance.log_format)
        finally:
            logger.debug('%s finished running, producing %s events.', self.instance.log_format, self.runner_callback.event_ct)

        try:
            self.post_run_hook(self.instance, status)
        except PostRunError as exc:
            if status == 'successful':
                status = exc.status
                self.runner_callback.delay_update(job_explanation=exc.args[0])
                if exc.tb:
                    self.runner_callback.delay_update(result_traceback=exc.tb)
        except Exception:
            logger.exception('{} Post run hook errored.'.format(self.instance.log_format))

        self.private_data_dir = private_data_dir
        if not self._finalize_and_release(pk, status, receptor_job, owner_task_id):
            return

        if not self.instance:
            logger.info(f'Job {pk} finalization skipped: already finalized by another controller or job was deleted')
            return

        if status != 'successful':
            if status == 'canceled':
                raise AwxTaskError.TaskCancel(self.instance, rc)
            else:
                raise AwxTaskError.TaskError(self.instance, rc)


class SourceControlMixin(BaseTask):
    """Utility methods for tasks that run use content from source control"""

    def _git_revision_matches(self, project_path, job_revision):
        try:
            git_repo = git.Repo(project_path)
            return job_revision == git_repo.head.commit.hexsha
        except (ValueError, BadGitName, git.exc.InvalidGitRepositoryError):
            return False

    def _marker_revision_matches(self, project_path, job_revision):
        marker_path = os.path.join(project_path, SCM_REVISION_FILE)
        try:
            fd = os.open(marker_path, os.O_RDONLY | os.O_NOFOLLOW)
            with os.fdopen(fd) as f:
                local_revision = f.read(256).strip()
            return job_revision == local_revision
        except OSError:
            return False

    def _needs_source_update(self, project, project_path, branch_override):
        """Determine whether a source update sync is needed for this project."""
        if isinstance(self.instance, InventoryUpdate):
            return True
        if not project.scm_type:
            return False
        if not os.path.exists(project_path):
            logger.debug(f'Performing fresh clone of {project.id} for unified job {self.instance.id} on this instance.')
            return True
        if branch_override:
            logger.debug(f'Project not available locally, {self.instance.id} will sync with remote')
            return True
        if not project.scm_revision:
            logger.debug(f'Project not available locally, {self.instance.id} will sync with remote')
            return True
        if project.scm_type == 'git':
            if self._git_revision_matches(project_path, project.scm_revision):
                logger.debug(f'Skipping project sync for {self.instance.id} because commit is locally available')
                return False
            logger.debug(f'Needed commit for {self.instance.id} not in local source tree, will sync with remote')
            return True
        if self._marker_revision_matches(project_path, project.scm_revision):
            logger.debug(f'Skipping project sync for {self.instance.id} because revision marker matches')
            return False
        logger.debug(f'No revision marker for {self.instance.id}, will sync with remote')
        return True

    def get_sync_needs(self, project, scm_branch=None):
        project_path = project.get_project_path(check_if_exists=False)
        sync_needs = []
        source_update_tag = 'update_{}'.format(project.scm_type)
        branch_override = bool(scm_branch and scm_branch != project.scm_branch)

        if self._needs_source_update(project, project_path, branch_override):
            sync_needs.append(source_update_tag)

        has_cache = os.path.exists(os.path.join(project.get_cache_path(), project.cache_id))
        if project.scm_type and (not has_cache or branch_override or source_update_tag in sync_needs):
            sync_needs.extend(['install_roles', 'install_collections'])

        return sync_needs

    def spawn_project_sync(self, project, sync_needs, scm_branch=None):
        pu_ig = self.instance.instance_group
        pu_en = Instance.objects.my_hostname()

        sync_metafields = dict(
            launch_type="sync",
            job_type='run',
            job_tags=','.join(sync_needs),
            status='running',
            instance_group=pu_ig,
            execution_node=pu_en,
            controller_node=pu_en,
            celery_task_id=self.instance.celery_task_id,
        )
        if scm_branch and scm_branch != project.scm_branch:
            sync_metafields['scm_branch'] = scm_branch
            sync_metafields['scm_clean'] = True  # to accomidate force pushes
        if 'update_' not in sync_metafields['job_tags']:
            sync_metafields['scm_revision'] = project.scm_revision
        local_project_sync = project.create_project_update(_eager_fields=sync_metafields)
        local_project_sync.log_lifecycle("controller_node_chosen")
        local_project_sync.log_lifecycle("execution_node_chosen")
        return local_project_sync

    def sync_and_copy_without_lock(self, project, private_data_dir, scm_branch=None):
        sync_needs = self.get_sync_needs(project, scm_branch=scm_branch)

        if sync_needs:
            local_project_sync = self.spawn_project_sync(project, sync_needs, scm_branch=scm_branch)
            # save the associated job before calling run() so that a
            # cancel() call on the job can cancel the project update
            if isinstance(self.instance, Job):
                self.instance = self.update_model(self.instance.pk, project_update=local_project_sync)
            else:
                self.instance = self.update_model(self.instance.pk, source_project_update=local_project_sync)

            try:
                sync_task = RunProjectUpdate()
                sync_task.instance = local_project_sync  # avoids "waiting" status check, performance
                sync_task.run(local_project_sync.id)
                local_project_sync.refresh_from_db()
                if local_project_sync.status != 'successful':
                    raise RuntimeError(f'Project sync failed with status: {local_project_sync.status}')
                self.instance = self.update_model(self.instance.pk, scm_revision=local_project_sync.scm_revision)
                RunProjectUpdate.make_local_copy(local_project_sync, private_data_dir)
            except Exception:
                local_project_sync.refresh_from_db()
                if local_project_sync.status != 'canceled':
                    self.instance = self.update_model(
                        self.instance.pk,
                        status='failed',
                        job_explanation=(
                            'Previous Task Failed: {"job_type": "project_update", '
                            f'"job_name": "{local_project_sync.name}", "job_id": "{local_project_sync.id}"}}'
                        ),
                    )
                    raise
                self.instance.refresh_from_db()
                if self.instance.cancel_flag:
                    return
        else:
            # Case where a local sync is not needed, meaning that local tree is
            # up-to-date with project, job is running project current version
            self.instance = self.update_model(self.instance.pk, scm_revision=project.scm_revision)
            # Project update does not copy the folder, so copy here
            RunProjectUpdate.make_local_copy(project, private_data_dir)

    def sync_and_copy(self, project, private_data_dir, scm_branch=None):
        """Copy project content to private_data_dir, syncing from SCM only if needed.

        Acquires a shared lock first so concurrent copy-only jobs (e.g. slice jobs) can
        run in parallel. Upgrades to an exclusive lock only when the project tree needs
        to be modified (fresh clone, revision mismatch, or missing cache). DB state is
        refreshed after each lock acquisition to account for concurrent updates.
        """
        # Always start with a shared lock so concurrent copy-only jobs don't serialize.
        # LOCK_SH waits for any in-flight LOCK_EX to drain, making the tree stable.
        # Refresh DB state after acquiring so get_sync_needs sees the current revision,
        # then upgrade to LOCK_EX only if a sync is actually required.
        self.acquire_lock(project, self.instance.id, exclusive=False)
        is_commit = False
        try:
            original_branch = None
            if project.pk:
                project.refresh_from_db()
            sync_needs = self.get_sync_needs(project, scm_branch=scm_branch)
            if sync_needs:
                # Tree needs modification — upgrade to exclusive.
                # POSIX advisory locks cannot be upgraded atomically: LOCK_SH must be
                # released before LOCK_EX can be granted, leaving a window where another
                # process may sync the project. Refresh after re-acquiring so
                # sync_and_copy_without_lock operates on current DB state.
                self.release_lock(project)
                self.acquire_lock(project, self.instance.id, exclusive=True)
                if project.pk:
                    project.refresh_from_db()

            failed_reason = project.get_reason_if_failed()
            if failed_reason:
                self.update_model(self.instance.pk, status='failed', job_explanation=failed_reason)
                raise RuntimeError(failed_reason)
            project_path = project.get_project_path(check_if_exists=False)
            if project.scm_type == 'git' and (scm_branch and scm_branch != project.scm_branch):
                if os.path.exists(project_path):
                    git_repo = git.Repo(project_path)
                    if git_repo.head.is_detached:
                        is_commit = True
                        original_branch = git_repo.head.commit
                    else:
                        original_branch = git_repo.active_branch

            return self.sync_and_copy_without_lock(project, private_data_dir, scm_branch=scm_branch)
        finally:
            # We have made the copy so we can set the tree back to its normal state
            if original_branch:
                # for git project syncs, non-default branches can be problems
                # restore to branch the repo was on before this run
                try:
                    if is_commit:
                        git_repo.head.set_commit(original_branch)
                        git_repo.head.reset(index=True, working_tree=True)
                    else:
                        original_branch.checkout()
                except Exception:
                    # this could have failed due to dirty tree, but difficult to predict all cases
                    logger.exception(f'Failed to restore project repo to prior state after {self.instance.id}')

            self.release_lock(project)


@task(queue=get_task_queuename)
class RunJob(SourceControlMixin, BaseTask):
    """
    Run a job using ansible-playbook.
    """

    model = Job
    event_model = JobEvent

    def _extract_credentials_of_kind(self, kind: str):
        return (cred for cred in self._credentials if cred.credential_type.kind == kind)

    @property
    def _machine_credential(self) -> object:
        """Get machine credential."""
        return next(self._extract_credentials_of_kind('ssh'), None)

    @property
    def _vault_credentials(self) -> list[object]:
        """Get vault credentials."""
        return list(self._extract_credentials_of_kind('vault'))

    @property
    def _network_credentials(self) -> list[object]:
        """Get network credentials."""
        return list(self._extract_credentials_of_kind('net'))

    @property
    def _cloud_credentials(self) -> list[object]:
        """Get cloud credentials."""
        return list(self._extract_credentials_of_kind('cloud'))

    def build_private_data(self, job, private_data_dir):
        """
        Returns a dict of the form
        {
            'credentials': {
                <awx.main.models.Credential>: <credential_decrypted_ssh_key_data>,
                <awx.main.models.Credential>: <credential_decrypted_ssh_key_data>,
                ...
            },
            'certificates': {
                <awx.main.models.Credential>: <signed SSH certificate data>,
                <awx.main.models.Credential>: <signed SSH certificate data>,
                ...
            }
        }
        """
        private_data = {'credentials': {}}
        for credential in self._credentials:
            # If we were sent SSH credentials, decrypt them and send them
            # back (they will be written to a temporary file).
            if credential.has_input('ssh_key_data'):
                private_data['credentials'][credential] = credential.get_input('ssh_key_data', default='')
            if credential.has_input('ssh_public_key_data'):
                private_data.setdefault('certificates', {})[credential] = credential.get_input('ssh_public_key_data', default='')

        return private_data

    def build_passwords(self, job, runtime_passwords):
        """
        Build a dictionary of passwords for SSH private key, SSH user, sudo/su
        and ansible-vault.
        """
        passwords = super(RunJob, self).build_passwords(job, runtime_passwords)
        cred = self._machine_credential
        if cred:
            for field in ('ssh_key_unlock', 'ssh_password', 'become_password', 'vault_password'):
                value = runtime_passwords.get(field, cred.get_input('password' if field == 'ssh_password' else field, default=''))
                if value not in ('', 'ASK'):
                    passwords[field] = value

        for cred in self._vault_credentials:
            field = 'vault_password'
            vault_id = cred.get_input('vault_id', default=None)
            if vault_id:
                field = 'vault_password.{}'.format(vault_id)
                if field in passwords:
                    raise RuntimeError('multiple vault credentials were specified with --vault-id {}@prompt'.format(vault_id))
            value = runtime_passwords.get(field, cred.get_input('vault_password', default=''))
            if value not in ('', 'ASK'):
                passwords[field] = value

        '''
        Only 1 value can be provided for a unique prompt string. Prefer ssh
        key unlock over network key unlock.
        '''
        if 'ssh_key_unlock' not in passwords:
            for cred in self._network_credentials:
                if cred.inputs.get('ssh_key_unlock'):
                    passwords['ssh_key_unlock'] = runtime_passwords.get('ssh_key_unlock', cred.get_input('ssh_key_unlock', default=''))
                    break

        return passwords

    def build_env(self, job, private_data_dir, private_data_files=None):
        """
        Build environment dictionary for ansible-playbook.
        """
        env = super(RunJob, self).build_env(job, private_data_dir, private_data_files=private_data_files)
        if private_data_files is None:
            private_data_files = {}
        # Set environment variables needed for inventory and job event
        # callbacks to work.
        if job.inventory.kind == 'project':
            env['ANSIBLE_INVENTORY_UNPARSED_FAILED'] = 'True'
            env['ANSIBLE_INVENTORY_ANY_UNPARSED_IS_FAILED'] = 'True'
            # An extensionless hosts file can be either static format. Keep
            # explicit YAML/JSON strict so invalid YAML cannot become INI hosts.
            suffix = Path(job.inventory.project_inventory_path).suffix.lower()
            if suffix in ('.yml', '.yaml', '.json'):
                env['ANSIBLE_INVENTORY_ENABLED'] = 'yaml'
            else:
                env['ANSIBLE_INVENTORY_ENABLED'] = 'ini' if suffix else 'yaml,ini'
        env['JOB_ID'] = str(job.pk)
        env['INVENTORY_ID'] = str(job.inventory.pk)
        if job.project:
            env['PROJECT_REVISION'] = job.project.scm_revision
        env['ANSIBLE_RETRY_FILES_ENABLED'] = "False"
        env['MAX_EVENT_RES'] = str(settings.MAX_EVENT_RES_DATA)
        if hasattr(settings, 'AWX_ANSIBLE_CALLBACK_PLUGINS') and settings.AWX_ANSIBLE_CALLBACK_PLUGINS:
            env['ANSIBLE_CALLBACK_PLUGINS'] = ':'.join(settings.AWX_ANSIBLE_CALLBACK_PLUGINS)
        env['AWX_HOST'] = settings.TOWER_URL_BASE

        # Create a directory for ControlPath sockets that is unique to each job
        cp_dir = os.path.join(private_data_dir, 'cp')
        if not os.path.exists(cp_dir):
            os.mkdir(cp_dir, 0o700)
        # FIXME: more elegant way to manage this path in container
        env['ANSIBLE_SSH_CONTROL_PATH_DIR'] = '/runner/cp'

        # Set environment variables for cloud credentials.
        cred_files = private_data_files.get('credentials', {})
        for cloud_cred in self._cloud_credentials:
            if cloud_cred and cloud_cred.credential_type.namespace == 'openstack' and cred_files.get(cloud_cred, ''):
                env['OS_CLIENT_CONFIG_FILE'] = get_incontainer_path(cred_files.get(cloud_cred, ''), private_data_dir)

        for network_cred in self._network_credentials:
            env['ANSIBLE_NET_USERNAME'] = network_cred.get_input('username', default='')
            env['ANSIBLE_NET_PASSWORD'] = network_cred.get_input('password', default='')

            ssh_keyfile = cred_files.get(network_cred, '')
            if ssh_keyfile:
                env['ANSIBLE_NET_SSH_KEYFILE'] = ssh_keyfile

            authorize = network_cred.get_input('authorize', default=False)
            env['ANSIBLE_NET_AUTHORIZE'] = str(int(authorize))
            if authorize:
                env['ANSIBLE_NET_AUTH_PASS'] = network_cred.get_input('authorize_password', default='')

        path_vars = [
            ('ANSIBLE_ROLES_PATH', 'roles_path', 'requirements_roles', '~/.ansible/roles:/usr/share/ansible/roles:/etc/ansible/roles'),
            ('ANSIBLE_COLLECTIONS_PATH', 'collections_path', 'requirements_collections', '~/.ansible/collections:/usr/share/ansible/collections'),
        ]

        path_vars.append(
            ('ANSIBLE_CALLBACK_PLUGINS', 'callback_plugins', 'plugins_path', '~/.ansible/plugins:/plugins/callback:/usr/share/ansible/plugins/callback'),
        )

        config_values = read_ansible_config(os.path.join(private_data_dir, 'project'), list(map(lambda x: x[1], path_vars)) + ['callbacks_enabled'])

        for env_key, config_setting, folder, default in path_vars:
            paths = default.split(':')
            if env_key in env:
                for path in env[env_key].split(':'):
                    if path not in paths:
                        paths = [env[env_key]] + paths
            elif config_setting in config_values:
                for path in config_values[config_setting].split(':'):
                    if path not in paths:
                        paths = [config_values[config_setting]] + paths
            paths = [os.path.join(CONTAINER_ROOT, folder)] + paths
            env[env_key] = os.pathsep.join(paths)

        env['ANSIBLE_CALLBACKS_ENABLED'] = 'indirect_instance_count'
        if 'callbacks_enabled' in config_values:
            env['ANSIBLE_CALLBACKS_ENABLED'] += ',' + config_values['callbacks_enabled']

        if settings.INDIRECT_NODE_COUNTING_ENABLED:
            env['AWX_COLLECT_HOST_QUERIES'] = '1'
            # Add vendor collections path for external query file discovery
            vendor_collections_path = os.path.join(CONTAINER_ROOT, 'vendor_collections')
            env['ANSIBLE_COLLECTIONS_PATH'] = f"{vendor_collections_path}:{env['ANSIBLE_COLLECTIONS_PATH']}"
            logger.debug(f"ANSIBLE_COLLECTIONS_PATH updated for vendor collections: {env['ANSIBLE_COLLECTIONS_PATH']}")

        return env

    def build_args(self, job, private_data_dir, passwords):
        """
        Build command line argument list for running ansible-playbook,
        optionally using ssh-agent for public/private key authentication.
        """
        creds = self._machine_credential

        ssh_username, become_username, become_method = '', '', ''
        if creds:
            ssh_username = creds.get_input('username', default='')
            become_method = creds.get_input('become_method', default='')
            become_username = creds.get_input('become_username', default='')
        else:
            become_method = None
            become_username = ""
        # Always specify the normal SSH user as root by default.  Since this
        # task is normally running in the background under a service account,
        # it doesn't make sense to rely on ansible-playbook's default of using
        # the current user.
        ssh_username = ssh_username or 'root'
        args = []
        if job.job_type == 'check':
            args.append('--check')
        args.extend(['-u', sanitize_jinja(ssh_username)])
        if 'ssh_password' in passwords:
            args.append('--ask-pass')
        if job.become_enabled:
            args.append('--become')
        if job.diff_mode:
            args.append('--diff')
        if become_method:
            args.extend(['--become-method', sanitize_jinja(become_method)])
        if become_username:
            args.extend(['--become-user', sanitize_jinja(become_username)])
        if 'become_password' in passwords:
            args.append('--ask-become-pass')

        # Support prompting for multiple vault passwords
        for k, v in passwords.items():
            if k.startswith('vault_password'):
                if k == 'vault_password':
                    args.append('--ask-vault-pass')
                else:
                    # split only on the first dot in case the vault ID itself contains a dot
                    vault_id = k.split('.', 1)[1]
                    args.append('--vault-id')
                    args.append('{}@prompt'.format(vault_id))

        if job.forks:
            if settings.MAX_FORKS > 0 and job.forks > settings.MAX_FORKS:
                logger.warning(f'Maximum number of forks ({settings.MAX_FORKS}) exceeded.')
                args.append('--forks=%d' % settings.MAX_FORKS)
            else:
                args.append('--forks=%d' % job.forks)
        if job.force_handlers:
            args.append('--force-handlers')
        if job.limit:
            args.extend(['-l', job.limit])
        if job.verbosity:
            args.append('-%s' % ('v' * min(5, job.verbosity)))
        if job.job_tags:
            args.extend(['-t', job.job_tags])
        if job.skip_tags:
            args.append('--skip-tags=%s' % job.skip_tags)
        if job.start_at_task:
            args.append('--start-at-task=%s' % job.start_at_task)

        return args

    def should_use_fact_cache(self):
        return self.instance.use_fact_cache

    def build_playbook_path_relative_to_cwd(self, job, private_data_dir):
        return job.playbook

    def build_extra_vars_file(self, job, private_data_dir):
        extra_vars = dict()
        # load in JT extra vars
        if job.extra_vars_dict:
            extra_vars.update(json.loads(job.decrypted_extra_vars()))
        # load in meta vars, overriding any variable set in JT extra vars
        extra_vars.update(job.awx_meta_vars())

        # By default, all extra vars disallow Jinja2 template usage for
        # security reasons; top level key-values defined in JT.extra_vars, however,
        # are allowed as "safe" (because they can only be set by users with
        # higher levels of privilege - those that have the ability create and
        # edit Job Templates)
        safe_dict = {}
        if job.job_template and settings.ALLOW_JINJA_IN_EXTRA_VARS == 'template':
            safe_dict = job.job_template.extra_vars_dict

        return self._write_extra_vars_file(private_data_dir, extra_vars, safe_dict)

    def build_credentials_list(self, job):
        return job.credentials.prefetch_related('input_sources__source_credential').all()

    def get_password_prompts(self, passwords={}):
        d = super(RunJob, self).get_password_prompts(passwords)
        d[r'Enter passphrase for .*:\s*?$'] = 'ssh_key_unlock'
        d[r'Bad passphrase, try again for .*:\s*?$'] = ''
        for method in PRIVILEGE_ESCALATION_METHODS:
            d[r'%s password.*:\s*?$' % (method[0])] = 'become_password'
            d[r'%s password.*:\s*?$' % (method[0].upper())] = 'become_password'
        d[r'BECOME password.*:\s*?$'] = 'become_password'
        d[r'SSH password:\s*?$'] = 'ssh_password'
        d[r'Password:\s*?$'] = 'ssh_password'
        d[r'Vault password:\s*?$'] = 'vault_password'
        for k, v in passwords.items():
            if k.startswith('vault_password.'):
                # split only on the first dot in case the vault ID itself contains a dot
                vault_id = k.split('.', 1)[1]
                d[r'Vault password \({}\):\s*?$'.format(vault_id)] = k
        return d

    def pre_run_hook(self, job, private_data_dir):
        super(RunJob, self).pre_run_hook(job, private_data_dir)
        if job.inventory is None:
            error = _('Job could not start because it does not have a valid inventory.')
            self.update_model(job.pk, status='failed', job_explanation=error)
            raise RuntimeError(error)
        elif job.project is None:
            error = _('Job could not start because it does not have a valid project.')
            self.update_model(job.pk, status='failed', job_explanation=error)
            raise RuntimeError(error)
        elif job.execution_environment is None:
            error = _('Job could not start because no Execution Environment could be found.')
            self.update_model(job.pk, status='error', job_explanation=error)
            raise RuntimeError(error)

        if job.inventory.kind == 'project':
            error = job.inventory.project_inventory_error(job.project, job.job_slice_count, job.use_fact_cache)
            if error:
                raise RuntimeError(error)
            if job.scm_branch and job.scm_branch != job.project.scm_branch and not job.project.allow_override:
                raise RuntimeError(_('The project does not allow branch overrides.'))
            from awx.main.utils import get_licenser

            if get_licenser().validate().get('license_type') != 'open':
                raise RuntimeError(_('Project inventories require an open-source AWX installation.'))

        if job.inventory.kind == 'smart':
            # cache smart inventory memberships so that the host_filter query is not
            # ran inside of the event saving code
            update_smart_memberships_for_inventory(job.inventory)

        # Fetch "cached" fact data from prior runs and put on the disk
        # where ansible expects to find it
        if self.should_use_fact_cache():
            job.log_lifecycle("start_job_fact_cache")
            self.hosts_with_facts_cached = start_fact_cache(
                job.get_hosts_for_fact_cache(), artifacts_dir=os.path.join(private_data_dir, 'artifacts', str(job.id)), inventory_id=job.inventory_id
            )

    def build_inventory(self, job, private_data_dir):
        if job.inventory.kind != 'project':
            return super().build_inventory(job, private_data_dir)
        if job.inventory.inventory_project_id != job.project_id:
            raise RuntimeError(_('The project inventory binding changed before dispatch.'))
        project_dir = Path(private_data_dir, 'project')
        path = (project_dir / job.inventory.project_inventory_path).resolve()
        if not path.is_relative_to(project_dir.resolve()) or not path.is_file():
            raise RuntimeError(_('Inventory file is missing or outside the job project checkout.'))
        # Runner transports the private project directory with the playbook. Its
        # isolated work directory and inventory belong to this execution only.
        dest = Path(private_data_dir, 'inventory')
        target = dest / ('hosts.yml' if job.inventory.project_inventory_path.lower().endswith(('.yml', '.yaml', '.json')) else 'hosts')
        shutil.copyfile(path, target)
        for directory in ('host_vars', 'group_vars'):
            variables = path.parent / directory
            if variables.exists() or variables.is_symlink():
                self.copy_inventory_variables(variables, dest / directory)
        return str(target)

    @staticmethod
    def copy_inventory_variables(source, destination):
        # The checkout is private to the job. Refuse links before copying so
        # inventory content cannot select files outside that checkout.
        if source.is_symlink() or not source.is_dir() or any(item.is_symlink() for item in source.rglob('*')):
            raise RuntimeError(_('Project inventory variable directories must contain regular files and directories.'))
        shutil.copytree(source, destination)

    def build_project_dir(self, job, private_data_dir):
        self.sync_and_copy(job.project, private_data_dir, scm_branch=job.scm_branch)

    def post_run_hook(self, job, status):
        super(RunJob, self).post_run_hook(job, status)
        # Adoption sets self.private_data_dir; a normal run only sets it after this hook.
        private_data_dir = getattr(self, 'private_data_dir', None)
        if not private_data_dir:
            job.refresh_from_db(fields=['job_env'])
            private_data_dir = job.job_env.get('AWX_PRIVATE_DATA_DIR')
            if not private_data_dir:
                # If there's no private data dir, that means we didn't get into the
                # actual `run()` call; this _usually_ means something failed in
                # the pre_run_hook method
                return
        if self.should_use_fact_cache() and self.runner_callback.artifacts_processed:
            job.log_lifecycle("finish_job_fact_cache")
            if job.inventory.kind == 'constructed':
                hosts_qs = job.get_source_hosts_for_constructed_inventory()
            else:
                hosts_qs = job.inventory.hosts
            hosts_qs = hosts_qs.only(*HOST_FACTS_FIELDS)
            finish_fact_cache(
                hosts_qs,
                artifacts_dir=os.path.join(private_data_dir, 'artifacts', str(job.id)),
                job_id=job.id,
                inventory_id=job.inventory_id,
                job_created=job.created,
            )


@task(queue=get_task_queuename)
class RunProjectUpdate(BaseTask):
    model = ProjectUpdate
    event_model = ProjectUpdateEvent
    callback_class = RunnerCallbackForProjectUpdate

    def build_private_data(self, project_update, private_data_dir):
        """
        Return SSH private key data needed for this project update.

        Returns a dict of the form
        {
            'credentials': {
                <awx.main.models.Credential>: <credential_decrypted_ssh_key_data>,
                <awx.main.models.Credential>: <credential_decrypted_ssh_key_data>,
                <awx.main.models.Credential>: <credential_decrypted_ssh_key_data>
            }
        }
        """
        private_data = {'credentials': {}}
        if project_update.credential:
            credential = project_update.credential
            if credential.has_input('ssh_key_data'):
                private_data['credentials'][credential] = credential.get_input('ssh_key_data', default='')
        return private_data

    def build_passwords(self, project_update, runtime_passwords):
        """
        Build a dictionary of passwords for SSH private key unlock and SCM
        username/password.
        """
        passwords = super(RunProjectUpdate, self).build_passwords(project_update, runtime_passwords)
        if project_update.credential:
            passwords['scm_key_unlock'] = project_update.credential.get_input('ssh_key_unlock', default='')
            passwords['scm_username'] = project_update.credential.get_input('username', default='')
            passwords['scm_password'] = project_update.credential.get_input('password', default='')
        return passwords

    def build_env(self, project_update, private_data_dir, private_data_files=None):
        """
        Build environment dictionary for ansible-playbook.
        """
        env = super(RunProjectUpdate, self).build_env(project_update, private_data_dir, private_data_files=private_data_files)
        env['ANSIBLE_RETRY_FILES_ENABLED'] = str(False)
        env['ANSIBLE_ASK_PASS'] = str(False)
        env['ANSIBLE_BECOME_ASK_PASS'] = str(False)
        env['DISPLAY'] = ''  # Prevent stupid password popup when running tests.
        # give ansible a hint about the intended tmpdir to work around issues
        # like https://github.com/ansible/ansible/issues/30064
        env['TMP'] = settings.AWX_ISOLATION_BASE_PATH
        env['PROJECT_UPDATE_ID'] = str(project_update.pk)
        if settings.GALAXY_IGNORE_CERTS:
            env['ANSIBLE_GALAXY_IGNORE'] = str(True)

        # build out env vars for Galaxy credentials (in order)
        galaxy_server_list = []
        if project_update.project.organization:
            for i, cred in enumerate(project_update.project.organization.galaxy_credentials.all()):
                env[f'ANSIBLE_GALAXY_SERVER_SERVER{i}_URL'] = cred.get_input('url')
                auth_url = cred.get_input('auth_url', default=None)
                token = cred.get_input('token', default=None)
                if token:
                    env[f'ANSIBLE_GALAXY_SERVER_SERVER{i}_TOKEN'] = token
                if auth_url:
                    env[f'ANSIBLE_GALAXY_SERVER_SERVER{i}_AUTH_URL'] = auth_url
                galaxy_server_list.append(f'server{i}')

        if galaxy_server_list:
            env['ANSIBLE_GALAXY_SERVER_LIST'] = ','.join(galaxy_server_list)

        return env

    def _build_scm_url_extra_vars(self, project_update):
        """
        Helper method to build SCM url and extra vars with parameters needed
        for authentication.
        """
        extra_vars = {}
        if project_update.credential:
            scm_username = project_update.credential.get_input('username', default='')
            scm_password = project_update.credential.get_input('password', default='')
        else:
            scm_username = ''
            scm_password = ''
        scm_type = project_update.scm_type
        scm_url = update_scm_url(scm_type, project_update.scm_url, check_special_cases=False)
        scm_url_parts = urlparse.urlsplit(scm_url)
        # Prefer the username/password in the URL, if provided.
        scm_username = scm_url_parts.username or scm_username
        scm_password = scm_url_parts.password or scm_password
        if scm_username:
            if scm_type == 'svn':
                extra_vars['scm_username'] = scm_username
                extra_vars['scm_password'] = scm_password
                scm_password = False
                if scm_url_parts.scheme != 'svn+ssh':
                    scm_username = False
            elif scm_url_parts.scheme.endswith('ssh'):
                scm_password = False
            elif scm_type in ('insights', 'archive'):
                extra_vars['scm_username'] = scm_username
                extra_vars['scm_password'] = scm_password
            scm_url = update_scm_url(scm_type, scm_url, scm_username, scm_password, scp_format=True)
        else:
            scm_url = update_scm_url(scm_type, scm_url, scp_format=True)

        # Pass the extra accept_hostkey parameter to the git module.
        if scm_type == 'git' and scm_url_parts.scheme.endswith('ssh'):
            extra_vars['scm_accept_hostkey'] = 'true'

        return scm_url, extra_vars

    def build_inventory(self, instance, private_data_dir):
        return 'localhost,'

    def build_args(self, project_update, private_data_dir, passwords):
        """
        Build command line argument list for running ansible-playbook,
        optionally using ssh-agent for public/private key authentication.
        """
        args = []
        if getattr(settings, 'PROJECT_UPDATE_VVV', False):
            args.append('-vvv')
        if project_update.job_tags:
            args.extend(['-t', project_update.job_tags])
        return args

    def build_extra_vars_file(self, project_update, private_data_dir):
        extra_vars = {}
        scm_url, extra_vars_new = self._build_scm_url_extra_vars(project_update)
        extra_vars.update(extra_vars_new)

        scm_branch = project_update.scm_branch
        if project_update.job_type == 'run' and (not project_update.branch_override):
            if project_update.project.scm_revision:
                scm_branch = project_update.project.scm_revision
            elif not scm_branch:
                raise RuntimeError('Could not determine a revision to run from project.')
        elif not scm_branch:
            scm_branch = 'HEAD'

        galaxy_creds_are_defined = project_update.project.organization and project_update.project.organization.galaxy_credentials.exists()
        if not galaxy_creds_are_defined and (settings.AWX_ROLES_ENABLED or settings.AWX_COLLECTIONS_ENABLED):
            logger.warning(f'Galaxy role/collection syncing is enabled, but no credentials are configured for {project_update.project.organization}.')

        extra_vars.update(
            {
                'projects_root': settings.PROJECTS_ROOT.rstrip('/'),
                'local_path': os.path.basename(project_update.project.local_path),
                'project_path': project_update.get_project_path(check_if_exists=False),  # deprecated
                'insights_url': settings.INSIGHTS_URL_BASE,
                'awx_license_type': get_license().get('license_type', 'UNLICENSED'),
                'awx_version': get_awx_version(),
                'scm_url': scm_url,
                'scm_branch': scm_branch,
                'scm_clean': project_update.scm_clean,
                'scm_track_submodules': project_update.scm_track_submodules,
                'roles_enabled': galaxy_creds_are_defined and settings.AWX_ROLES_ENABLED,
                'collections_enabled': galaxy_creds_are_defined and settings.AWX_COLLECTIONS_ENABLED,
                'galaxy_task_env': settings.GALAXY_TASK_ENV,
                'galaxy_update_on_launch': project_update.project.galaxy_update_on_launch,
            }
        )
        # apply custom refspec from user for PR refs and the like
        if project_update.scm_refspec:
            extra_vars['scm_refspec'] = project_update.scm_refspec
        elif project_update.project.allow_override:
            # If branch is override-able, do extra fetch for all branches
            extra_vars['scm_refspec'] = '+refs/heads/*:refs/remotes/origin/*'

        if project_update.scm_type == 'archive':
            # for raw archive, prevent error moving files between volumes
            extra_vars['ansible_remote_tmp'] = os.path.join(project_update.get_project_path(check_if_exists=False), '.ansible_awx', 'tmp')

        if project_update.project.signature_validation_credential is not None:
            pubkey = project_update.project.signature_validation_credential.get_input('gpg_public_key')
            extra_vars['gpg_pubkey'] = pubkey

        self._write_extra_vars_file(private_data_dir, extra_vars)

    def build_playbook_path_relative_to_cwd(self, project_update, private_data_dir):
        return os.path.join('project_update.yml')

    def get_password_prompts(self, passwords={}):
        d = super(RunProjectUpdate, self).get_password_prompts(passwords)
        d[r'Username for.*:\s*?$'] = 'scm_username'
        d[r'Password for.*:\s*?$'] = 'scm_password'
        d[r'Password:\s*?$'] = 'scm_password'
        d[r'\S+?@\S+?\'s\s+?password:\s*?$'] = 'scm_password'
        d[r'Enter passphrase for .*:\s*?$'] = 'scm_key_unlock'
        d[r'Bad passphrase, try again for .*:\s*?$'] = ''
        # FIXME: Configure whether we should auto accept host keys?
        d[r'^Are you sure you want to continue connecting \(yes/no\)\?\s*?$'] = 'yes'
        return d

    def pre_run_hook(self, instance, private_data_dir):
        super(RunProjectUpdate, self).pre_run_hook(instance, private_data_dir)
        # re-create root project folder if a natural disaster has destroyed it
        project_path = instance.project.get_project_path(check_if_exists=False)

        if instance.launch_type != 'sync':
            self.acquire_lock(instance.project, instance.id)

        if not os.path.exists(project_path):
            os.makedirs(project_path)  # used as container mount

        stage_path = os.path.join(instance.get_cache_path(), 'stage')
        if os.path.exists(stage_path):
            logger.warning('{0} unexpectedly existed before update'.format(stage_path))
            shutil.rmtree(stage_path)
        os.makedirs(stage_path)  # presence of empty cache indicates lack of roles or collections

    def build_project_dir(self, instance, private_data_dir):
        # the project update playbook is not in a git repo, but uses a vendoring directory
        # to be consistent with the ansible-runner model,
        # that is moved into the runner project folder here
        awx_playbooks = self.get_path_to('../../', 'playbooks')
        shutil.copytree(awx_playbooks, os.path.join(private_data_dir, 'project'))

    @staticmethod
    def clear_project_cache(cache_dir, keep_value, max_reqcache=10):
        if os.path.isdir(cache_dir):
            # Read the current requirements hash from stage so we don't evict it
            current_reqcache = None
            stage_hash_file = os.path.join(cache_dir, 'stage', '.requirements_hash')
            try:
                if os.path.exists(stage_hash_file):
                    with open(stage_hash_file) as f:
                        req_hash = f.read().strip()
                    if req_hash:
                        current_reqcache = f'reqcache_{req_hash}'
            except OSError:
                pass

            reqcache_entries = []
            for entry in os.listdir(cache_dir):
                old_path = os.path.join(cache_dir, entry)
                if entry.startswith('reqcache_'):
                    reqcache_entries.append(old_path)
                elif entry not in (keep_value, 'stage'):
                    new_path = os.path.join(cache_dir, '.~~delete~~' + entry)
                    try:
                        os.rename(old_path, new_path)
                        shutil.rmtree(new_path)
                    except OSError:
                        logger.warning(f"Could not remove cache directory {old_path}")
            if len(reqcache_entries) > max_reqcache:
                reqcache_entries.sort(key=lambda p: os.path.getmtime(p))
                for stale in reqcache_entries[: len(reqcache_entries) - max_reqcache]:
                    if current_reqcache and os.path.basename(stale) == current_reqcache:
                        continue
                    try:
                        shutil.rmtree(stale)
                        logger.debug(f'Evicted stale requirements cache {stale}')
                    except OSError:
                        logger.warning(f"Could not remove stale requirements cache {stale}")

    @staticmethod
    def _sync_requirements_cache(base_path, cache_path):
        """After a successful install, sync the requirements hash cache.

        If galaxy install ran (collections/roles exist in cache_path), save them
        to a hash-keyed reqcache directory for reuse across commits.
        If galaxy install was skipped (cache hit), the reqcache already has the content.
        """
        hash_file = os.path.join(cache_path, '.requirements_hash')
        if not os.path.exists(hash_file):
            return

        try:
            with open(hash_file) as f:
                req_hash = f.read().strip()
        except OSError:
            return

        if not req_hash:
            return

        reqcache_path = os.path.join(base_path, f'reqcache_{req_hash}')

        for subfolder in ('requirements_collections', 'requirements_roles'):
            src = os.path.join(cache_path, subfolder)
            dst = os.path.join(reqcache_path, subfolder)
            if os.path.exists(src) and not os.path.exists(dst):
                tmp_path = tempfile.mkdtemp(dir=base_path, prefix=f'.reqcache_{req_hash}_tmp_')
                try:
                    tmp_dst = os.path.join(tmp_path, subfolder)
                    shutil.copytree(src, tmp_dst, symlinks=True)
                    os.makedirs(reqcache_path, exist_ok=True)
                    os.rename(tmp_dst, dst)
                    logger.debug(f'Saved {subfolder} to requirements cache {reqcache_path}')
                except Exception:
                    logger.warning(f'Failed to save {subfolder} to requirements cache, cleaning up')
                    raise
                finally:
                    shutil.rmtree(tmp_path, ignore_errors=True)

            # Create a cached tarball for faster per-job copies (AAP-96176)
            tar_path = os.path.join(reqcache_path, f'{subfolder}.tar')
            if os.path.exists(dst) and not os.path.exists(tar_path):
                tmp_tar = tar_path + '.tmp'
                try:
                    with tarfile.open(tmp_tar, 'w') as tar:
                        tar.add(dst, arcname=subfolder)
                    os.rename(tmp_tar, tar_path)
                    logger.debug(f'Created tarball cache {tar_path}')
                except Exception:
                    logger.warning(f'Failed to create tarball cache {tar_path}')
                    if os.path.exists(tmp_tar):
                        os.remove(tmp_tar)
                    # Non-fatal: copytree fallback still works

    @staticmethod
    def make_local_copy(project, job_private_data_dir):
        """Copy project content (roles and collections) to a job private_data_dir

        :param object project: Either a project or a project update
        :param str job_private_data_dir: The root of the target ansible-runner folder
        """
        project_path = project.get_project_path(check_if_exists=False)
        destination_folder = os.path.join(job_private_data_dir, 'project')
        shutil.copytree(project_path, destination_folder, ignore=shutil.ignore_patterns('.git'), symlinks=True)

        # copy over the roles and collection cache to job folder
        cache_path = os.path.join(project.get_cache_path(), project.cache_id)
        subfolders = []
        if settings.AWX_COLLECTIONS_ENABLED:
            subfolders.append('requirements_collections')
        if settings.AWX_ROLES_ENABLED:
            subfolders.append('requirements_roles')
        for subfolder in subfolders:
            cache_subpath = os.path.join(cache_path, subfolder)
            if not os.path.exists(cache_subpath):
                # Fall back to requirements-hash-keyed cache (reqcache)
                hash_file = os.path.join(cache_path, '.requirements_hash')
                if os.path.exists(hash_file):
                    try:
                        with open(hash_file) as f:
                            req_hash = f.read().strip()
                        if req_hash:
                            reqcache_subpath = os.path.join(project.get_cache_path(), f'reqcache_{req_hash}', subfolder)
                            if os.path.exists(reqcache_subpath):
                                cache_subpath = reqcache_subpath
                                logger.debug(f'Using requirements cache for {subfolder} (hash {req_hash[:12]})')
                    except OSError:
                        pass
            if os.path.exists(cache_subpath):
                dest_subpath = os.path.join(job_private_data_dir, subfolder)
                # Prefer cached tarball for fewer file operations on SAN storage
                tar_path = cache_subpath + '.tar'
                if os.path.exists(tar_path):
                    try:
                        with tarfile.open(tar_path, 'r') as tar:
                            tar.extractall(path=job_private_data_dir, filter='data')
                        logger.debug('{0} {1} prepared {2} from tarball'.format(type(project).__name__, project.pk, dest_subpath))
                        continue
                    except Exception:
                        logger.warning(f'Failed to extract tarball {tar_path}, falling back to copytree')
                        if os.path.exists(dest_subpath):
                            shutil.rmtree(dest_subpath)
                shutil.copytree(cache_subpath, dest_subpath, symlinks=True)
                logger.debug('{0} {1} prepared {2} from cache'.format(type(project).__name__, project.pk, dest_subpath))

        pdd_plugins_path = os.path.join(job_private_data_dir, 'plugins_path')
        if not os.path.exists(pdd_plugins_path):
            os.mkdir(pdd_plugins_path)
        from awx.playbooks import library

        plugin_file_source = os.path.join(library.__path__[0], 'indirect_instance_count.py')
        plugin_file_dest = os.path.join(pdd_plugins_path, 'indirect_instance_count.py')
        shutil.copyfile(plugin_file_source, plugin_file_dest)

    def post_run_hook(self, instance, status):
        super(RunProjectUpdate, self).post_run_hook(instance, status)
        # To avoid hangs, very important to release lock even if errors happen here
        try:
            if self.runner_callback.playbook_new_revision:
                instance.scm_revision = self.runner_callback.playbook_new_revision
                instance.save(update_fields=['scm_revision'])
                if instance.scm_type and instance.scm_type != 'git':
                    project_path = instance.get_project_path(check_if_exists=False)
                    if project_path:
                        marker_path = os.path.join(project_path, SCM_REVISION_FILE)
                        try:
                            fd = os.open(marker_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o644)
                            with os.fdopen(fd, 'w') as f:
                                f.write(instance.scm_revision)
                        except OSError:
                            logger.warning(f'Could not write revision marker at {marker_path}')
            elif instance.scm_type and instance.scm_type != 'git' and status != 'successful':
                project_path = instance.get_project_path(check_if_exists=False)
                if project_path:
                    marker_path = os.path.join(project_path, SCM_REVISION_FILE)
                    try:
                        os.remove(marker_path)
                    except FileNotFoundError:
                        pass

            # Roles and collection folders copy to durable cache
            base_path = instance.get_cache_path()
            stage_path = os.path.join(base_path, 'stage')
            if status == 'successful' and 'install_' in instance.job_tags:
                # Clear other caches before saving this one, and if branch is overridden
                # do not clear cache for main branch, but do clear it for other branches
                self.clear_project_cache(base_path, keep_value=instance.project.cache_id)
                cache_path = os.path.join(base_path, instance.cache_id)
                if os.path.exists(stage_path):
                    if os.path.exists(cache_path):
                        logger.warning('Rewriting cache at {0}, performance may suffer'.format(cache_path))
                        shutil.rmtree(cache_path)
                    os.rename(stage_path, cache_path)
                    logger.debug('{0} wrote to cache at {1}'.format(instance.log_format, cache_path))

                self._sync_requirements_cache(base_path, cache_path)
            elif os.path.exists(stage_path):
                shutil.rmtree(stage_path)  # cannot trust content update produced
        finally:
            if instance.launch_type != 'sync':
                self.release_lock(instance.project)

        p = instance.project
        if instance.job_type == 'check' and status not in ('failed', 'canceled'):
            if self.runner_callback.playbook_new_revision:
                p.scm_revision = self.runner_callback.playbook_new_revision
            else:
                if status == 'successful':
                    logger.error("{} Could not find scm revision in check".format(instance.log_format))
            p.playbook_files = p.playbooks
            p.inventory_files = p.inventories
            p.save(update_fields=['scm_revision', 'playbook_files', 'inventory_files'])

    def build_execution_environment_params(self, instance, private_data_dir):
        if settings.IS_K8S:
            return {}

        params = super(RunProjectUpdate, self).build_execution_environment_params(instance, private_data_dir)
        project_path = instance.get_project_path(check_if_exists=False)
        cache_path = instance.get_cache_path()
        params.setdefault('container_volume_mounts', [])
        params['container_volume_mounts'].extend(
            [
                f"{project_path}:{project_path}:z",
                f"{cache_path}:{cache_path}:z",
            ]
        )
        return params

    def build_credentials_list(self, project_update):
        if project_update.credential:
            return [project_update.credential]
        return []


@task(queue=get_task_queuename)
class RunInventoryUpdate(SourceControlMixin, BaseTask):
    model = InventoryUpdate
    event_model = InventoryUpdateEvent
    callback_class = RunnerCallbackForInventoryUpdate

    def build_private_data(self, inventory_update, private_data_dir):
        """
        Return private data needed for inventory update.

        Returns a dict of the form
        {
            'credentials': {
                <awx.main.models.Credential>: <credential_decrypted_ssh_key_data>,
                <awx.main.models.Credential>: <credential_decrypted_ssh_key_data>,
                <awx.main.models.Credential>: <credential_decrypted_ssh_key_data>
            }
        }

        If no private data is needed, return None.
        """
        if inventory_update.source in InventorySource.injectors:
            injector = InventorySource.injectors[inventory_update.source]()
            return injector.build_private_data(inventory_update, private_data_dir)

    def build_env(self, inventory_update, private_data_dir, private_data_files=None):
        """Build environment dictionary for ansible-inventory.

        Most environment variables related to credentials or configuration
        are accomplished by the inventory source injectors (in this method)
        or custom credential type injectors (in main run method).
        """
        env = super(RunInventoryUpdate, self).build_env(inventory_update, private_data_dir, private_data_files=private_data_files)

        if private_data_files is None:
            private_data_files = {}
        # Pass inventory source ID to inventory script.
        env['INVENTORY_SOURCE_ID'] = str(inventory_update.inventory_source_id)
        env['INVENTORY_UPDATE_ID'] = str(inventory_update.pk)
        env.update(STANDARD_INVENTORY_UPDATE_ENV)

        injector = None
        if inventory_update.source in InventorySource.injectors:
            injector = InventorySource.injectors[inventory_update.source]()

        if injector is not None:
            env = injector.build_env(inventory_update, env, private_data_dir, private_data_files)

        if inventory_update.source == 'scm':
            for env_k in inventory_update.source_vars_dict:
                if str(env_k) not in env and str(env_k) not in settings.INV_ENV_VARIABLE_BLOCKED:
                    env[str(env_k)] = str(inventory_update.source_vars_dict[env_k])
        elif inventory_update.source == 'file':
            raise NotImplementedError('Cannot update file sources through the task system.')

        if inventory_update.source == 'scm' and inventory_update.source_project_update:
            env_key = 'ANSIBLE_COLLECTIONS_PATH'
            config_setting = 'collections_paths'
            folder = 'requirements_collections'
            default = '~/.ansible/collections:/usr/share/ansible/collections'

            config_values = read_ansible_config(os.path.join(private_data_dir, 'project'), [config_setting])

            paths = default.split(':')
            if env_key in env:
                for path in env[env_key].split(':'):
                    if path not in paths:
                        paths = [env[env_key]] + paths
            elif config_setting in config_values:
                for path in config_values[config_setting].split(':'):
                    if path not in paths:
                        paths = [config_values[config_setting]] + paths
            paths = [os.path.join(CONTAINER_ROOT, folder)] + paths
            env[env_key] = os.pathsep.join(paths)
        if 'ANSIBLE_COLLECTIONS_PATH' in env:
            paths = env['ANSIBLE_COLLECTIONS_PATH'].split(':')
        else:
            paths = ['~/.ansible/collections', '/usr/share/ansible/collections']
        paths.append('/usr/share/automation-controller/collections')
        env['ANSIBLE_COLLECTIONS_PATH'] = os.pathsep.join(paths)

        return env

    def write_args_file(self, private_data_dir, args):
        return self.write_private_data_file(private_data_dir, 'args', ' '.join(args))

    def build_args(self, inventory_update, private_data_dir, passwords):
        """Build the command line argument list for running an inventory
        import.
        """
        # Get the inventory source and inventory.
        inventory_source = inventory_update.inventory_source
        inventory = inventory_source.inventory

        if inventory is None:
            raise RuntimeError('Inventory Source is not associated with an Inventory.')

        args = ['ansible-inventory', '--list', '--export']

        # special case for constructed inventories, we pass source inventories from database
        # these must come in order, and in order _before_ the constructed inventory itself
        if inventory_update.inventory.kind == 'constructed':
            inventory_update.log_lifecycle("start_job_fact_cache")
            for input_inventory in inventory_update.inventory.input_inventories.all():
                args.append('-i')
                script_params = {"hostvars": True, "towervars": True}
                source_inv_path = self.write_inventory_file(input_inventory, private_data_dir, f'hosts_{input_inventory.id}', script_params)
                args.append(get_incontainer_path(source_inv_path, private_data_dir))
                # Include any facts from input inventories so they can be used in filters
                start_fact_cache(
                    input_inventory.hosts.only(*HOST_FACTS_FIELDS),
                    artifacts_dir=os.path.join(private_data_dir, 'artifacts', str(inventory_update.id)),
                    inventory_id=input_inventory.id,
                )

        # Add arguments for the source inventory file/script/thing
        rel_path = self.pseudo_build_inventory(inventory_update, private_data_dir)
        container_location = os.path.join(CONTAINER_ROOT, rel_path)
        source_location = os.path.join(private_data_dir, rel_path)

        args.append('-i')
        args.append(container_location)
        # Added this in order to allow older versions of ansible-inventory https://github.com/ansible/ansible/pull/79596
        # limit should be usable in ansible-inventory 2.15+
        if inventory_update.limit:
            args.append('--limit')
            args.append(inventory_update.limit)

        args.append('--output')
        args.append(os.path.join(CONTAINER_ROOT, 'artifacts', str(inventory_update.id), 'output.json'))

        if os.path.isdir(source_location):
            playbook_dir = container_location
        else:
            playbook_dir = os.path.dirname(container_location)
        args.extend(['--playbook-dir', playbook_dir])

        if inventory_update.verbosity:
            args.append('-' + 'v' * min(5, inventory_update.verbosity * 2 + 1))

        return args

    def should_use_fact_cache(self):
        return bool(self.instance.source == 'constructed')

    def build_inventory(self, inventory_update, private_data_dir):
        return None  # what runner expects in order to not deal with inventory

    def pseudo_build_inventory(self, inventory_update, private_data_dir):
        """Inventory imports are ran through a management command
        we pass the inventory in args to that command, so this is not considered
        to be "Ansible" inventory (by runner) even though it is
        Eventually, we would like to cut out the management command,
        and thus use this as the real inventory
        """
        src = inventory_update.source

        injector = None
        if inventory_update.source in InventorySource.injectors:
            injector = InventorySource.injectors[src]()

        if injector is not None:
            content = injector.inventory_contents(inventory_update, private_data_dir)
            # must be a statically named file
            self.write_private_data_file(private_data_dir, injector.filename, content, sub_dir='inventory', file_permissions=0o700)
            rel_path = os.path.join('inventory', injector.filename)
        elif src == 'scm':
            rel_path = os.path.join('project', inventory_update.source_path)

        return rel_path

    def build_playbook_path_relative_to_cwd(self, inventory_update, private_data_dir):
        return None

    def build_credentials_list(self, inventory_update):
        # All credentials not used by inventory source injector
        return inventory_update.get_extra_credentials()

    def populate_workload_identity_tokens(self, additional_credentials=None):
        """Also generate OIDC tokens for the cloud credential.

        The cloud credential is not in _credentials (it is handled by the
        inventory source injector), but it may still need a workload identity
        token generated for it.
        """
        cloud_cred = self.instance.get_cloud_credential()
        creds = list(additional_credentials or [])
        if cloud_cred:
            creds.append(cloud_cred)
        super().populate_workload_identity_tokens(additional_credentials=creds or None)
        # Override get_cloud_credential on this instance so the injector
        # uses the credential with OIDC context instead of doing a fresh
        # DB fetch that would lose it.
        if cloud_cred and cloud_cred.context:
            self.instance.get_cloud_credential = lambda: cloud_cred

    def build_project_dir(self, inventory_update, private_data_dir):
        source_project = None
        if inventory_update.inventory_source:
            source_project = inventory_update.inventory_source.source_project

        if inventory_update.source == 'scm':
            if not source_project:
                raise RuntimeError('Could not find project to run SCM inventory update from.')
            self.sync_and_copy(source_project, private_data_dir, scm_branch=inventory_update.inventory_source.scm_branch)
        else:
            # If source is not SCM make an empty project directory, content is built inside inventory folder
            super(RunInventoryUpdate, self).build_project_dir(inventory_update, private_data_dir)

    def post_run_hook(self, inventory_update, status):
        super(RunInventoryUpdate, self).post_run_hook(inventory_update, status)
        if status != 'successful':
            return  # nothing to save, step out of the way to allow error reporting

        inventory_update.refresh_from_db()
        private_data_dir = getattr(self, 'private_data_dir', None) or inventory_update.job_env['AWX_PRIVATE_DATA_DIR']
        expected_output = os.path.join(private_data_dir, 'artifacts', str(inventory_update.id), 'output.json')
        with open(expected_output) as f:
            data = json.load(f)

        # build inventory save options
        options = dict(
            overwrite=inventory_update.overwrite,
            overwrite_vars=inventory_update.overwrite_vars,
        )
        src = inventory_update.source

        if inventory_update.enabled_var:
            options['enabled_var'] = inventory_update.enabled_var
            options['enabled_value'] = inventory_update.enabled_value
        else:
            if getattr(settings, '%s_ENABLED_VAR' % src.upper(), False):
                options['enabled_var'] = getattr(settings, '%s_ENABLED_VAR' % src.upper())
            if getattr(settings, '%s_ENABLED_VALUE' % src.upper(), False):
                options['enabled_value'] = getattr(settings, '%s_ENABLED_VALUE' % src.upper())

        if inventory_update.host_filter:
            options['host_filter'] = inventory_update.host_filter

        if getattr(settings, '%s_EXCLUDE_EMPTY_GROUPS' % src.upper()):
            options['exclude_empty_groups'] = True
        if getattr(settings, '%s_INSTANCE_ID_VAR' % src.upper(), False):
            options['instance_id_var'] = getattr(settings, '%s_INSTANCE_ID_VAR' % src.upper())

        # Verbosity is applied to saving process, as well as ansible-inventory CLI option
        if inventory_update.verbosity:
            options['verbosity'] = inventory_update.verbosity

        handler = SpecialInventoryHandler(
            self.runner_callback.event_handler,
            signal_callback,
            verbosity=inventory_update.verbosity,
            job_timeout=self.get_instance_timeout(self.instance),
            start_time=inventory_update.started,
            counter=self.runner_callback.event_ct,
            initial_line=self.runner_callback.end_line,
        )
        inv_logger = logging.getLogger('awx.main.commands.inventory_import')
        formatter = inv_logger.handlers[0].formatter
        formatter.job_start = inventory_update.started
        handler.formatter = formatter
        inv_logger.handlers[0] = handler

        from awx.main.management.commands.inventory_import import Command as InventoryImportCommand

        cmd = InventoryImportCommand()
        try:
            # save the inventory data to database.
            # canceling exceptions will be handled in the global post_run_hook
            cmd.perform_update(options, data, inventory_update)
        except PermissionDenied as exc:
            logger.exception('License error saving {} content'.format(inventory_update.log_format))
            raise PostRunError(str(exc), status='error')
        except PostRunError:
            logger.exception('Error saving {} content, rolling back changes'.format(inventory_update.log_format))
            raise
        except Exception:
            logger.exception('Exception saving {} content, rolling back changes.'.format(inventory_update.log_format))
            raise PostRunError('Error occured while saving inventory data, see traceback or server logs', status='error', tb=traceback.format_exc())


@task(queue=get_task_queuename)
class RunAdHocCommand(BaseTask):
    """
    Run an ad hoc command using ansible.
    """

    model = AdHocCommand
    event_model = AdHocCommandEvent
    callback_class = RunnerCallbackForAdHocCommand

    def build_private_data(self, ad_hoc_command, private_data_dir):
        """
        Return SSH private key data needed for this ad hoc command (only if
        stored in DB as ssh_key_data).

        Returns a dict of the form
        {
            'credentials': {
                <awx.main.models.Credential>: <credential_decrypted_ssh_key_data>,
                <awx.main.models.Credential>: <credential_decrypted_ssh_key_data>,
                ...
            },
            'certificates': {
                <awx.main.models.Credential>: <signed SSH certificate data>,
                <awx.main.models.Credential>: <signed SSH certificate data>,
                ...
            }
        }
        """
        # If we were sent SSH credentials, decrypt them and send them
        # back (they will be written to a temporary file).
        creds = ad_hoc_command.credential
        private_data = {'credentials': {}}
        if creds and creds.has_input('ssh_key_data'):
            private_data['credentials'][creds] = creds.get_input('ssh_key_data', default='')
        if creds and creds.has_input('ssh_public_key_data'):
            private_data.setdefault('certificates', {})[creds] = creds.get_input('ssh_public_key_data', default='')
        return private_data

    def build_passwords(self, ad_hoc_command, runtime_passwords):
        """
        Build a dictionary of passwords for SSH private key, SSH user and
        sudo/su.
        """
        passwords = super(RunAdHocCommand, self).build_passwords(ad_hoc_command, runtime_passwords)
        cred = ad_hoc_command.credential
        if cred:
            for field in ('ssh_key_unlock', 'ssh_password', 'become_password'):
                value = runtime_passwords.get(field, cred.get_input('password' if field == 'ssh_password' else field, default=''))
                if value not in ('', 'ASK'):
                    passwords[field] = value
        return passwords

    def build_env(self, ad_hoc_command, private_data_dir, private_data_files=None):
        """
        Build environment dictionary for ansible.
        """
        env = super(RunAdHocCommand, self).build_env(ad_hoc_command, private_data_dir, private_data_files=private_data_files)
        # Set environment variables needed for inventory and ad hoc event
        # callbacks to work.
        env['AD_HOC_COMMAND_ID'] = str(ad_hoc_command.pk)
        env['INVENTORY_ID'] = str(ad_hoc_command.inventory.pk)
        env['INVENTORY_HOSTVARS'] = str(True)
        env['ANSIBLE_LOAD_CALLBACK_PLUGINS'] = '1'
        env['ANSIBLE_SFTP_BATCH_MODE'] = 'False'

        return env

    def build_args(self, ad_hoc_command, private_data_dir, passwords):
        """
        Build command line argument list for running ansible, optionally using
        ssh-agent for public/private key authentication.
        """
        creds = ad_hoc_command.credential
        ssh_username, become_username, become_method = '', '', ''
        if creds:
            ssh_username = creds.get_input('username', default='')
            become_method = creds.get_input('become_method', default='')
            become_username = creds.get_input('become_username', default='')
        else:
            become_method = None
            become_username = ""
        # Always specify the normal SSH user as root by default.  Since this
        # task is normally running in the background under a service account,
        # it doesn't make sense to rely on ansible's default of using the
        # current user.
        ssh_username = ssh_username or 'root'
        args = []
        if ad_hoc_command.job_type == 'check':
            args.append('--check')
        args.extend(['-u', sanitize_jinja(ssh_username)])
        if 'ssh_password' in passwords:
            args.append('--ask-pass')
        # We only specify sudo/su user and password if explicitly given by the
        # credential.  Credential should never specify both sudo and su.
        if ad_hoc_command.become_enabled:
            args.append('--become')
        if become_method:
            args.extend(['--become-method', sanitize_jinja(become_method)])
        if become_username:
            args.extend(['--become-user', sanitize_jinja(become_username)])
        if 'become_password' in passwords:
            args.append('--ask-become-pass')

        if ad_hoc_command.forks:  # FIXME: Max limit?
            args.append('--forks=%d' % ad_hoc_command.forks)
        if ad_hoc_command.diff_mode:
            args.append('--diff')
        if ad_hoc_command.verbosity:
            args.append('-%s' % ('v' * min(5, ad_hoc_command.verbosity)))

        if ad_hoc_command.limit:
            args.append(ad_hoc_command.limit)
        else:
            args.append('all')

        return args

    def build_extra_vars_file(self, ad_hoc_command, private_data_dir):
        extra_vars = dict()
        if ad_hoc_command.extra_vars_dict:
            redacted_extra_vars, removed_vars = extract_ansible_vars(ad_hoc_command.extra_vars_dict)
            if removed_vars:
                raise ValueError(_("{} are prohibited from use in ad hoc commands.").format(", ".join(removed_vars)))
            extra_vars.update(ad_hoc_command.extra_vars_dict)
        extra_vars.update(ad_hoc_command.awx_meta_vars())
        self._write_extra_vars_file(private_data_dir, extra_vars)

    def build_module_name(self, ad_hoc_command):
        return ad_hoc_command.module_name

    def build_module_args(self, ad_hoc_command):
        module_args = ad_hoc_command.module_args
        if settings.ALLOW_JINJA_IN_EXTRA_VARS != 'always':
            module_args = sanitize_jinja(module_args)
        return module_args

    def build_playbook_path_relative_to_cwd(self, job, private_data_dir):
        return None

    def get_password_prompts(self, passwords={}):
        d = super(RunAdHocCommand, self).get_password_prompts()
        d[r'Enter passphrase for .*:\s*?$'] = 'ssh_key_unlock'
        d[r'Bad passphrase, try again for .*:\s*?$'] = ''
        for method in PRIVILEGE_ESCALATION_METHODS:
            d[r'%s password.*:\s*?$' % (method[0])] = 'become_password'
            d[r'%s password.*:\s*?$' % (method[0].upper())] = 'become_password'
        d[r'BECOME password.*:\s*?$'] = 'become_password'
        d[r'SSH password:\s*?$'] = 'ssh_password'
        d[r'Password:\s*?$'] = 'ssh_password'
        return d


@task(queue=get_task_queuename)
class RunSystemJob(BaseTask):
    model = SystemJob
    event_model = SystemJobEvent
    callback_class = RunnerCallbackForSystemJob

    def build_execution_environment_params(self, system_job, private_data_dir):
        return {}

    def build_args(self, system_job, private_data_dir, passwords):
        args = ['awx-manage', system_job.job_type]
        try:
            # System Job extra_vars can be blank, must be JSON if not blank
            if system_job.extra_vars == '':
                json_vars = {}
            else:
                json_vars = json.loads(system_job.extra_vars)
            if system_job.job_type in ('cleanup_jobs', 'cleanup_activitystream'):
                if 'days' in json_vars:
                    args.extend(['--days', str(json_vars.get('days', 60))])
                if 'batch_size' in json_vars:
                    args.extend(['--batch-size', str(json_vars['batch_size'])])
                if 'dry_run' in json_vars and json_vars['dry_run']:
                    args.extend(['--dry-run'])
            if system_job.job_type == 'cleanup_jobs':
                args.extend(
                    ['--jobs', '--project-updates', '--inventory-updates', '--management-jobs', '--ad-hoc-commands', '--workflow-jobs', '--notifications']
                )
        except Exception:
            logger.exception("{} Failed to parse system job".format(system_job.log_format))
        return args

    def write_args_file(self, private_data_dir, args):
        return self.write_private_data_file(private_data_dir, 'args', ' '.join(args))

    def build_env(self, instance, private_data_dir, private_data_files=None):
        base_env = super(RunSystemJob, self).build_env(instance, private_data_dir, private_data_files=private_data_files)
        # TODO: this is able to run by turning off isolation
        # the goal is to run it a container instead
        env = dict(os.environ.items())
        env.update(base_env)
        return env

    def build_playbook_path_relative_to_cwd(self, job, private_data_dir):
        return None

    def build_inventory(self, instance, private_data_dir):
        return None
