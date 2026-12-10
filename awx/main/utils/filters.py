import re
from functools import reduce

from django.core.exceptions import FieldDoesNotExist
import pyparsing as pp
import logging
from logging import Filter

from django.apps import apps
from django.db import models
from django.conf import settings

from django_guid import get_guid
from django_guid.log_filters import CorrelationId

from awx import MODE
from awx.main.constants import LOGGER_BLOCKLIST
from awx.main.utils.common import get_search_fields

__all__ = ['SmartFilter', 'ExternalLoggerEnabled', 'DynamicLevelFilter']

logger = logging.getLogger('awx.main.utils')


class FieldFromSettings(object):
    """
    Field interface - defaults to getting value from setting
    if otherwise set, provided value will take precedence
        over value in settings
    """

    def __init__(self, setting_name):
        self.setting_name = setting_name

    def __get__(self, instance, type=None):
        if self.setting_name in getattr(instance, 'settings_override', {}):
            return instance.settings_override[self.setting_name]
        return getattr(settings, self.setting_name, None)

    def __set__(self, instance, value):
        if value is None:
            if hasattr(instance, 'settings_override'):
                instance.settings_override.pop('instance', None)
        else:
            if not hasattr(instance, 'settings_override'):
                instance.settings_override = {}
            instance.settings_override[self.setting_name] = value


def record_is_blocked(record):
    """Given a log record, return True if it is considered to be
    blocked, return False if not
    """
    for logger_name in LOGGER_BLOCKLIST:
        if record.name.startswith(logger_name):
            return True
    return False


class ExternalLoggerEnabled(Filter):
    enabled_loggers = FieldFromSettings('LOG_AGGREGATOR_LOGGERS')
    enabled_flag = FieldFromSettings('LOG_AGGREGATOR_ENABLED')

    def __init__(self, **kwargs):
        super(ExternalLoggerEnabled, self).__init__()
        for field_name, field_value in kwargs.items():
            if not isinstance(ExternalLoggerEnabled.__dict__.get(field_name, None), FieldFromSettings):
                raise Exception('%s is not a valid kwarg' % field_name)
            if field_value is None:
                continue
            setattr(self, field_name, field_value)

    def filter(self, record):
        """Filters out all log records if LOG_AGGREGATOR_ENABLED is False
        or if the particular logger is not in LOG_AGGREGATOR_LOGGERS
        should only be used for the external logger

        False - should not be logged
        True - should be logged
        """
        # Do not send exceptions to external logger
        if record_is_blocked(record):
            return False
        # General enablement
        if not self.enabled_flag:
            return False

        # Logger type enablement
        loggers = self.enabled_loggers
        if not loggers:
            return False
        if record.name.startswith('awx.analytics'):
            base_path, headline_name = record.name.rsplit('.', 1)
            return bool(headline_name in loggers)
        else:
            if '.' in record.name:
                base_name, trailing_path = record.name.split('.', 1)
            else:
                base_name = record.name
            return bool(base_name in loggers)


class DynamicLevelFilter(Filter):
    def filter(self, record):
        """Filters out logs that have a level below the threshold defined
        by the databse setting LOG_AGGREGATOR_LEVEL
        """
        if record_is_blocked(record):
            # Fine to write denied loggers to file, apply default filtering level
            cutoff_level = logging.WARNING
        else:
            try:
                cutoff_level = logging._nameToLevel[settings.LOG_AGGREGATOR_LEVEL]
            except Exception:
                cutoff_level = logging.WARNING

        return bool(record.levelno >= cutoff_level)


def string_to_type(t):
    if t == 'null':
        return None
    if t == 'true':
        return True
    elif t == 'false':
        return False

    if re.search(r'^[-+]?[0-9]+$', t):
        return int(t)

    if re.search(r'^[-+]?[0-9]+\.[0-9]+$', t):
        return float(t)

    return t


def get_model(name):
    return apps.get_model('main', name)


def _is_int_like(piece):
    """True when Django would compile this path component as an array index
    rather than an object key — int() with ValueError fallback, matching
    django.db.models.fields.json.compile_json_path."""
    try:
        int(piece)
    except (ValueError, TypeError):
        return False
    return True


class SmartFilter(object):
    SEARCHABLE_RELATIONSHIP = 'ansible_facts'

    @classmethod
    def _is_fact_path(cls, k):
        """True for the searchable relationship itself or its JSON-path
        children — not for fields that merely share the prefix (the Host model
        has a real ansible_facts_modified DateTimeField)."""
        return k == cls.SEARCHABLE_RELATIONSHIP or k.startswith(cls.SEARCHABLE_RELATIONSHIP + '__')

    class BoolOperand(object):
        def __init__(self, t):
            kwargs = dict()
            k, v = self._extract_key_value(t)
            k, v = self._json_path_to_contains(k, v)

            Host = get_model('host')
            search_kwargs = self._expand_search(k, v)
            if search_kwargs:
                kwargs.update(search_kwargs)
                q = reduce(lambda x, y: x | y, [models.Q(**{'%s__icontains' % _k: _v}) for _k, _v in kwargs.items()])
                self.result = Host.objects.filter(q)
            else:
                # detect loops and restrict access to sensitive fields
                # this import is intentional here to avoid a circular import
                from ansible_base.rest_filters.rest_framework.field_lookup_backend import FieldLookupBackend

                if SmartFilter._is_fact_path(k):
                    # JSON-path keys (KeyTransform chains and the __contains
                    # fallback) anchor entirely on the searchable relationship;
                    # their path pieces were validated during conversion, and
                    # the backend walker does not follow JSON transforms.
                    FieldLookupBackend().get_field_from_lookup(Host, SmartFilter.SEARCHABLE_RELATIONSHIP)
                else:
                    FieldLookupBackend().get_field_from_lookup(Host, k)
                kwargs[k] = v
                self.result = Host.objects.filter(**kwargs)

        def strip_quotes_traditional_logic(self, v):
            if type(v) is str and v.startswith('"') and v.endswith('"'):
                return v[1:-1]
            return v

        def strip_quotes_json_logic(self, v):
            if type(v) is str and v.startswith('"') and v.endswith('"') and v != '"null"':
                return v[1:-1]
            return v

        '''
        TODO: We should be able to express this in the grammar and let
              pyparsing do the heavy lifting.
        TODO: separate django filter requests from our custom json filter
              request so we don't process the key any. This could be
              accomplished using an allowed list or introspecting the
              relationship refered to to see if it's a jsonb type.
        '''

        def _json_path_to_contains(self, k, v):
            if not SmartFilter._is_fact_path(k):
                v = self.strip_quotes_traditional_logic(v)
                return (k, v)

            for match in models.JSONField.get_lookups().keys():
                match = '__{}'.format(match)
                if k.endswith(match):
                    if match == '__exact':
                        # appending __exact is basically a no-op, because that's
                        # what the query means if you leave it off
                        k = k[: -len(match)]
                    else:
                        logger.error('host_filter:{} does not support searching with {}'.format(SmartFilter.SEARCHABLE_RELATIONSHIP, match))

            # Strip off leading relationship key
            if k.startswith(SmartFilter.SEARCHABLE_RELATIONSHIP + '__'):
                strip_len = len(SmartFilter.SEARCHABLE_RELATIONSHIP) + 2
            else:
                strip_len = len(SmartFilter.SEARCHABLE_RELATIONSHIP)
            k = k[strip_len:]

            pieces = k.split('__')

            v = self.strip_quotes_json_logic(v)

            # Scalar and nested-object paths compile to the KeyTransform chain
            # on backends without JSONField __contains support (SQL Server and
            # SQLite): mssql-django implements KeyTransform via
            # JSON_VALUE/JSON_QUERY. Only PostgreSQL keeps __contains — the
            # jsonb_path_ops GIN index on ansible_facts backs the containment
            # operator, which extracted-key equality would bypass.
            from django.db import connection

            # Pieces colliding with JSONField lookup names (e.g. the fact key
            # addressed by ansible_facts__a__contains__exact=x) must not be
            # emitted as KeyTransform chains — Django would parse them as
            # lookups instead of fact keys.
            if (
                not connection.features.supports_json_field_contains
                and pieces
                and pieces != ['']
                and not any(piece.endswith('[]') for piece in pieces)
                and not any(piece in models.JSONField.get_lookups() for piece in pieces)
                # Integer-like components compile to array indexes in
                # KeyTransform chains, where the containment form treats them
                # as object keys — PostgreSQL (the reference behavior) keeps
                # object-key semantics, so these paths stay on containment.
                # Django's own integer detection is int() with ValueError
                # fallback (django.db.models.fields.json.compile_json_path),
                # which accepts "+0" and "-1" — mirror it exactly.
                and not any(_is_int_like(piece) for piece in pieces)
            ):
                key = '%s__%s' % (SmartFilter.SEARCHABLE_RELATIONSHIP, '__'.join(pieces))
                if v is None:
                    # Unquoted null. KeyTransformExact would compare against
                    # the *string* 'null' (JSONExact maps None to its JSON
                    # encoding), which inverts the result on these backends:
                    # JSON_VALUE returns SQL NULL for a JSON null, so the
                    # comparison matches hosts whose fact is the string
                    # "null" and never hosts whose fact is JSON null. Emit
                    # __isnull instead, and never match the string "null".
                    # What __isnull matches varies by backend (none of them
                    # match PostgreSQL's containment exactly): SQL Server
                    # (JSON_VALUE IS NULL) matches JSON null *and* missing
                    # keys; SQLite (Django core compiles JSON_TYPE(...) IS
                    # NULL, and JSON_TYPE of a JSON null is the string
                    # 'null') matches missing keys only; PostgreSQL keeps
                    # containment and matches JSON null only.
                    # Nested caveat: for chains like a__b__isnull the backend
                    # also matches when any ancestor level is missing or is
                    # not an object; PostgreSQL containment stays exact there.
                    return ('%s__isnull' % key, True)
                return (key, v)

            # Everything else — array-membership paths (the [] suffix means
            # "array contains this value", not equality) and backends with
            # containment support — keeps the JSONField __contains shape.
            assembled_k = '%s__contains' % (SmartFilter.SEARCHABLE_RELATIONSHIP)
            assembled_v = None

            last_v = None
            last_kv = None

            for i, piece in enumerate(pieces):
                new_kv = dict()
                if piece.endswith('[]'):
                    new_v = []
                    new_kv[piece[0:-2]] = new_v
                else:
                    new_v = dict()
                    new_kv[piece] = new_v

                if last_kv is None:
                    assembled_v = new_kv
                elif type(last_v) is list:
                    last_v.append(new_kv)
                elif type(last_v) is dict:
                    last_kv[list(last_kv.keys())[0]] = new_kv

                last_v = new_v
                last_kv = new_kv

            if type(last_v) is list:
                last_v.append(v)
            elif type(last_v) is dict:
                last_kv[list(last_kv.keys())[0]] = v

            return (assembled_k, assembled_v)

        def _extract_key_value(self, t):
            k = t[0]
            v = t[1] if len(t) > 1 else ""

            # Strip quotes from key
            if isinstance(k, str) and k.startswith('"') and k.endswith('"'):
                k = k[1:-1]

            # For quoted values, keep the quotes (strip_quotes_* will handle them later).
            # For unquoted values, convert to the appropriate Python type.
            if isinstance(v, str) and v.startswith('"') and v.endswith('"'):
                pass  # keep as-is, e.g. '"true"', '""', '"null"'
            else:
                v = string_to_type(v)

            return (k, v)

        def _expand_search(self, k, v):
            if 'search' not in k:
                return None
            if k != 'search' and SmartFilter._is_fact_path(k):
                # JSON fact paths (e.g. ansible_facts__a__search=x) address a
                # fact key named 'search', not a relationship search.
                return None

            model, relation = None, None
            if k == 'search':
                model = get_model('host')
            elif k.endswith('__search'):
                relation = k.split('__')[0]
                try:
                    model = get_model(relation)
                except LookupError:
                    raise pp.ParseException('No related field named %s' % relation)

            search_kwargs = {}
            if model is not None:
                search_fields = get_search_fields(model)
                for field in search_fields:
                    if relation is not None:
                        k = '{0}__{1}'.format(relation, field)
                    else:
                        k = field
                    search_kwargs[k] = v
            return search_kwargs

    class BoolBinOp(object):
        def __init__(self, t):
            self.result = None
            i = 2
            while i < len(t[0]):
                """
                Do NOT observe self.result. It will cause the sql query to be executed.
                We do not want that. We only want to build the query.
                """
                if isinstance(self.result, type(None)):
                    self.result = t[0][0].result
                right = t[0][i].result
                self.result = self.execute_logic(self.result, right)
                i += 2

    class BoolAnd(BoolBinOp):
        def execute_logic(self, left, right):
            return left & right

    class BoolOr(BoolBinOp):
        def execute_logic(self, left, right):
            return left | right

    @classmethod
    def query_from_string(cls, filter_string):
        """
        TODO:
        * handle keys with " via: a.\"b.c="yeah"
        * handle key with __ in it
        """
        filter_string_raw = filter_string
        filter_string = str(filter_string)

        unquoted = pp.CharsNotIn('()= \t\r\n"')
        unquoted.skipWhitespace = True
        quoted = pp.QuotedString('"', esc_char='\\', unquote_results=False)
        token = quoted | unquoted

        operand = token + pp.Suppress("=") + pp.Optional(token, default="")
        operand.set_parse_action(cls.BoolOperand)

        bool_expr = pp.infix_notation(
            operand,
            [
                (pp.Keyword("and"), 2, pp.OpAssoc.LEFT, cls.BoolAnd),
                (pp.Keyword("or"), 2, pp.OpAssoc.LEFT, cls.BoolOr),
            ],
        )

        try:
            res = bool_expr.parse_string(filter_string, parse_all=True)
        except (pp.ParseException, FieldDoesNotExist):
            raise RuntimeError("Invalid query %s" % filter_string_raw)

        if len(res) > 0:
            return res[0].result

        raise RuntimeError("Parsing the filter_string %s went terribly wrong" % filter_string)


class DefaultCorrelationId(CorrelationId):
    def filter(self, record):
        guid = get_guid() or '-'
        if MODE == 'development':
            guid = guid[:8]
        record.guid = guid
        return True
