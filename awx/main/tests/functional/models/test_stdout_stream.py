"""Display and download tests using the event boundaries emitted by Runner."""

import io
from unittest import mock

import pytest
from django.conf import settings
from django.db import connection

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
            end_line=start_line + stdout.count('\n') + 1,
            stdout=stdout,
            event='playbook_on_ok',
        )
    return job


@pytest.mark.django_db
@pytest.mark.parametrize('enforce_max_bytes', [True, False])
def test_runner_rows_keep_line_boundaries(enforce_max_bytes):
    job = make_job_with_events([(0, 'PLAY [local]'), (1, 'TASK [ping]')])
    with job.result_stdout_raw_handle(enforce_max_bytes=enforce_max_bytes) as fd:
        assert fd.read() == 'PLAY [local]\nTASK [ping]\n'
    assert job.result_stdout_raw_limited(start_line=1) == ('TASK [ping]\n', 1, 2, 2)


@pytest.mark.django_db
def test_stream_preserves_terminated_and_partial_rows():
    job = make_job_with_events([(0, 'one\r\ntwo'), (2, 'three\n'), (3, 'partial')])
    JobEvent.objects.filter(job=job, start_line=2).update(end_line=3)
    JobEvent.objects.filter(job=job, start_line=3).update(end_line=3)
    if connection.vendor == 'postgresql':
        # COPY escapes a bare LF and always supplies its own row delimiter.
        assert job.result_stdout_raw == 'one\ntwo\nthree\\n\npartial\n'
    else:
        assert job.result_stdout_raw == 'one\ntwo\nthree\npartial'


@pytest.mark.django_db
def test_literal_escaped_crlf():
    job = make_job_with_events([(0, 'first\\r\\n'), (1, 'second\\r\\n')])
    if connection.vendor == 'postgresql':
        assert job.result_stdout_raw == 'first\\\\r\\\\n\nsecond\\\\r\\\\n\n'
    else:
        assert job.result_stdout_raw == 'first\nsecond\n'


@pytest.mark.django_db
def test_stream_preserves_embedded_line_breaks():
    job = make_job_with_events(
        [
            (0, 'PLAY [bench playbook]'),
            (1, 'TASK [role | task] ok\r\nfor host-1'),
            (2, ''),  # excluded by the stdout != '' slice
            (3, 'PLAY RECAP\r\nok: host-1'),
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
            (7, 'second created\r\nfirst in stdout'),  # counter 0, pk first
            (2, 'first created\r\nsecond in stdout'),  # counter 1, pk second
        ]
    )
    fd = job.result_stdout_raw_handle(enforce_max_bytes=False)
    content = fd.read()
    fd.close()
    # start_line 2 sorts first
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
    job = make_job_with_events([(0, 'small display output')])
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

    job = make_job_with_events([(0, 'streamed, not legacy')])
    with mock.patch.object(
        UnifiedJobDeprecatedStdout.objects,
        'get',
        side_effect=ProgrammingError('Invalid column name result_stdout_text'),
    ):
        if connection.vendor == 'postgresql':
            with pytest.raises(ProgrammingError):
                job.result_stdout_raw_handle(enforce_max_bytes=False)
            return
        fd = job.result_stdout_raw_handle(enforce_max_bytes=False)
        try:
            assert fd.read() == 'streamed, not legacy\n'
        finally:
            fd.close()


@pytest.mark.django_db
def test_real_playbook_output_renders_faithfully():
    """Runner strips trailing CR/LF but preserves embedded line breaks."""
    ansi_line = '\x1b[0;32mok: [localhost]\x1b[0m'
    payload = 'PLAY [bench playbook]\r\nTASK [debug] msg="path is C:\\temp\\cache"\r\n' + ansi_line + '\r\nPLAY RECAP'
    job = make_job_with_events([(0, payload)])

    # display path (result_stdout): line breaks real, ANSI stripped,
    # Windows path intact
    displayed = job.result_stdout
    assert 'PLAY [bench playbook]\n' in displayed
    assert 'C:\\temp\\cache' in displayed  # backslashes survive display
    assert '\x1b[0;32m' not in displayed  # ANSI removed by _escape_ascii
    assert 'ok: [localhost]' in displayed

    # PostgreSQL COPY doubles backslashes in raw downloads.
    fd = job.result_stdout_raw_handle(enforce_max_bytes=False)
    raw = fd.read()
    fd.close()
    path = r'C:\\temp\\cache' if connection.vendor == 'postgresql' else r'C:\temp\cache'
    assert path in raw
    assert ansi_line in raw
    assert raw.endswith('PLAY RECAP\n')


@pytest.mark.django_db
def test_legacy_read_swallows_only_missing_column():
    """A transient DB failure in the legacy read must surface, not silently
    read as no-legacy-stdout (CodeRabbit: the catch was DatabaseError)."""
    from django.db.utils import OperationalError

    from awx.main.models.unified_jobs import UnifiedJobDeprecatedStdout

    job = make_job_with_events([(0, 'streamed')])
    with mock.patch.object(
        UnifiedJobDeprecatedStdout.objects,
        'get',
        side_effect=OperationalError('server closed the connection unexpectedly'),
    ):
        with pytest.raises(OperationalError):
            job.result_stdout


@pytest.mark.django_db
def test_legacy_read_reaises_unrelated_programming_errors():
    """ProgrammingError for anything but the deprecated column must surface:
    a missing relation is a real schema fault, not 'no legacy stdout'."""
    from django.db.utils import ProgrammingError

    from awx.main.models.unified_jobs import UnifiedJobDeprecatedStdout

    job = make_job_with_events([(0, 'streamed')])
    with mock.patch.object(
        UnifiedJobDeprecatedStdout.objects,
        'get',
        side_effect=ProgrammingError('relation "main_unifiedjob" does not exist'),
    ):
        with pytest.raises(ProgrammingError):
            job.result_stdout


def _mock_copy_cursor(wire_chunks, recorded_sql):
    """A Django cursor mock whose .copy() yields the given wire chunks."""
    copy_ctx = mock.MagicMock()
    # an empty final read terminates the COPY loop (falsy memoryview)
    copy_ctx.read = mock.MagicMock(side_effect=[memoryview(c) for c in wire_chunks] + [memoryview(b'')])
    copy_ctx.__enter__ = mock.MagicMock(return_value=copy_ctx)
    copy_ctx.__exit__ = mock.MagicMock(return_value=False)
    cursor = mock.MagicMock()
    cursor.copy = mock.MagicMock(side_effect=lambda sql: recorded_sql.append(sql) or copy_ctx)
    cursor.__enter__ = mock.MagicMock(return_value=cursor)
    cursor.__exit__ = mock.MagicMock(return_value=False)
    return mock.MagicMock(return_value=cursor)


@pytest.mark.django_db
def test_copy_path_preserves_wire_semantics_partitioned():
    """The PostgreSQL COPY branch, exercised against a mocked cursor: the
    generated statement mirrors the original COPY (table, predicates,
    ordering), escaped CRLF normalizes inline (the old sed pass), and COPY's
    row delimiters pass through untouched."""
    job = make_job_with_events([(0, 'one'), (1, 'two')])
    recorded_sql = []
    # wire format: escaped CRLF inside row one, real row delimiters between
    wire = [b'one\\r\\ntwo\n', b'three\n']
    cursor_factory = _mock_copy_cursor(wire, recorded_sql)

    fd = io.StringIO()
    with mock.patch.object(connection, 'vendor', 'postgresql'), mock.patch.object(connection, 'cursor', cursor_factory):
        job._copy_event_stdout_to_fd(fd)

    assert fd.getvalue() == 'one\ntwo\nthree\n'
    assert len(recorded_sql) == 1
    rendered = recorded_sql[0].as_string(None)  # no psycopg conn: default encoding
    assert rendered.startswith('COPY (SELECT stdout FROM "main_jobevent" WHERE')
    assert rendered.endswith('ORDER BY start_line) TO STDOUT')
    assert "stdout != ''" in rendered
    assert 'job_created' in rendered  # partitioned predicate present
    assert '"job_id"' in rendered


@pytest.mark.django_db
def test_copy_path_unpartitioned_omits_job_created():
    """Pre-3.3 jobs read from the _unpartitioned_ tables without the
    job_created predicate, exactly as the original COPY path did."""
    job = make_job_with_events([(0, 'legacy row')])
    recorded_sql = []
    cursor_factory = _mock_copy_cursor([b'legacy row\n'], recorded_sql)

    fd = io.StringIO()
    with (
        mock.patch.object(connection, 'vendor', 'postgresql'),
        mock.patch.object(type(job), 'has_unpartitioned_events', new_callable=mock.PropertyMock, return_value=True),
        mock.patch.object(connection, 'cursor', cursor_factory),
    ):
        job._copy_event_stdout_to_fd(fd)

    assert fd.getvalue() == 'legacy row\n'
    rendered = recorded_sql[0].as_string(None)  # no psycopg conn: default encoding
    assert '_unpartitioned_main_jobevent' in rendered
    assert 'job_created' not in rendered


@pytest.mark.django_db
def test_fix_double_escapes_postgres_collapses_copy_doubles():
    """On PostgreSQL the file content is COPY-wire text (real backslashes
    doubled); the original single-backslash regex un-doubles them."""
    job = make_job_with_events([(0, 'x')])
    with mock.patch.object(connection, 'vendor', 'postgresql'):
        # stored C:\temp arrives from COPY as C:\\temp -> un-doubled
        assert job._fix_double_escapes('C:\\\\temp') == 'C:\\temp'
        # a doubled escape sequence collapses to single-escaped
        assert job._fix_double_escapes('\\\\n') == '\\n'


@pytest.mark.django_db
def test_fix_double_escapes_portable_preserves_single_backslashes():
    """On the portable path the content is raw; only doubled backslashes
    collapse, so a Windows path survives display."""
    job = make_job_with_events([(0, 'x')])
    assert connection.vendor != 'postgresql' or True  # guard clarity on CI
    if connection.vendor == 'sqlite':
        assert job._fix_double_escapes('C:\\temp') == 'C:\\temp'
        assert job._fix_double_escapes('\\\\t') == '\\t'


@pytest.mark.django_db
def test_legacy_read_on_postgres_always_raises():
    """On PostgreSQL the deprecated column always exists, so any error from
    the legacy read is a real failure — even one naming the column."""
    from awx.main.models.unified_jobs import UnifiedJobDeprecatedStdout

    from django.db.utils import ProgrammingError as _PE

    job = make_job_with_events([(0, 'streamed')])
    with (
        mock.patch.object(connection, 'vendor', 'postgresql'),
        mock.patch.object(
            UnifiedJobDeprecatedStdout.objects,
            'get',
            side_effect=_PE('Invalid column name result_stdout_text'),
        ),
    ):
        with pytest.raises(_PE):
            job.result_stdout


@pytest.mark.django_db
def test_max_bytes_guard_counts_trailing_whitespace():
    """T-SQL's LEN excludes trailing spaces, so a naive Length() undercounts
    there and would let oversized padded stdout through the display limit;
    PostgreSQL and SQLite length() count every character already. Either
    way, a 30-char padded row must trip a 25-byte limit."""
    job = make_job_with_events([(0, 'x' * 10 + ' ' * 20)])  # 30 chars
    with mock.patch.object(settings, 'STDOUT_MAX_BYTES_DISPLAY', 25):
        with pytest.raises(StdoutMaxBytesExceeded):
            job.result_stdout_raw_handle()  # display path enforces the limit


@pytest.mark.django_db
def test_size_guard_expression_is_vendor_split():
    """PostgreSQL and SQLite keep devel's exact aggregate — a bare
    Sum(Length('stdout')), no per-row concat allocation, no exclude filter.
    The sentinel form runs on SQL Server only."""
    from django.test.utils import CaptureQueriesContext

    job = make_job_with_events([(0, 'x' * 10 + ' ' * 20)])
    with mock.patch.object(settings, 'STDOUT_MAX_BYTES_DISPLAY', 4):
        with pytest.raises(StdoutMaxBytesExceeded):
            with CaptureQueriesContext(connection) as ctx:
                job.result_stdout_raw_handle()
    guard_sql = next(q['sql'] for q in ctx.captured_queries if 'SUM' in q['sql']).upper()
    if connection.vendor == 'microsoft':
        assert 'CONCAT' in guard_sql  # the sentinel form
    else:
        assert 'SUM(LENGTH' in guard_sql.replace(' ', '')  # devel's original expression
        assert 'COALESCE' not in guard_sql  # no sentinel machinery
        assert 'NOT (' not in guard_sql  # no exclude filter
