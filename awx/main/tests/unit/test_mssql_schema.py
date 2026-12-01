"""SQL Server schema compatibility of AWX models, run in CI rather than at startup.

DAB registers the equivalent system checks only for ansible_base apps, so this test applies
DAB's helpers to AWX apps. The helpers are private; replace them once DAB exposes a public API.
"""

import pytest
from django.apps import apps
from django.db import models

from ansible_base.lib.checks import (
    _composite_key_size_error,
    _composite_pk_key_size_error,
    _field_key_size_error,
    _is_indexed_or_unique,
    _local_fields,
    _model_keys,
)
from ansible_base.lib.fields import BoundedTextField

AWX_MODELS = [model for app_label in ('main', 'conf') for model in apps.get_app_config(app_label).get_models() if not model._meta.proxy]


@pytest.mark.parametrize('model', AWX_MODELS, ids=lambda model: model._meta.label)
def test_indexed_text_fields_are_bounded(model):
    "SQL Server stores an unbounded TextField as nvarchar(max), which cannot be part of an index key."
    unbounded = [
        field.name
        for field in _local_fields(model)
        if isinstance(field, models.TextField) and not isinstance(field, BoundedTextField) and _is_indexed_or_unique(field, model)
    ]
    assert not unbounded, f'{model._meta.label}: use BoundedTextField for indexed or unique text fields {unbounded}'


@pytest.mark.parametrize('model', AWX_MODELS, ids=lambda model: model._meta.label)
def test_bounded_text_index_keys_fit_sql_server(model):
    "Index keys containing a BoundedTextField must fit SQL Server's key-size limits."
    errors = [_field_key_size_error(model, field) for field in _local_fields(model)]
    errors += [_composite_key_size_error(model, key, unique) for key, unique in _model_keys(model)]
    errors.append(_composite_pk_key_size_error(model))
    messages = [error.msg for error in errors if error]
    assert not messages, messages
