"""AAP-100028: a signal storm during receptor cancel cleanup must not wedge the worker.

Reporter: AAP 2.6 / Controller 4.7.10 and 4.7.16. A second SIGTERM arriving while
AWXReceptorJob is still cleaning up after a cancel leaves
signal_state.raise_exception True (the bare `raise SignalExit()` does not clear it
the way raise_if_needed() does). The next signal therefore raises *inside* the
cleanup, and whatever that cleanup had not done yet never happens:

  * during screen teardown, the results socket is never shut down, so the
    processor thread stays blocked in readline() and the ThreadPoolExecutor
    __exit__ join never returns -> dispatcher worker stuck on RunJob;
  * during `work cancel`, the cancel command is aborted and discarded, so the
    job is recorded canceled while the work unit keeps running on the node.

Both tests drive the real _process_phase and the real signal_state. They fail on
devel b082892e and pass once the flag is cleared before cleanup runs.
"""

import signal
import threading
from unittest import mock

import pytest

from awx.main.tasks import receptor
from awx.main.tasks.signals import signal_state


@pytest.fixture(autouse=True)
def reset_signal_state():
    """These tests arm signal_state by hand; never leave flags set for the next test."""
    signal_state.reset()
    yield
    signal_state.reset()


class BlockingSock:
    """Results socket whose shutdown is what unblocks a readline()-blocked processor."""

    def __init__(self, events, unblock, on_shutdown=None):
        self.events = events
        self.unblock = unblock
        self.on_shutdown = on_shutdown

    def shutdown(self, how):
        if self.on_shutdown is not None:
            inject, self.on_shutdown = self.on_shutdown, None
            inject()
        self.events.append('sock-shutdown')
        self.unblock.set()

    def close(self):
        self.events.append('sock-close')


class FakeResultFile:
    def __init__(self, events):
        self.events = events

    def close(self):
        self.events.append('file-close')

    def readline(self):
        return b''


def make_job(unblock):
    job = receptor.AWXReceptorJob.__new__(receptor.AWXReceptorJob)
    job.task = mock.Mock()
    job.task.runner_callback.extra_update_fields = {}
    job.runner_params = {}
    job.unit_id = 'unit-1'
    job.detached = False
    job.processor_failed = False
    job.stream_idle_timeout = None
    job.processor = lambda reader: (unblock.wait(10), mock.Mock(status='successful', rc=0))[1]
    return job


def make_ctl(sock, resultfile, events, on_cancel=None):
    ctl = mock.Mock()
    ctl.get_work_results.return_value = (sock, resultfile)

    def simple_command(command):
        if command.startswith('work cancel'):
            events.append('cancel-sent')
            if on_cancel is not None:
                on_cancel()
            events.append('cancel-acked')
        return {}

    ctl.simple_command.side_effect = simple_command
    return ctl


def run_in_worker(job, ctl, unblock, timeout=2.5):
    """Run _process_phase the way the dispatcher does, and report whether it returned."""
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
    """Teardown must complete even if a signal arrives while it is running."""
    events = []
    unblock = threading.Event()
    sock = BlockingSock(events, unblock, on_shutdown=second_sigterm)
    resultfile = FakeResultFile(events)
    job = make_job(unblock)
    ctl = make_ctl(sock, resultfile, events)

    signal_state.reset()
    signal_state.signal_flags[signal.SIGTERM] = True  # first SIGTERM already delivered

    wedged, errors = run_in_worker(job, ctl, unblock)

    assert not wedged, 'dispatcher worker stuck: results socket never shut down'
    assert not errors
    assert 'sock-shutdown' in events
    assert 'sock-close' in events


def test_second_signal_during_cancel_does_not_abort_the_cancel():
    """A signal during `work cancel` must not discard the cancel command."""
    events = []
    unblock = threading.Event()
    sock = BlockingSock(events, unblock)
    resultfile = FakeResultFile(events)
    job = make_job(unblock)
    ctl = make_ctl(sock, resultfile, events, on_cancel=second_sigterm)

    signal_state.reset()
    signal_state.signal_flags[signal.SIGTERM] = True

    wedged, errors = run_in_worker(job, ctl, unblock)

    assert not wedged
    assert not errors
    assert 'cancel-acked' in events, 'cancel command was aborted by the second signal'
    assert 'sock-shutdown' in events
