import copy
import pickle

import pytest

from awxkit.api.mixins.has_create import DSAdapter


class Inventory:
    pass


@pytest.fixture
def adapter():
    return DSAdapter('owner', {Inventory: 'my-inventory'})


@pytest.mark.parametrize(
    'duplicate',
    [copy.copy, copy.deepcopy, lambda obj: pickle.loads(pickle.dumps(obj))],
    ids=['copy', 'deepcopy', 'pickle'],
)
def test_ds_adapter_can_be_duplicated(adapter, duplicate):
    assert duplicate(adapter).inventory == 'my-inventory'


def test_ds_adapter_missing_dependency_raises_attribute_error(adapter):
    with pytest.raises(AttributeError, match='owner has no dependency "project"'):
        adapter.project


def test_uninitialized_ds_adapter_raises_attribute_error():
    with pytest.raises(AttributeError, match='has no dependency "inventory"'):
        DSAdapter.__new__(DSAdapter).inventory
