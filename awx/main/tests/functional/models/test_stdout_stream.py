"""Unit-level tests for the backend-portable stdout streaming path.

The stream replaces the PostgreSQL COPY read; its byte contract matches
the corpus (and the sed pass it replaced): raw stdout values stream in
start_line order, literal backslash-escape line breaks (\\r\\n, as the
callback stores them) become real newlines, and no separator is added
between rows — event stdout self-terminates.
"""

import io
from unittest import mock

import pytest
from django.conf import settings

from awx.main.models import Job, JobEvent
from awx.main.models.unified_jobs import StdoutMaxBytesExceeded


def make_job_with_events(events):
    job = Job(name='stdout-stream-test', status='successful')
    job.save()
    for i, (start_line, stdout) in enumerate(events):
        JobEvent.objects.create(
            job=job,
            job_created=job.created,
            counter=i,
            start_line=start_line,
            end_line=start_line,
            stdout=stdout,
            event='playbook_on_ok',
        )
    return job


@pytest.mark.django_db
def test_stream_matches_copy_concatenation():
    job = make_job_with_events(
        [
            (0, 'PLAY [bench playbook]\\r\\n'),
            (1, 'TASK [role | task] ok\\r\\nfor host-1\\r\\n'),  # embedded escapes
            (2, ''),  # excluded by the stdout != '' slice
            (3, 'PLAY RECAP\\r\\nok: host-1\\r\\n'),
        ]
    )
    fd = job.result_stdout_raw_handle(enforce_max_bytes=False)
    content = fd.read()
    fd.close()
    assert content == ('PLAY [bench playbook]\nTASK [role | task] ok\nfor host-1\nPLAY RECAP\nok: host-1\n')


@pytest.mark.django_db
def test_stream_orders_by_start_line_not_insertion():
    job = make_job_with_events(
        [
            (7, 'second created\\r\\nfirst in stdout\\r\\n'),  # counter 0, pk first
            (2, 'first created\\r\\nsecond in stdout\\r\\n'),  # counter 1, pk second
        ]
    )
    fd = job.result_stdout_raw_handle(enforce_max_bytes=False)
    content = fd.read()
    fd.close()
    # start_line 2 sorts first; values self-terminate via their escaped breaks
    assert content == 'first created\nsecond in stdout\nsecond created\nfirst in stdout\n'


@pytest.mark.django_db
def test_max_bytes_guard_fires_before_streaming():
    job = make_job_with_events([(0, 'this is more than a few bytes of stdout')])
    # awx.conf's SettingsWrapper does not honor override_settings; patch the
    # registered setting object the way the rest of the test corpus does.
    with mock.patch.object(settings, 'STDOUT_MAX_BYTES_DISPLAY', 4):
        with pytest.raises(StdoutMaxBytesExceeded):
            job.result_stdout_raw_handle()  # the display path enforces the limit


@pytest.mark.django_db
def test_stringio_path_unchanged():
    job = make_job_with_events([(0, 'small display output\\r\\n')])
    fd = job.result_stdout_raw_handle()
    assert isinstance(fd, io.StringIO)
    assert fd.read() == 'small display output\n'
    fd.close()


@pytest.mark.django_db
def test_legacy_column_absent_is_no_legacy_stdout():
    """A schema without the deprecated stdout column has no legacy stdout.

    Fresh SQL Server test schemas are models-built and lack the column the
    unmanaged UnifiedJobDeprecatedStdout proxy maps onto; the legacy check
    must read as empty rather than fail column resolution before the
    event-stream path can run at all.
    """
    from django.db.utils import ProgrammingError

    from awx.main.models.unified_jobs import UnifiedJobDeprecatedStdout

    job = make_job_with_events([(0, 'streamed, not legacy\\r\\n')])
    with mock.patch.object(
        UnifiedJobDeprecatedStdout.objects,
        'get',
        side_effect=ProgrammingError('Invalid column name result_stdout_text'),
    ):
        fd = job.result_stdout_raw_handle(enforce_max_bytes=False)
        try:
            assert fd.read() == 'streamed, not legacy\n'
        finally:
            fd.close()


@pytest.mark.django_db
def test_download_file_unlinked_once_handle_opens():
    """The read handle holds the inode; the directory entry goes immediately.

    The COPY-era lifecycle (delete-on-GC + reopen-while-open) unlinked each
    download's temp file as soon as the read handle existed; downloads must
    never linger in JOBOUTPUT_ROOT until the 30-day purge task.
    """
    import os

    job = make_job_with_events([(0, 'download content\\r\\n')])
    fd = job.result_stdout_raw_handle(enforce_max_bytes=False)
    try:
        assert fd.read() == 'download content\n'
        assert not os.path.exists(fd.name)
    finally:
        fd.close()


@pytest.mark.django_db
def test_stream_failure_leaves_no_temp_file():
    import glob
    import os

    from django.conf import settings

    root = os.path.join(settings.JOBOUTPUT_ROOT, '*.out')
    before = set(glob.glob(root))
    job = make_job_with_events([(0, 'doomed\\r\\n')])
    with mock.patch.object(type(job), '_stream_event_stdout_to_fd', side_effect=RuntimeError('mid-stream boom')):
        with pytest.raises(RuntimeError):
            job.result_stdout_raw_handle(enforce_max_bytes=False)
    assert set(glob.glob(root)) == before
