"""Cross-dialect SQL compilation tests for SmartFilter (AAP-98734).

Validates that ansible_facts host filters compile to the expected backend
SQL — jsonb containment on PostgreSQL (GIN-index-backed ``@>``) versus
KeyTransform chains via ``JSON_VALUE``/``JSON_QUERY`` on SQL Server — rather
than only asserting the ``Q`` shape. Answers the ``ILike`` vs JSONB
question: scalar fact paths are JSON extraction on every backend; ``ILike``
is only for ``search=`` expansion.

Both dialect connections are fabricated (no live DB required); ``as_sql()``
only uses the compiler. Tests run under any ``DJANGO_SETTINGS_MODULE``
(sqlite/mssql/pg) — they do require ``mssql-django`` and ``psycopg`` to be
importable, which the ``awx_devel`` image provides.
"""

import pytest
from unittest import mock

from django.db.backends.postgresql.base import DatabaseWrapper as PGWrapper

from awx.main.utils.filters import SmartFilter

try:
    from ansible_base.backends.mssql.base import DatabaseWrapper as MSSQLWrapper

    HAS_MSSQL = True
except ImportError:  # pragma: no cover — mssql-django not installed in api-test image
    MSSQLWrapper = None  # type: ignore[assignment]
    HAS_MSSQL = False

_PG_SETTINGS = {
    "ENGINE": "django.db.backends.postgresql",
    "NAME": "dab_db",
    "USER": "dab",
    "PASSWORD": "dabing",
    "HOST": "dab_postgres",
    "PORT": "5432",
}

# Fabricated MSSQL settings — host/port are the container names so the
# wrapper's vendor is ``microsoft`` and its compiler emits the T-SQL
# dialect (``[bracket]`` quoting, ``JSON_VALUE`` etc). No connection is
# ever opened; only the compiler is used.
_MSSQL_SETTINGS = {
    "ENGINE": "ansible_base.backends.mssql",
    "NAME": "awx",
    "USER": "sa",
    "PASSWORD": "YourStrong!Passw0rd",
    "HOST": "mssql",
    "PORT": "1433",
    "OPTIONS": {
        "python_driver": "mssql_python",
        "extra_params": "Encrypt=yes;TrustServerCertificate=yes",
    },
}


def _pg_connection():
    return PGWrapper(_PG_SETTINGS, "pg_test")


def _mssql_connection():
    assert HAS_MSSQL and MSSQLWrapper is not None, "mssql-django not installed"
    # Pre-populate the version cache so as_sql() does not need to open a
    # real connection to fetch SERVERPROPERTY('ProductVersion').
    MSSQLWrapper._known_versions["mssql_test"] = 2025  # type: ignore[attr-defined]
    MSSQLWrapper._known_azures["mssql_test"] = False  # type: ignore[attr-defined]
    return MSSQLWrapper(_MSSQL_SETTINGS, "mssql_test")  # type: ignore[call-arg]


def _compile(filter_string, connection):
    """Return (sql, params, queryset) for filter_string using connection."""
    with mock.patch("awx.main.utils.filters.connection", connection):
        qs = SmartFilter.query_from_string(filter_string)
    compiler = qs.query.get_compiler(connection=connection)
    sql, params = compiler.as_sql()
    return sql, params, qs


# ---------------------------------------------------------------------------
# MSSQL (KeyTransform) — JSON_VALUE / JSON_QUERY, not ILIKE
# ---------------------------------------------------------------------------


@pytest.mark.skipif(not HAS_MSSQL, reason="mssql-django not installed")
class TestSmartFilterSQLMssql:
    """Scalar fact paths compile to JSON extraction on MSSQL."""

    @pytest.fixture(autouse=True)
    def mssql_conn(self):
        self.mssql_conn = _mssql_connection()
        return self.mssql_conn

    def test_scalar_string_uses_json_value_not_ilike(self):
        sql, params, qs = _compile('ansible_facts__a="true"', self.mssql_conn)
        assert "JSON_VALUE" in sql or "JSON_QUERY" in sql
        assert "ILIKE" not in sql
        assert "LIKE" not in sql or "JSON" in sql  # LIKE only via search=
        assert params == ("true",)
        assert "KeyTransform" in str(qs.query.where)
        assert "DataContains" not in str(qs.query.where)

    def test_nested_scalar_uses_dotted_json_path(self):
        sql, params, _qs = _compile('ansible_facts__env__tier="prod"', self.mssql_conn)
        assert "'$.env.tier'" in sql
        assert params == ("prod",)

    def test_explicit_exact_is_noop_on_keytransform(self):
        sql1, _, _ = _compile('ansible_facts__env__tier="prod"', self.mssql_conn)
        sql2, _, _ = _compile('ansible_facts__env__tier__exact="prod"', self.mssql_conn)
        assert sql1 == sql2

    def test_unquoted_null_becomes_is_null(self):
        sql, params, qs = _compile("ansible_facts__a=null", self.mssql_conn)
        assert "IS NULL" in sql
        assert params == ()
        assert "KeyTransformIsNull" in str(qs.query.where)

    def test_search_is_ilike_not_json(self):
        sql, params, _qs = _compile("search=foo", self.mssql_conn)
        assert "LIKE" in sql
        assert "ansible_facts" not in sql.lower() or "JSON" not in sql
        assert params == ("%foo%", "%foo%")

    def test_array_contains_is_not_supported(self):
        # Array-membership (the [] suffix) stays on containment, which
        # mssql-django does not implement — compilation raises.
        # The API translates this to 400; unit test pins the compiler error.
        from django.db.utils import NotSupportedError

        with pytest.raises(NotSupportedError, match="contains lookup is not supported"):
            _compile('ansible_facts__a__b__c[]="x"', self.mssql_conn)

    def test_fact_key_named_search_stays_json(self):
        sql, _, qs = _compile("ansible_facts__a__search=x", self.mssql_conn)
        assert "'$.a.search'" in sql
        assert "icontains" not in str(qs.query.where).lower()


# ---------------------------------------------------------------------------
# PG (containment) — @> with GIN index
# ---------------------------------------------------------------------------


class TestSmartFilterSQLPostgres:
    """Same filter strings on PG compile to jsonb containment (@>), not KeyTransform."""

    @pytest.fixture(autouse=True)
    def pg_conn(self):
        self.pg_conn = _pg_connection()
        return self.pg_conn

    def test_scalar_string_uses_containment(self):
        sql, params, qs = _compile('ansible_facts__a="true"', self.pg_conn)
        assert '"main_host"."ansible_facts" @> %s' in sql
        assert "JSON_VALUE" not in sql
        assert "DataContains" in str(qs.query.where)
        assert len(params) == 1
        assert hasattr(params[0], "adapted") or "a" in str(params[0])

    def test_nested_scalar_uses_containment(self):
        sql, params, _qs = _compile('ansible_facts__a__b__c="x"', self.pg_conn)
        assert "@>" in sql
        assert "a" in str(params[0])

    def test_array_contains_uses_containment(self):
        sql, params, _qs = _compile('ansible_facts__a__b__c[]="x"', self.pg_conn)
        assert "@>" in sql
        assert "'x'" in str(params[0]) or '"x"' in str(params[0])

    def test_null_uses_containment_not_is_null(self):
        sql, params, _qs = _compile("ansible_facts__a=null", self.pg_conn)
        assert "@>" in sql
        assert "IS NULL" not in sql
        assert "DataContains" in str(_qs.query.where)

    def test_search_is_still_ilike(self):
        sql, _params, _qs = _compile("search=foo", self.pg_conn)
        assert "LIKE" in sql
        assert "@>" not in sql

    def test_integer_like_piece_stays_object_key(self):
        sql, params, _qs = _compile("ansible_facts__devices__0__model=x", self.pg_conn)
        assert "@>" in sql
        # PG keeps object-key semantics: "0" as string key, not array index [0]
        assert '"0"' in str(params[0]) or "'0'" in str(params[0])

    def test_lookup_name_collision_stays_containment(self):
        sql, _, qs = _compile("ansible_facts__a__contains__exact=x", self.pg_conn)
        assert "@>" in sql
        assert "contains" in str(qs.query.where).lower()


# ---------------------------------------------------------------------------
# Manual snapshot helper (not for CI)
# ---------------------------------------------------------------------------


@pytest.mark.skip(reason="Manual inspection only — run with -s to see SQL")
def test_print_all_sql_snapshot():
    """Run with ``pytest -s -k test_print_all_sql_snapshot`` to dump SQL for
    every interesting filter on both backends."""
    if not HAS_MSSQL:
        pytest.skip("mssql-django not installed")
    mssql_conn = _mssql_connection()
    pg_conn = _pg_connection()
    cases = [
        'ansible_facts__a="true"',
        'ansible_facts__env__tier="prod"',
        'ansible_facts__a=null',
        'ansible_facts__a__b__c[]="x"',
        'ansible_facts__a__search=x',
        'search=foo',
        'ansible_facts__a__contains__exact=x',
        'ansible_facts__devices__0__model=x',
    ]
    for filt in cases:
        print(f"\n=== {filt} ===")
        try:
            mssql_sql, mssql_params, _ = _compile(filt, mssql_conn)
            print(f"MSSQL: {mssql_sql}  params={mssql_params}")
        except Exception as exc:  # noqa: BLE001
            print(f"MSSQL ERR: {exc}")
        try:
            pg_sql, pg_params, _ = _compile(filt, pg_conn)
            print(f"PG:    {pg_sql}  params={pg_params}")
        except Exception as exc:  # noqa: BLE001
            print(f"PG ERR: {exc}")
