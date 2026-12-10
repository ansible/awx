# Python
import pytest
from unittest import mock

# AWX
from awx.main.utils.filters import SmartFilter, ExternalLoggerEnabled

# Django
from django.db.models import Q


@pytest.mark.parametrize(
    'params, logger_name, expected',
    [
        # skip all records if enabled_flag = False
        ({'enabled_flag': False}, 'awx.main', False),
        # skip all records if the host is undefined
        ({'enabled_flag': True}, 'awx.main', False),
        # skip all records if underlying logger is used by handlers themselves
        ({'enabled_flag': True}, 'awx.main.utils.handlers', False),
        ({'enabled_flag': True, 'enabled_loggers': ['awx']}, 'awx.main', True),
        ({'enabled_flag': True, 'enabled_loggers': ['abc']}, 'awx.analytics.xyz', False),
        ({'enabled_flag': True, 'enabled_loggers': ['xyz']}, 'awx.analytics.xyz', True),
    ],
)
def test_base_logging_handler_skip_log(params, logger_name, expected, dummy_log_record):
    filter = ExternalLoggerEnabled(**params)
    dummy_log_record.name = logger_name
    assert filter.filter(dummy_log_record) is expected, (params, logger_name)


class Field(object):
    def __init__(self, name, related_model=None, __prevent_search__=None):
        self.name = name
        self.related_model = related_model
        self.__prevent_search__ = __prevent_search__


class Meta(object):
    def __init__(self, fields):
        self._fields = {f.name: f for f in fields}
        self.object_name = 'Host'
        self.fields_map = {}
        self.fields = self._fields.values()

    def get_field(self, f):
        return self._fields.get(f)


class mockObjects:
    def filter(self, *args, **kwargs):
        return Q(*args, **kwargs)


class mockUser:
    def __init__(self):
        print("Host user created")
        self._meta = Meta(fields=[Field(name='password', __prevent_search__=True)])


class mockHost:
    def __init__(self):
        print("Host mock created")
        self.objects = mockObjects()
        fields = [Field(name='name'), Field(name='description'), Field(name='created_by', related_model=mockUser()), Field(name='ansible_facts_modified')]
        self._meta = Meta(fields=fields)


class _ForceNoJsonContains:
    """Force the flag so KeyTransform expectations hold on any test database.

    Backends without JSONField __contains support (sqlite, SQL Server via
    mssql-django) compile scalar fact paths to KeyTransform chains; the
    default test database (sqlite) has the flag false natively, but pin it
    anyway so these classes hold under any settings module.
    """

    @pytest.fixture(autouse=True)
    def no_json_contains(self, monkeypatch):
        from django.db import connection

        monkeypatch.setattr(connection.features, 'supports_json_field_contains', False)


@mock.patch('awx.main.utils.filters.get_model', return_value=mockHost())
class TestSmartFilterQueryFromString(_ForceNoJsonContains):
    @mock.patch(
        'ansible_base.rest_filters.rest_framework.field_lookup_backend.get_fields_from_path', lambda model, path, **kwargs: ([model], path)
    )  # disable field filtering, because a__b isn't a real Host field
    @pytest.mark.parametrize(
        "filter_string,q_expected",
        [
            ('facts__facts__blank=""', Q(**{"facts__facts__blank": ""})),
            ('"facts__facts__ space "="f"', Q(**{"facts__facts__ space ": "f"})),
            ('"facts__facts__ e "=no_quotes_here', Q(**{"facts__facts__ e ": "no_quotes_here"})),
            ('a__b__c=3', Q(**{"a__b__c": 3})),
            ('a__b__c=3.14', Q(**{"a__b__c": 3.14})),
            ('a__b__c=true', Q(**{"a__b__c": True})),
            ('a__b__c=false', Q(**{"a__b__c": False})),
            ('a__b__c=null', Q(**{"a__b__c": None})),
            ('ansible_facts__a="true"', Q(**{"ansible_facts__a": "true"})),
            ('ansible_facts__a__exact="true"', Q(**{"ansible_facts__a": "true"})),
            # ('"a__b\"__c"="true"', Q(**{u"a__b\"__c": "true"})),
            # ('a__b\"__c="true"', Q(**{u"a__b\"__c": "true"})),
        ],
    )
    def test_query_generated(self, mock_get_host_model, filter_string, q_expected):
        q = SmartFilter.query_from_string(filter_string)
        assert str(q) == str(q_expected)

    @pytest.mark.parametrize(
        "filter_string",
        [
            'ansible_facts__facts__facts__blank=ansible_facts__a__b__c__ space  =ggg',
        ],
    )
    def test_invalid_filter_strings(self, mock_get_host_model, filter_string):
        with pytest.raises(RuntimeError) as e:
            SmartFilter.query_from_string(filter_string)
        assert str(e.value) == "Invalid query " + filter_string

    @pytest.mark.parametrize(
        "filter_string",
        [
            'created_by__password__icontains=pbkdf2search=foo or created_by__password__icontains=pbkdf2',
            'created_by__password__icontains=pbkdf2 or search=foo',
        ],
    )
    def test_forbidden_filter_string(self, mock_get_host_model, filter_string):
        with pytest.raises(Exception) as e:
            SmartFilter.query_from_string(filter_string)
        "Filtering on password is not allowed." in str(e)

    @pytest.mark.parametrize(
        "filter_string,q_expected",
        [
            ('(a=abc\u1f5e3def)', Q(**{"a": "abc\u1f5e3def"})),
            ('(ansible_facts__a=abc\u1f5e3def)', Q(**{"ansible_facts__a": "abc\u1f5e3def"})),
        ],
    )
    def test_unicode(self, mock_get_host_model, filter_string, q_expected):
        q = SmartFilter.query_from_string(filter_string)
        assert str(q) == str(q_expected)

    @pytest.mark.parametrize(
        "filter_string,q_expected",
        [
            ('(a=b)', Q(**{"a": "b"})),
            ('a=b and c=d', Q(**{"a": "b"}) & Q(**{"c": "d"})),
            ('(a=b and c=d)', Q(**{"a": "b"}) & Q(**{"c": "d"})),
            ('a=b or c=d', Q(**{"a": "b"}) | Q(**{"c": "d"})),
            ('(a=b and c=d) or (e=f)', (Q(**{"a": "b"}) & Q(**{"c": "d"})) | (Q(**{"e": "f"}))),
            (
                'a=b or a=d or a=e or a=z and b=h and b=i and b=j and b=k',
                Q(**{"a": "b"}) | Q(**{"a": "d"}) | Q(**{"a": "e"}) | Q(**{"a": "z"}) & Q(**{"b": "h"}) & Q(**{"b": "i"}) & Q(**{"b": "j"}) & Q(**{"b": "k"}),
            ),
        ],
    )
    def test_boolean_parenthesis(self, mock_get_host_model, filter_string, q_expected):
        q = SmartFilter.query_from_string(filter_string)
        assert str(q) == str(q_expected)

    @pytest.mark.parametrize(
        "filter_string,q_expected",
        [
            ('ansible_facts__a__b__c[]=3', Q(**{"ansible_facts__contains": {"a": {"b": {"c": [3]}}}})),
            ('ansible_facts__a__b__c[]=3.14', Q(**{"ansible_facts__contains": {"a": {"b": {"c": [3.14]}}}})),
            ('ansible_facts__a__b__c[]=true', Q(**{"ansible_facts__contains": {"a": {"b": {"c": [True]}}}})),
            ('ansible_facts__a__b__c[]=false', Q(**{"ansible_facts__contains": {"a": {"b": {"c": [False]}}}})),
            ('ansible_facts__a__b__c[]="true"', Q(**{"ansible_facts__contains": {"a": {"b": {"c": ["true"]}}}})),
            ('ansible_facts__a__b__c[]="hello world"', Q(**{"ansible_facts__contains": {"a": {"b": {"c": ["hello world"]}}}})),
            ('ansible_facts__a__b__c[]__d[]="foobar"', Q(**{"ansible_facts__contains": {"a": {"b": {"c": [{"d": ["foobar"]}]}}}})),
            ('ansible_facts__a__b__c[]__d="foobar"', Q(**{"ansible_facts__contains": {"a": {"b": {"c": [{"d": "foobar"}]}}}})),
            ('ansible_facts__a__b__c[]__d__e="foobar"', Q(**{"ansible_facts__contains": {"a": {"b": {"c": [{"d": {"e": "foobar"}}]}}}})),
            ('ansible_facts__a__b__c[]__d__e[]="foobar"', Q(**{"ansible_facts__contains": {"a": {"b": {"c": [{"d": {"e": ["foobar"]}}]}}}})),
            ('ansible_facts__a__b__c[]__d__e__f[]="foobar"', Q(**{"ansible_facts__contains": {"a": {"b": {"c": [{"d": {"e": {"f": ["foobar"]}}}]}}}})),
            (
                '(ansible_facts__a__b__c[]__d__e__f[]="foobar") and (ansible_facts__a__b__c[]__d__e[]="foobar")',
                Q(**{"ansible_facts__contains": {"a": {"b": {"c": [{"d": {"e": {"f": ["foobar"]}}}]}}}})
                & Q(**{"ansible_facts__contains": {"a": {"b": {"c": [{"d": {"e": ["foobar"]}}]}}}}),
            ),
            # ('"a__b\"__c"="true"', Q(**{u"a__b\"__c": "true"})),
            # ('a__b\"__c="true"', Q(**{u"a__b\"__c": "true"})),
        ],
    )
    def test_contains_query_generated(self, mock_get_host_model, filter_string, q_expected):
        q = SmartFilter.query_from_string(filter_string)
        assert str(q) == str(q_expected)

    @pytest.mark.parametrize(
        "filter_string,q_expected",
        [
            # ('a__b__c[]="true"', Q(**{u"a__b__c__contains": u"\"true\""})),
            ('ansible_facts__a="true"', Q(**{"ansible_facts__a": "true"})),
            # ('"a__b\"__c"="true"', Q(**{u"a__b\"__c": "true"})),
            # ('a__b\"__c="true"', Q(**{u"a__b\"__c": "true"})),
        ],
    )
    def test_contains_query_generated_unicode(self, mock_get_host_model, filter_string, q_expected):
        q = SmartFilter.query_from_string(filter_string)
        assert str(q) == str(q_expected)

    @pytest.mark.parametrize(
        "filter_string,q_expected",
        [
            # unquoted null compiles to __isnull on KeyTransform backends: a
            # JSON-null comparison against the string 'null' would instead
            # match hosts whose fact is the *string* "null" and never hosts
            # whose fact is JSON null (see _json_path_to_contains)
            ('ansible_facts__a=null', Q(**{"ansible_facts__a__isnull": True})),
            ('ansible_facts__c="null"', Q(ansible_facts__c='"null"')),
            ('ansible_facts__a=', Q(ansible_facts__a="")),
        ],
    )
    def test_contains_query_generated_null(self, mock_get_host_model, filter_string, q_expected):
        q = SmartFilter.query_from_string(filter_string)
        assert str(q) == str(q_expected)

    @pytest.mark.parametrize(
        "filter_string,q_expected",
        [
            ('group__search=foo', Q(Q(**{"group__name__icontains": "foo"}) | Q(**{"group__description__icontains": "foo"}))),
            (
                'search=foo and group__search=foo',
                Q(
                    Q(**{"name__icontains": "foo"}) | Q(**{"description__icontains": "foo"}),
                    Q(**{"group__name__icontains": "foo"}) | Q(**{"group__description__icontains": "foo"}),
                ),
            ),
            (
                'search=foo or ansible_facts__a=null',
                Q(Q(**{"name__icontains": "foo"}) | Q(**{"description__icontains": "foo"})) | Q(**{"ansible_facts__a__isnull": True}),
            ),
        ],
    )
    def test_search_related_fields(self, mock_get_host_model, filter_string, q_expected):
        q = SmartFilter.query_from_string(filter_string)
        assert str(q) == str(q_expected)


'''
#('"facts__quoted_val"="f\"oo"', 1),
#('facts__facts__arr[]="foo"', 1),
#('facts__facts__arr_nested[]__a[]="foo"', 1),
'''


@mock.patch('awx.main.utils.filters.get_model', return_value=mockHost())
class TestSmartFilterContainmentPaths:
    """PostgreSQL (and any backend with JSONField containment support) keeps
    the GIN-index-backed __contains shape for scalar fact paths; every
    fallback shape (null, quoted null, integer-like pieces, lookup-name
    collisions) is pinned here too, since it is the production backend that
    runs them."""

    @pytest.fixture(autouse=True)
    def json_contains_supported(self, monkeypatch):
        from django.db import connection

        monkeypatch.setattr(connection.features, 'supports_json_field_contains', True)

    @pytest.mark.parametrize(
        "filter_string,q_expected",
        [
            ('ansible_facts__a="true"', Q(**{"ansible_facts__contains": {"a": "true"}})),
            ('ansible_facts__a__b__c="x"', Q(**{"ansible_facts__contains": {"a": {"b": {"c": "x"}}}})),
            ('ansible_facts__a__b[]="x"', Q(**{"ansible_facts__contains": {"a": {"b": ["x"]}}})),
            # a fact key literally named 'search' stays a fact path
            ('ansible_facts__a__search=x', Q(**{"ansible_facts__contains": {"a": {"search": "x"}}})),
            # unquoted null keeps PostgreSQL containment: JSON null only
            ('ansible_facts__a=null', Q(**{"ansible_facts__contains": {"a": None}})),
            # the quoted-"null" value quirk predates the KeyTransform work
            ('ansible_facts__c="null"', Q(**{"ansible_facts__contains": {"c": '"null"'}})),
            ('ansible_facts__a=', Q(**{"ansible_facts__contains": {"a": ""}})),
            # integer-like components are object keys in the containment form
            # (PostgreSQL semantics), not array indexes
            ('ansible_facts__devices__0__model=x', Q(**{"ansible_facts__contains": {"devices": {"0": {"model": "x"}}}})),
            # pieces colliding with JSONField lookup names stay fact keys in
            # the containment shape, never parsed lookups — including the
            # explicit __isnull spelling a user could write
            ('ansible_facts__a__contains__exact=x', Q(**{"ansible_facts__contains": {"a": {"contains": "x"}}})),
            ('ansible_facts__a__isnull=true', Q(**{"ansible_facts__contains": {"a": {"isnull": True}}})),
            ('ansible_facts__exact__a=x', Q(**{"ansible_facts__contains": {"exact": {"a": "x"}}})),
        ],
    )
    def test_contains_query_generated_with_support(self, mock_get_host_model, filter_string, q_expected):
        q = SmartFilter.query_from_string(filter_string)
        assert str(q) == str(q_expected)


@mock.patch('awx.main.utils.filters.get_model', return_value=mockHost())
class TestSmartFilterSearchExpansion(_ForceNoJsonContains):
    """JSON fact paths never dispatch to relationship-search expansion, on any
    backend — ansible_facts__a__search addresses a fact key named 'search'."""

    def test_fact_path_with_search_key_stays_a_fact_path(self, mock_get_host_model):
        q = SmartFilter.query_from_string('ansible_facts__a__search=x')
        assert 'name__icontains' not in str(q)
        # the fact path survives: a KeyTransform chain (default on this
        # backend), never a relationship search over Host fields
        assert 'ansible_facts__a__search' in str(q)


@mock.patch('awx.main.utils.filters.get_model', return_value=mockHost())
class TestSmartFilterFallbackShapes(_ForceNoJsonContains):
    """Paths the KeyTransform compilation deliberately declines — lookup-name
    collisions and integer-like pieces — fall back to the containment shape
    even when the backend would prefer KeyTransform chains; unquoted null
    compiles to __isnull instead of a (backend-divergent) JSON-null equality."""

    @pytest.mark.parametrize(
        "filter_string,q_expected",
        [
            ('ansible_facts__a__b__c="x"', Q(**{"ansible_facts__a__b__c": "x"})),
            # unquoted null is emitted as __isnull on KeyTransform backends;
            # see _json_path_to_contains for the JSON-null/comparison trap
            ('ansible_facts__a=null', Q(**{"ansible_facts__a__isnull": True})),
            # a piece colliding with a JSONField lookup name stays a fact key
            # via the containment shape, never a parsed lookup
            ('ansible_facts__a__contains__exact=x', Q(**{"ansible_facts__contains": {"a": {"contains": "x"}}})),
            ('ansible_facts__a__isnull=true', Q(**{"ansible_facts__contains": {"a": {"isnull": True}}})),
            # integer-like components are object keys in the containment form
            # (PostgreSQL semantics), not array indexes — including the signed
            # and whitespace forms Django's int() parsing accepts
            ('ansible_facts__devices__0__model=x', Q(**{"ansible_facts__contains": {"devices": {"0": {"model": "x"}}}})),
            ('ansible_facts__devices__+0__model=x', Q(**{"ansible_facts__contains": {"devices": {"+0": {"model": "x"}}}})),
            ('ansible_facts__devices__-1__model=x', Q(**{"ansible_facts__contains": {"devices": {"-1": {"model": "x"}}}})),
        ],
    )
    def test_forced_key_transform(self, mock_get_host_model, filter_string, q_expected):
        q = SmartFilter.query_from_string(filter_string)
        assert str(q) == str(q_expected)


@mock.patch('awx.main.utils.filters.get_model', return_value=mockHost())
class TestSmartFilterPrefixFields(_ForceNoJsonContains):
    """Fields sharing the ansible_facts prefix (ansible_facts_modified) are
    real Host fields, not JSON fact paths."""

    @pytest.mark.parametrize(
        "filter_string,q_expected",
        [
            ('ansible_facts_modified=x', Q(**{"ansible_facts_modified": "x"})),
            ('ansible_facts_modified__exact=x', Q(**{"ansible_facts_modified__exact": "x"})),
        ],
    )
    def test_prefix_field_stays_a_host_field(self, mock_get_host_model, filter_string, q_expected):
        q = SmartFilter.query_from_string(filter_string)
        assert str(q) == str(q_expected)

    def test_prefix_field_search_raises_unknown_relation(self, mock_get_host_model):
        """With the real get_model, ansible_facts_modified is not a related
        model, so the relationship search fails with an unknown-relation
        error (mocked here selectively: only 'host' resolves)."""

        def selective_get_model(name):
            if name == 'host':
                return mockHost()
            raise LookupError('No related field named %s' % name)

        with mock.patch('awx.main.utils.filters.get_model', side_effect=selective_get_model):
            with pytest.raises(Exception):
                SmartFilter.query_from_string('ansible_facts_modified__search=x')
