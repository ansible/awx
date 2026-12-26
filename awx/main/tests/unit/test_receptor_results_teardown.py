"""Path A (awx): Receptor results-stream teardown before release.

These tests encode the behaviour the fix must provide. They fail on the current
devel tree and pass with the fix.

Also covers AAP-100028: a second signal arriving during cancel cleanup must not
raise inside that cleanup and wedge the dispatcher worker.
"""

import signal
import threading
import time
from unittest import mock

import pytest

from awx.main.tasks import receptor
from awx.main.tasks.signals import signal_state


@pytest.fixture(autouse=True)
def reset_signal_state():
    """Some tests arm signal_state by hand; never leave flags set for the next test."""
    signal_state.reset()
    yield
    signal_state.reset()


class FakeSock:
    def __init__(self, events, fail_second_shutdown=False, on_shutdown=None, unblock=None):
        self.events = events
        self.shutdown_calls = 0
        self.fail_second_shutdown = fail_second_shutdown
        self.on_shutdown = on_shutdown
        self.unblock = unblock

    def shutdown(self, how):
        if self.on_shutdown is not None:
            inject, self.on_shutdown = self.on_shutdown, None
            inject()
        self.shutdown_calls += 1
        if self.fail_second_shutdown and self.shutdown_calls > 1:
            raise OSError(107, 'Transport endpoint is not connected')
        self.events.append('sock-shutdown')
        if self.unblock is not None:
            self.unblock.set()

    def close(self):
        self.events.append('sock-close')


class FakeResultFile:
    def __init__(self, events):
        self.events = events

    def close(self):
        self.events.append('file-close')


def make_process_phase_job(result, processor=None):
    job = receptor.AWXReceptorJob.__new__(receptor.AWXReceptorJob)
    job.task = mock.Mock()
    job.task.runner_callback.extra_update_fields = {}
    job.runner_params = {}
    job.unit_id = 'unit-1'
    job.detached = False
    job.processor_failed = False
    job.stream_idle_timeout = None
    job.processor = processor if processor is not None else mock.Mock(return_value=result)
    return job


def make_ctl(events, sock=None, on_cancel=None):
    sock = sock if sock is not None else FakeSock(events)
    resultfile = FakeResultFile(events)
    ctl = mock.Mock()
    ctl.get_work_results.return_value = (sock, resultfile)

    def simple_command(command):
        if command.startswith('work release'):
            events.append('release')
        elif command.startswith('work force-release'):
            events.append('force-release')
        elif command.startswith('work cancel'):
            events.append('cancel')
            if on_cancel is not None:
                on_cancel()
            events.append('cancel-acked')
        return {}

    ctl.simple_command.side_effect = simple_command
    return ctl


def run_process_phase(job, ctl, signal=False):
    with (
        mock.patch.object(receptor.connections, 'close_all'),
        mock.patch.object(receptor, 'signal_callback', return_value=signal),
    ):
        return job._process_phase(receptor.ReceptorWork(ctl))


def test_process_phase_closes_results_on_success():
    events = []
    ctl = make_ctl(events)
    job = make_process_phase_job(mock.Mock(status='successful', rc=0))

    res = run_process_phase(job, ctl)

    assert res.status == 'successful'
    assert 'sock-shutdown' in events
    assert 'file-close' in events
    assert 'sock-close' in events
    assert events.index('sock-shutdown') < events.index('sock-close')


def test_results_teardown_precedes_work_release():
    events = []
    ctl = make_ctl(events)
    job = make_process_phase_job(mock.Mock(status='successful', rc=0))

    run_process_phase(job, ctl)
    job._receptor_release_work(receptor.ReceptorWork(ctl), 'successful')

    assert 'release' in events
    assert 'sock-shutdown' in events
    assert 'sock-close' in events
    assert events.index('sock-shutdown') < events.index('release')
    assert events.index('file-close') < events.index('release')
    assert events.index('sock-close') < events.index('release')


def test_cancel_path_tears_down_exactly_once():
    events = []
    ctl = make_ctl(events)
    job = make_process_phase_job(mock.Mock(status='canceled', rc=1))

    res = run_process_phase(job, ctl, signal=True)

    assert res.status == 'canceled'
    assert 'cancel' in events
    assert events.count('sock-shutdown') == 1
    assert events.count('sock-close') == 1
    assert 'file-close' in events


def test_error_path_closes_both_results_streams():
    """_process_phase closes the first stream and _handle_work_error closes its own."""
    first_events, second_events = [], []
    ctl = make_ctl(first_events)
    first_sock = FakeSock(first_events)
    first_file = FakeResultFile(first_events)
    second_sock = FakeSock(second_events)
    second_file = FakeResultFile(second_events)
    second_file.readlines = lambda: [b'boom\n']
    ctl.get_work_results.side_effect = [(first_sock, first_file), (second_sock, second_file)]

    def simple_command(command):
        if command.startswith('work status'):
            return {'StateName': 'Failed', 'StdoutSize': 5}
        return {}

    ctl.simple_command.side_effect = simple_command
    job = make_process_phase_job(mock.Mock(status='error', rc=1))
    job.task.runner_callback.event_ct = 0

    res = run_process_phase(job, ctl)

    assert res.status == 'error'
    assert 'sock-shutdown' in first_events
    assert 'file-close' in first_events
    assert 'sock-close' in first_events
    assert 'sock-shutdown' in second_events
    assert 'file-close' in second_events
    assert 'sock-close' in second_events


def test_adoption_process_phase_closes_before_release():
    """reattach_to_work_unit calls _process_phase standalone, then releases."""
    events = []
    ctl = make_ctl(events)
    job = make_process_phase_job(mock.Mock(status='successful', rc=0))

    run_process_phase(job, ctl)
    with mock.patch.object(receptor, '_finalize_adopted_job', return_value=None):
        job._receptor_release_work(receptor.ReceptorWork(ctl), 'successful')

    assert 'release' in events
    assert events.index('sock-shutdown') < events.index('release')
    assert events.index('file-close') < events.index('release')
    assert events.index('sock-close') < events.index('release')


def test_close_results_closes_socket_after_shutdown():
    events = []
    receptor.AWXReceptorJob._close_results(FakeSock(events), FakeResultFile(events))

    assert events == ['sock-shutdown', 'file-close', 'sock-close']


def test_close_results_swallows_teardown_errors():
    class BadSock:
        def shutdown(self, how):
            raise OSError(107, 'Transport endpoint is not connected')

        def close(self):
            raise ValueError('already closed')

    class BadFile:
        def close(self):
            raise OSError(9, 'Bad file descriptor')

    receptor.AWXReceptorJob._close_results(BadSock(), BadFile())
    receptor.AWXReceptorJob._close_results(None, None)


def test_cancel_path_unblocks_blocked_processor():
    """Cancel must yank the socket before joining the processor thread.

    A processor blocked on a slow/unreachable remote EN must not keep the
    dispatcher worker waiting for the executor join.
    """
    started = threading.Event()
    unblock = threading.Event()

    def blocking_processor(_resultfile):
        started.set()
        # Simulates a reader blocked on a slow remote EN. Only the socket
        # shutdown can release it.
        unblock.wait(timeout=5)
        return mock.Mock(status='successful', rc=0)

    def signal():
        started.wait(timeout=5)
        return True

    events = []
    ctl = make_ctl(events)
    sock = FakeSock(events)
    orig_shutdown = sock.shutdown

    def shutdown(how):
        orig_shutdown(how)
        unblock.set()

    sock.shutdown = shutdown
    ctl.get_work_results.return_value = (sock, FakeResultFile(events))

    job = make_process_phase_job(None)
    job.processor = blocking_processor

    start = time.monotonic()
    with (
        mock.patch.object(receptor.connections, 'close_all'),
        mock.patch.object(receptor, 'signal_callback', side_effect=signal),
    ):
        res = job._process_phase(receptor.ReceptorWork(ctl))
    elapsed = time.monotonic() - start

    assert started.is_set()
    assert res.status == 'canceled'
    assert elapsed < 3, f'cancel path waited {elapsed:.1f}s on the processor join'


def test_cancel_path_closes_stream_when_work_cancel_fails():
    """A failing work cancel must not re-open the executor-join hang."""
    started = threading.Event()
    unblock = threading.Event()

    def blocking_processor(_resultfile):
        started.set()
        unblock.wait(timeout=5)
        return mock.Mock(status='successful', rc=0)

    def signal():
        started.wait(timeout=5)
        return True

    events = []
    ctl = make_ctl(events)
    ctl.simple_command.side_effect = RuntimeError('control socket is gone')
    sock = FakeSock(events)
    orig_shutdown = sock.shutdown

    def shutdown(how):
        orig_shutdown(how)
        unblock.set()

    sock.shutdown = shutdown
    ctl.get_work_results.return_value = (sock, FakeResultFile(events))

    job = make_process_phase_job(None)
    job.processor = blocking_processor
    job.task.instance.cancel_flag = True  # a user cancel, so the signal path does send work cancel

    start = time.monotonic()
    with (
        mock.patch.object(receptor.connections, 'close_all'),
        mock.patch.object(receptor, 'signal_callback', side_effect=signal),
    ):
        # The signal path logs a failed cancel instead of raising; see AWXReceptorJob._process_phase.
        res = job._process_phase(receptor.ReceptorWork(ctl))
    elapsed = time.monotonic() - start

    assert res.status == 'canceled'

    assert 'sock-shutdown' in events
    assert 'sock-close' in events
    assert elapsed < 3, f'cancel path waited {elapsed:.1f}s on the processor join after work cancel failed'


def test_reattach_to_work_unit_orders_teardown_before_finalize_and_release():
    """The adoption caller must tear down, then finalize, then release."""
    events = []
    ctl = make_ctl(events)
    job = mock.Mock(work_unit_id='unit-1', id=1, pk=1, status='running')
    receptor_job = make_process_phase_job(mock.Mock(status='successful', rc=0))
    receptor_job.unit_id = 'unit-1'

    def finalize(*_args, **_kwargs):
        events.append('finalize')

    with (
        mock.patch.object(receptor.connections, 'close_all'),
        mock.patch.object(receptor, 'signal_callback', return_value=False),
        mock.patch.object(receptor, '_compute_adoption_dedup', return_value=(0, [], 0)),
        mock.patch.object(receptor, '_build_adoption_callback', return_value=mock.Mock()),
        mock.patch.object(receptor, '_get_or_create_private_data_dir', return_value='/tmp/adoption'),
        mock.patch.object(receptor, '_AdoptionTask', return_value=mock.Mock()),
        mock.patch.object(receptor, 'AWXReceptorJob', return_value=receptor_job),
        mock.patch.object(receptor, '_finalize_adopted_job', side_effect=finalize),
        mock.patch.object(receptor.shutil, 'rmtree'),
    ):
        assert receptor.reattach_to_work_unit(job, receptor.ReceptorWork(ctl)) is True

    assert 'finalize' in events
    assert 'release' in events
    assert events.index('sock-shutdown') < events.index('finalize')
    assert events.index('sock-close') < events.index('finalize')
    assert events.index('finalize') < events.index('release')


def run_process_phase_in_worker(job, ctl, unblock, timeout=2.5):
    """Run _process_phase the way the dispatcher does, and report whether it returned.

    Unlike run_process_phase(), signal_callback() stays real: the tests below arm
    signal_state by hand so the pre-armed-signal path is exercised.
    """
    done = threading.Event()
    errors = []

    def target():
        try:
            with (
                mock.patch.object(receptor.connections, 'close_all'),
                mock.patch.object(job, '_cancel_unit_on_signal', return_value=True),
                mock.patch.object(receptor, 'reset_receptor_connection'),
            ):
                job._process_phase(receptor.ReceptorWork(ctl))
        except BaseException as exc:  # noqa: BLE001 - a wedge is the failure mode we assert on
            errors.append(exc)
        finally:
            done.set()

    worker = threading.Thread(target=target, daemon=True, name='aap-100028-worker')
    worker.start()
    worker.join(timeout)
    wedged = worker.is_alive()
    if wedged:  # release the blocked thread so the test process can exit
        signal_state.raise_exception = False
        unblock.set()
        worker.join(1)
    return wedged, errors


def second_sigterm():
    """What the kernel does when another SIGTERM lands: set the flag, raise_if_needed()."""
    signal_state.set_signal_flag(for_signal=signal.SIGTERM)


def test_second_signal_during_teardown_does_not_wedge_worker():
    """AAP-100028: teardown must complete even if a signal arrives while it is running."""
    events = []
    unblock = threading.Event()
    sock = FakeSock(events, on_shutdown=second_sigterm, unblock=unblock)

    def blocking_processor(_resultfile):
        unblock.wait(timeout=10)
        return mock.Mock(status='successful', rc=0)

    job = make_process_phase_job(None, processor=blocking_processor)
    ctl = make_ctl(events, sock=sock)

    signal_state.reset()
    signal_state.signal_flags[signal.SIGTERM] = True  # first SIGTERM already delivered

    wedged, errors = run_process_phase_in_worker(job, ctl, unblock)

    assert not wedged, 'dispatcher worker stuck: results socket never shut down'
    assert not errors
    assert 'sock-shutdown' in events
    assert 'sock-close' in events


def test_second_signal_during_cancel_does_not_abort_the_cancel():
    """AAP-100028: a signal during `work cancel` must not discard the cancel command."""
    events = []
    unblock = threading.Event()
    sock = FakeSock(events, unblock=unblock)

    def blocking_processor(_resultfile):
        unblock.wait(timeout=10)
        return mock.Mock(status='successful', rc=0)

    job = make_process_phase_job(None, processor=blocking_processor)
    ctl = make_ctl(events, sock=sock, on_cancel=second_sigterm)

    signal_state.reset()
    signal_state.signal_flags[signal.SIGTERM] = True

    wedged, errors = run_process_phase_in_worker(job, ctl, unblock)

    assert not wedged
    assert not errors
    assert 'cancel-acked' in events, 'cancel command was aborted by the second signal'
    assert 'sock-shutdown' in events
