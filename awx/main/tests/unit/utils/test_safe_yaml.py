# -*- coding: utf-8 -*-

from copy import copy, deepcopy
import pytest
import yaml
from awx.main.utils.safe_yaml import safe_dump


@pytest.mark.parametrize('value', [None, 1, 1.5, []])
def test_native_types(value):
    # Native non-string types should dump the same way that `yaml.safe_dump` does
    assert safe_dump(value) == yaml.safe_dump(value)


def test_empty():
    assert safe_dump({}) == ''


def test_raw_string():
    assert safe_dump('foo') == "!unsafe 'foo'\n"


def test_kv_null():
    assert safe_dump({'a': None}) == "!unsafe 'a': null\n"


def test_kv_null_safe():
    assert safe_dump({'a': None}, {'a': None}) == "a: null\n"


def test_kv_null_unsafe():
    assert safe_dump({'a': ''}, {'a': None}) == "!unsafe 'a': ''\n"


def test_kv_int():
    assert safe_dump({'a': 1}) == "!unsafe 'a': 1\n"


def test_kv_float():
    assert safe_dump({'a': 1.5}) == "!unsafe 'a': 1.5\n"


def test_kv_unsafe():
    assert safe_dump({'a': 'b'}) == "!unsafe 'a': !unsafe 'b'\n"


def test_kv_unsafe_unicode():
    assert safe_dump({'a': '🐉'}) == '!unsafe \'a\': !unsafe "\\U0001F409"\n'


def test_kv_unsafe_in_list():
    assert safe_dump({'a': ['b']}) == "!unsafe 'a':\n- !unsafe 'b'\n"


def test_kv_unsafe_in_mixed_list():
    assert safe_dump({'a': [1, 'b']}) == "!unsafe 'a':\n- 1\n- !unsafe 'b'\n"


def test_kv_unsafe_deep_nesting():
    yaml = safe_dump({'a': [1, [{'b': {'c': [{'d': 'e'}]}}]]})
    for x in ('a', 'b', 'c', 'd', 'e'):
        assert "!unsafe '{}'".format(x) in yaml


def test_kv_unsafe_multiple():
    assert safe_dump({'a': 'b', 'c': 'd'}) == '\n'.join(["!unsafe 'a': !unsafe 'b'", "!unsafe 'c': !unsafe 'd'", ""])


def test_safe_marking():
    assert safe_dump({'a': 'b'}, safe_dict={'a': 'b'}) == "a: b\n"


def test_safe_marking_mixed():
    assert safe_dump({'a': 'b', 'c': 'd'}, safe_dict={'a': 'b'}) == '\n'.join(["a: b", "!unsafe 'c': !unsafe 'd'", ""])


def test_safe_marking_deep_nesting():
    deep = {'a': [1, [{'b': {'c': [{'d': 'e'}]}}]]}
    yaml = safe_dump(deep, deepcopy(deep))
    for x in ('a', 'b', 'c', 'd', 'e'):
        assert "!unsafe '{}'".format(x) not in yaml


def test_deep_diff_unsafe_marking():
    deep = {'a': [1, [{'b': {'c': [{'d': 'e'}]}}]]}
    jt_vars = deepcopy(deep)
    deep['a'][1][0]['b']['z'] = 'not safe'
    yaml = safe_dump(deep, jt_vars)
    assert "!unsafe 'z'" in yaml


class ReResolvingLoader(yaml.SafeLoader):
    """Reads !unsafe values as ansible-core 2.19+ does: the type is inferred from the text, even if it was quoted"""

    def construct_yaml_unsafe(self, node):
        copied = copy(node)
        copied.tag = self.resolve(type(node), node.value, (True, False))
        return self.construct_object(copied, deep=True)


ReResolvingLoader.add_constructor('!unsafe', ReResolvingLoader.construct_yaml_unsafe)


@pytest.mark.parametrize(
    'value',
    ['', '~', 'null', 'true', 'No', 'on', '123', '0x1F', '1_000', '1:30', '1.5', '.inf', '2026-01-01', '2026-13-45', '<<', '=', '!', '&', '*', 'true\n'],
)
def test_strings_that_look_like_other_types_stay_strings(value):
    dumped = safe_dump({'a': value, value: [value]})
    assert yaml.load(dumped, Loader=ReResolvingLoader) == {'a': value, value: [value]}


@pytest.mark.parametrize(
    'value',
    ['{{ 7 * 7 }}', '{% raw %}', '{# comment #}', '123{{ x }}', 'true\n{{ x }}', '2026-01-01 {{ x }}', '#jinja2: variable_start_string:"[["', 'hello'],
)
def test_other_strings_stay_unsafe(value):
    dumped = safe_dump({'a': value})
    assert dumped.startswith("!unsafe 'a': !unsafe ")
    assert yaml.load(dumped, Loader=ReResolvingLoader) == {'a': value}
