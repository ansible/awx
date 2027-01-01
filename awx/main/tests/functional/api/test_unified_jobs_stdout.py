# -*- coding: utf-8 -*-

import base64
import json
import os
import re
import tempfile
import tracemalloc
from unittest import mock

from django.conf import settings
from django.core.signals import request_finished
from django.db import close_old_connections
from django.http import StreamingHttpResponse
from django.utils.encoding import smart_str
from django.utils.timezone import now as tz_now

import pytest

from awx.api.versioning import reverse
from awx.main.models import (
    Job,
    JobEvent,
    AdHocCommand,
    AdHocCommandEvent,
    Project,
    ProjectUpdate,
    ProjectUpdateEvent,
    InventoryUpdate,
    InventorySource,
    InventoryUpdateEvent,
    SystemJob,
    SystemJobEvent,
)
from awx.main.models.unified_jobs import StdoutMaxBytesExceeded


def _body(response):
    """Return a response's full body, consuming and closing it if it is streamed.

    Closing a response fires request_finished, whose close_old_connections
    receiver would close the test's database connection; like Django's test
    client, keep that receiver detached while closing.
    """
    if not response.streaming:
        return response.content
    try:
        return b''.join(response.streaming_content)
    finally:
        _close(response)


def _close(response):
    """Close a response without letting request_finished close the test's database connection."""
    request_finished.disconnect(close_old_connections)
    try:
        response.close()
    finally:
        request_finished.connect(close_old_connections)


@pytest.fixture(autouse=True)
def job_output_directory(tmp_path):
    # Keep stdout files local to each test without changing settings for the
    # rest of the suite (in particular, the default-settings snapshot tests).
    with mock.patch.object(settings, 'JOBOUTPUT_ROOT', str(tmp_path)):
        yield


def _mk_project_update(created=None):
    kwargs = {}
    if created:
        kwargs['created'] = created
    project = Project()
    project.save()
    return ProjectUpdate(project=project, **kwargs)


def _mk_inventory_update(created=None):
    kwargs = {}
    if created:
        kwargs['created'] = created
    source = InventorySource(source='ec2')
    source.save()
    iu = InventoryUpdate(inventory_source=source, source='e2', **kwargs)
    return iu


@pytest.mark.django_db
@pytest.mark.parametrize(
    'Parent, Child, relation, view',
    [
        [Job, JobEvent, 'job', 'api:job_stdout'],
        [AdHocCommand, AdHocCommandEvent, 'ad_hoc_command', 'api:ad_hoc_command_stdout'],
        [_mk_project_update, ProjectUpdateEvent, 'project_update', 'api:project_update_stdout'],
        [_mk_inventory_update, InventoryUpdateEvent, 'inventory_update', 'api:inventory_update_stdout'],
    ],
)
def test_text_stdout(sqlite_copy, Parent, Child, relation, view, get, admin):
    job = Parent()
    job.save()
    for i in range(3):
        Child(**{relation: job, 'stdout': 'Testing {}\n'.format(i), 'start_line': i}).save()
    url = reverse(view, kwargs={'pk': job.pk}) + '?format=txt'

    response = get(url, user=admin, expect=200)
    assert smart_str(response.content).splitlines() == ['Testing %d' % i for i in range(3)]


@pytest.mark.django_db
@pytest.mark.parametrize(
    'Parent, Child, relation, view',
    [
        [Job, JobEvent, 'job', 'api:job_stdout'],
        [AdHocCommand, AdHocCommandEvent, 'ad_hoc_command', 'api:ad_hoc_command_stdout'],
        [_mk_project_update, ProjectUpdateEvent, 'project_update', 'api:project_update_stdout'],
        [_mk_inventory_update, InventoryUpdateEvent, 'inventory_update', 'api:inventory_update_stdout'],
    ],
)
@pytest.mark.parametrize('download', [True, False])
def test_ansi_stdout_filtering(sqlite_copy, Parent, Child, relation, view, download, get, admin):
    job = Parent()
    job.save()
    for i in range(3):
        Child(**{relation: job, 'stdout': '\x1b[0;36mTesting {}\x1b[0m\n'.format(i), 'start_line': i}).save()
    url = reverse(view, kwargs={'pk': job.pk})

    # ansi codes in ?format=txt should get filtered
    fmt = "?format={}".format("txt_download" if download else "txt")
    response = get(url + fmt, user=admin, expect=200)
    assert smart_str(_body(response)).splitlines() == ['Testing %d' % i for i in range(3)]
    has_download_header = response.has_header('Content-Disposition')
    assert has_download_header if download else not has_download_header

    # ask for ansi and you'll get it
    fmt = "?format={}".format("ansi_download" if download else "ansi")
    response = get(url + fmt, user=admin, expect=200)
    assert smart_str(_body(response)).splitlines() == ['\x1b[0;36mTesting %d\x1b[0m' % i for i in range(3)]
    has_download_header = response.has_header('Content-Disposition')
    assert has_download_header if download else not has_download_header


@pytest.mark.django_db
@pytest.mark.parametrize(
    'Parent, Child, relation, view',
    [
        [Job, JobEvent, 'job', 'api:job_stdout'],
        [AdHocCommand, AdHocCommandEvent, 'ad_hoc_command', 'api:ad_hoc_command_stdout'],
        [_mk_project_update, ProjectUpdateEvent, 'project_update', 'api:project_update_stdout'],
        [_mk_inventory_update, InventoryUpdateEvent, 'inventory_update', 'api:inventory_update_stdout'],
    ],
)
def test_colorized_html_stdout(sqlite_copy, Parent, Child, relation, view, get, admin):
    job = Parent()
    job.save()
    for i in range(3):
        Child(**{relation: job, 'stdout': '\x1b[0;36mTesting {}\x1b[0m\n'.format(i), 'start_line': i}).save()
    url = reverse(view, kwargs={'pk': job.pk}) + '?format=html'

    response = get(url, user=admin, expect=200)
    assert '.ansi36 { color: #2dbaba; }' in smart_str(response.content)
    for i in range(3):
        assert '<span class="ansi36">Testing {}</span>'.format(i) in smart_str(response.content)


@pytest.mark.django_db
@pytest.mark.parametrize(
    'Parent, Child, relation, view',
    [
        [Job, JobEvent, 'job', 'api:job_stdout'],
        [AdHocCommand, AdHocCommandEvent, 'ad_hoc_command', 'api:ad_hoc_command_stdout'],
        [_mk_project_update, ProjectUpdateEvent, 'project_update', 'api:project_update_stdout'],
        [_mk_inventory_update, InventoryUpdateEvent, 'inventory_update', 'api:inventory_update_stdout'],
    ],
)
def test_stdout_line_range(sqlite_copy, Parent, Child, relation, view, get, admin):
    job = Parent()
    job.save()
    for i in range(20):
        Child(**{relation: job, 'stdout': 'Testing {}\n'.format(i), 'start_line': i}).save()
    url = reverse(view, kwargs={'pk': job.pk}) + '?format=html&start_line=5&end_line=10'

    response = get(url, user=admin, expect=200)
    assert re.findall('Testing [0-9]+', smart_str(response.content)) == ['Testing %d' % i for i in range(5, 10)]


@pytest.mark.django_db
def test_text_stdout_from_system_job_events(sqlite_copy, get, admin):
    created = tz_now()
    job = SystemJob(created=created)
    job.save()
    for i in range(3):
        SystemJobEvent(system_job=job, stdout='Testing {}\n'.format(i), start_line=i, job_created=created).save()
    url = reverse('api:system_job_detail', kwargs={'pk': job.pk})
    response = get(url, user=admin, expect=200)
    assert smart_str(response.data['result_stdout']).splitlines() == ['Testing %d' % i for i in range(3)]


@pytest.mark.django_db
def test_text_stdout_with_max_stdout(sqlite_copy, get, admin):
    created = tz_now()
    job = SystemJob(created=created)
    job.save()
    total_bytes = settings.STDOUT_MAX_BYTES_DISPLAY + 1
    large_stdout = 'X' * total_bytes
    SystemJobEvent(system_job=job, stdout=large_stdout, start_line=0, job_created=created).save()
    url = reverse('api:system_job_detail', kwargs={'pk': job.pk})
    response = get(url, user=admin, expect=200)
    assert response.data['result_stdout'] == (
        'Standard Output too large to display ({actual} bytes), only download supported for sizes over {max} bytes.'.format(
            actual=total_bytes, max=settings.STDOUT_MAX_BYTES_DISPLAY
        )
    )


@pytest.mark.django_db
def test_stdout_length_aggregate_sums_character_counts(settings):
    # The max-bytes guard sums stdout lengths in the database; an empty-string
    # row must count as 0 and must not make the whole SUM NULL. The guard raises
    # before any postgres-specific COPY, so the reported total is observable on
    # every backend.
    settings.STDOUT_MAX_BYTES_DISPLAY = 20
    created = tz_now()
    job = SystemJob(created=created)
    job.save()
    for line, text in enumerate(['abcd', '', 'h\u00e9llo', 'X' * 12]):  # 4 + 0 + 5 + 12 characters
        SystemJobEvent(system_job=job, stdout=text, start_line=line, job_created=created).save()

    # the legacy column is not present on every backend; this test is about the event aggregate
    with mock.patch.object(SystemJob, 'result_stdout_text', new_callable=mock.PropertyMock, return_value=''):
        with pytest.raises(StdoutMaxBytesExceeded) as exc_info:
            job.result_stdout_raw_handle(enforce_max_bytes=True)
    assert exc_info.value.total == 21
    assert exc_info.value.supported == 20


@pytest.mark.django_db
@pytest.mark.parametrize(
    'Parent, Child, relation, view',
    [
        [Job, JobEvent, 'job', 'api:job_stdout'],
        [AdHocCommand, AdHocCommandEvent, 'ad_hoc_command', 'api:ad_hoc_command_stdout'],
        [_mk_project_update, ProjectUpdateEvent, 'project_update', 'api:project_update_stdout'],
        [_mk_inventory_update, InventoryUpdateEvent, 'inventory_update', 'api:inventory_update_stdout'],
    ],
)
@pytest.mark.parametrize('fmt', ['txt', 'ansi'])
@mock.patch('awx.main.redact.UriCleaner.SENSITIVE_URI_PATTERN', mock.Mock(**{'search.return_value': None}))  # really slow for large strings
def test_max_bytes_display(sqlite_copy, Parent, Child, relation, view, fmt, get, admin):
    created = tz_now()
    job = Parent(created=created)
    job.save()
    total_bytes = settings.STDOUT_MAX_BYTES_DISPLAY + 1
    large_stdout = 'X' * total_bytes
    Child(**{relation: job, 'stdout': large_stdout, 'start_line': 0, 'job_created': created}).save()
    url = reverse(view, kwargs={'pk': job.pk})

    response = get(url + '?format={}'.format(fmt), user=admin, expect=200)
    assert smart_str(response.content) == (
        'Standard Output too large to display ({actual} bytes), only download supported for sizes over {max} bytes.'.format(
            actual=total_bytes, max=settings.STDOUT_MAX_BYTES_DISPLAY
        )
    )

    response = get(url + '?format={}_download'.format(fmt), user=admin, expect=200)
    assert smart_str(_body(response)) == large_stdout


@pytest.mark.django_db
@pytest.mark.parametrize('Cls, view', [[_mk_project_update, 'api:project_update_stdout'], [_mk_inventory_update, 'api:inventory_update_stdout']])
@pytest.mark.parametrize('fmt', ['txt', 'ansi', 'txt_download', 'ansi_download'])
def test_legacy_result_stdout_text_fallback(Cls, view, fmt, get, admin):
    # older versions of stored raw stdout in a raw text blob at
    # main_unifiedjob.result_stdout_text; this test ensures that fallback
    # works properly if no job events exist
    job = Cls()
    job.save()
    job.result_stdout_text = 'LEGACY STDOUT!'
    job.save()
    url = reverse(view, kwargs={'pk': job.pk})

    response = get(url + '?format={}'.format(fmt), user=admin, expect=200)
    assert smart_str(_body(response)) == 'LEGACY STDOUT!'


@pytest.mark.django_db
@pytest.mark.parametrize('Cls, view', [[_mk_project_update, 'api:project_update_stdout'], [_mk_inventory_update, 'api:inventory_update_stdout']])
@pytest.mark.parametrize('fmt', ['txt', 'ansi'])
@mock.patch('awx.main.redact.UriCleaner.SENSITIVE_URI_PATTERN', mock.Mock(**{'search.return_value': None}))  # really slow for large strings
def test_legacy_result_stdout_with_max_bytes(Cls, view, fmt, get, admin):
    job = Cls()
    job.save()
    total_bytes = settings.STDOUT_MAX_BYTES_DISPLAY + 1
    large_stdout = 'X' * total_bytes
    job.result_stdout_text = large_stdout
    job.save()
    url = reverse(view, kwargs={'pk': job.pk})

    response = get(url + '?format={}'.format(fmt), user=admin, expect=200)
    assert smart_str(response.content) == (
        'Standard Output too large to display ({actual} bytes), only download supported for sizes over {max} bytes.'.format(
            actual=total_bytes, max=settings.STDOUT_MAX_BYTES_DISPLAY
        )
    )

    response = get(url + '?format={}'.format(fmt + '_download'), user=admin, expect=200)
    assert smart_str(_body(response)) == large_stdout


@pytest.mark.django_db
@pytest.mark.parametrize(
    'Parent, Child, relation, view',
    [
        [Job, JobEvent, 'job', 'api:job_stdout'],
        [AdHocCommand, AdHocCommandEvent, 'ad_hoc_command', 'api:ad_hoc_command_stdout'],
        [_mk_project_update, ProjectUpdateEvent, 'project_update', 'api:project_update_stdout'],
        [_mk_inventory_update, InventoryUpdateEvent, 'inventory_update', 'api:inventory_update_stdout'],
    ],
)
@pytest.mark.parametrize('fmt', ['txt', 'ansi', 'txt_download', 'ansi_download'])
def test_text_with_unicode_stdout(sqlite_copy, Parent, Child, relation, view, get, admin, fmt):
    job = Parent()
    job.save()
    for i in range(3):
        Child(**{relation: job, 'stdout': 'オ{}\n'.format(i), 'start_line': i}).save()
    url = reverse(view, kwargs={'pk': job.pk}) + '?format=' + fmt

    response = get(url, user=admin, expect=200)
    assert smart_str(_body(response)).splitlines() == ['オ%d' % i for i in range(3)]


@pytest.mark.django_db
def test_unicode_with_base64_ansi(sqlite_copy, get, admin):
    created = tz_now()
    job = Job(created=created)
    job.save()
    for i in range(3):
        JobEvent(job=job, counter=i, stdout='オ{}\n'.format(i), start_line=i, job_created=created).save()
    url = reverse('api:job_stdout', kwargs={'pk': job.pk}) + '?format=json&content_encoding=base64'

    response = get(url, user=admin, expect=200)
    content = base64.b64decode(json.loads(smart_str(response.content))['content'])
    assert smart_str(content).splitlines() == ['オ%d' % i for i in range(3)]


@pytest.mark.django_db
@pytest.mark.parametrize('fmt', ['txt_download', 'ansi_download'])
def test_download_streams_and_closes_its_file(sqlite_copy, settings, tmp_path, mocker, fmt, get, admin):
    """A download streams stdout from a file no other process can see, and closes it.

    The file is unnamed, so JOBOUTPUT_ROOT stays empty while it is open, and
    the response closes it once the body has been sent.
    """
    settings.JOBOUTPUT_ROOT = str(tmp_path)
    job = Job()
    job.save()
    for i in range(3):
        JobEvent(job=job, stdout='Testing {}\n'.format(i), start_line=i).save()
    handle_spy = mocker.spy(Job, 'result_stdout_raw_handle')

    response = get(reverse('api:job_stdout', kwargs={'pk': job.pk}) + '?format=' + fmt, user=admin, expect=200)

    assert isinstance(response, StreamingHttpResponse)
    fd = handle_spy.spy_return
    assert not fd.closed
    assert os.listdir(tmp_path) == []
    assert smart_str(_body(response)).splitlines() == ['Testing %d' % i for i in range(3)]
    assert fd.closed
    assert os.listdir(tmp_path) == []


@pytest.mark.django_db
@pytest.mark.parametrize('source', ['events', 'legacy'])
def test_download_handle_is_unnamed_and_rewound(sqlite_copy, settings, tmp_path, mocker, source):
    """The download handle is read from the start, byte for byte, and leaves no file in JOBOUTPUT_ROOT.

    Line endings come back untranslated: a bare CR (progress output) and a
    CRLF must not be turned into LF on the way through the file.
    """
    settings.JOBOUTPUT_ROOT = str(tmp_path)
    job = Job()
    job.save()
    if source == 'legacy':
        mocker.patch.object(Job, 'result_stdout_text', new_callable=mock.PropertyMock, return_value='LEGACY\rSTDOUT!\r\n')
        expected = 'LEGACY\rSTDOUT!\r\n'
    else:
        JobEvent(job=job, stdout='50%\r100%\r\nsecond line\n', start_line=0).save()
        # A real CRLF pair arrives wire-escaped from COPY and normalizes to a
        # single newline (the same inline replace the portable path performs);
        # a bare \r progress cursor passes through untranslated in both paths.
        expected = '50%\r100%\nsecond line\n'

    with job.result_stdout_raw_handle(enforce_max_bytes=False) as fd:
        assert os.listdir(tmp_path) == []
        assert fd.read() == expected


@pytest.mark.django_db
def test_download_handle_closed_when_writing_fails(sqlite_copy, settings, tmp_path, mocker):
    """If building the download fails part way, its file is closed and nothing is left behind."""
    settings.JOBOUTPUT_ROOT = str(tmp_path)
    job = Job()
    job.save()
    JobEvent(job=job, stdout='partial\n', start_line=0).save()
    tempfile_spy = mocker.spy(tempfile, 'TemporaryFile')
    mocker.patch.object(Job, '_write_stdout', side_effect=RuntimeError('database went away'))

    with pytest.raises(RuntimeError):
        job.result_stdout_raw_handle(enforce_max_bytes=False)

    assert tempfile_spy.spy_return.closed
    assert os.listdir(tmp_path) == []


@pytest.mark.django_db
@pytest.mark.parametrize('fmt', ['txt_download', 'ansi_download'])
def test_download_response_memory_is_bound_by_chunks_not_stdout_size(mocker, fmt, get, admin):
    """Sending a download holds a few small chunks in memory, never the whole stdout.

    The stdout file is built before measuring, so only the view and response
    are measured: redaction reads at most 8 KB at a time, and a streamed
    response sends each chunk as it is produced. A response that collects its
    body first (HttpResponse joins an iterable into one bytes object) peaks
    at the full stdout size. One small download is sent first, unmeasured, so
    one-time costs (importing the URLconf and views) are not counted.
    """
    line = 'x' * 99 + '\n'
    lines = 200_000
    stdout_bytes = len(line) * lines  # about 20 MB
    fd = tempfile.TemporaryFile(mode='w+', encoding='utf-8', newline='')
    for _ in range(lines):
        fd.write(line)
    fd.seek(0)
    job = Job()
    job.save()
    url = reverse('api:job_stdout', kwargs={'pk': job.pk}) + '?format=' + fmt
    warm_up = tempfile.TemporaryFile(mode='w+', encoding='utf-8', newline='')
    warm_up.write(line)
    warm_up.seek(0)
    mocker.patch.object(Job, 'result_stdout_raw_handle', side_effect=[warm_up, fd])
    _body(get(url, user=admin, expect=200))

    tracemalloc.start()
    try:
        response = get(url, user=admin, expect=200)
        try:
            chunks = response.streaming_content if response.streaming else [response.content]
            sent = sum(len(chunk) for chunk in chunks)
        finally:
            _close(response)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    assert sent == stdout_bytes
    assert peak < 2 * 1024 * 1024, f'peak {peak} bytes while sending {stdout_bytes} bytes of stdout'
