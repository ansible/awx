import pytest

from awx.main.models import AdHocCommand, InventorySource, InventoryUpdate, Job
from awx.main.scheduler.dependency_graph import DependencyGraph


@pytest.fixture
def graph():
    return DependencyGraph()


def make_adhoc_command(inventory_id, id=None):
    return AdHocCommand(id=id, inventory_id=inventory_id)


def make_job(inventory_id, project_id=1, job_template_id=1, allow_simultaneous=False):
    return Job(
        inventory_id=inventory_id,
        project_id=project_id,
        job_template_id=job_template_id,
        allow_simultaneous=allow_simultaneous,
    )


def make_inventory_update(inventory_id, inventory_source_id=1):
    inventory_source = InventorySource(id=inventory_source_id, inventory_id=inventory_id)
    return InventoryUpdate(inventory_source=inventory_source)


def test_adhoc_command_is_not_marked_as_inventory_update(graph):
    adhoc = make_adhoc_command(inventory_id=1, id=1)

    graph.add_job(adhoc)

    assert graph.get_item(graph.INVENTORY_UPDATES, 1) is None
    assert graph.get_item(graph.ADHOC_COMMANDS, 1) is adhoc


def test_adhoc_command_does_not_block_job_on_same_inventory(graph):
    adhoc = make_adhoc_command(inventory_id=1, id=1)
    job = make_job(inventory_id=1)

    graph.add_job(adhoc)

    assert graph.task_blocked_by(job) is None


def test_adhoc_command_blocks_other_adhoc_command_on_same_inventory(graph):
    adhoc = make_adhoc_command(inventory_id=1, id=1)
    other_adhoc = make_adhoc_command(inventory_id=1, id=2)

    graph.add_job(adhoc)

    assert graph.task_blocked_by(other_adhoc) is adhoc


def test_adhoc_command_does_not_block_job_or_adhoc_on_other_inventory(graph):
    adhoc = make_adhoc_command(inventory_id=1, id=1)
    job = make_job(inventory_id=2)
    other_adhoc = make_adhoc_command(inventory_id=2, id=2)

    graph.add_job(adhoc)

    assert graph.task_blocked_by(job) is None
    assert graph.task_blocked_by(other_adhoc) is None


def test_inventory_update_still_blocks_adhoc_command_and_job(graph):
    inventory_update = make_inventory_update(inventory_id=1)
    adhoc = make_adhoc_command(inventory_id=1, id=1)
    job = make_job(inventory_id=1)

    graph.add_job(inventory_update)

    assert graph.task_blocked_by(adhoc) is inventory_update
    assert graph.task_blocked_by(job) is inventory_update
