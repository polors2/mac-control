"""Unit tests for the standard-library JSON Schema subset in contract_check.py."""
import json
from pathlib import Path
import tempfile
import unittest

from contract_check import validate


class TypeTests(unittest.TestCase):
    def test_each_type(self):
        samples = {'null': None, 'boolean': True, 'object': {}, 'array': [], 'string': 's', 'number': 1.5,
                   'integer': 3}
        accepted = {'null': {'null'}, 'boolean': {'boolean'}, 'object': {'object'}, 'array': {'array'},
                    'string': {'string'}, 'number': {'number', 'integer'}, 'integer': {'integer'}}
        for name in samples:
            with self.subTest(name=name):
                passing = {sample for sample, value in samples.items() if validate(value, {'type': name}) == []}
                self.assertEqual(passing, accepted[name])

    def test_integer_and_number_exclude_booleans(self):
        for value in (True, False):
            self.assertTrue(validate(value, {'type': 'integer'}))
            self.assertTrue(validate(value, {'type': 'number'}))
        self.assertEqual(validate(2, {'type': 'number'}), [])
        self.assertEqual(validate(2.0, {'type': 'integer'}), [])  # JSON Schema: zero fractional part.
        self.assertTrue(validate(2.5, {'type': 'integer'}))
        self.assertTrue(validate('2', {'type': 'integer'}))

    def test_type_list_with_null(self):
        schema = {'type': ['integer', 'null']}
        self.assertEqual(validate(None, schema), [])
        self.assertEqual(validate(4, schema), [])
        self.assertEqual(validate(True, schema), ['(root): expected integer or null, got bool'])

    def test_unknown_type_name_is_an_error(self):
        with self.assertRaises(ValueError):
            validate(1, {'type': 'int'})


class KeywordTests(unittest.TestCase):
    def test_enum_and_const_use_json_equality(self):
        self.assertEqual(validate('a', {'enum': ['a', 'b']}), [])
        self.assertEqual(len(validate('c', {'enum': ['a', 'b']})), 1)
        self.assertTrue(validate(True, {'enum': [1]}))
        self.assertTrue(validate(1, {'enum': [True]}))
        self.assertEqual(validate(1.0, {'enum': [1]}), [])
        self.assertEqual(validate({'a': [1, None]}, {'const': {'a': [1, None]}}), [])
        self.assertTrue(validate({'a': [True]}, {'const': {'a': [1]}}))
        self.assertTrue(validate(0, {'const': False}))

    def test_required_properties_and_additional_properties(self):
        schema = {'type': 'object', 'required': ['a'], 'properties': {'a': {'type': 'string'}}}
        self.assertEqual(validate({'a': 'x', 'extra': 1}, schema), [])
        self.assertEqual(validate({}, schema), ["(root): missing required property 'a'"])
        self.assertEqual(validate({'a': 1}, schema), ['/a: expected string, got int'])
        closed = {**schema, 'additionalProperties': False}
        self.assertEqual(validate({'a': 'x', 'extra': 1}, closed), ['/extra: no value is allowed here'])
        typed = {**schema, 'additionalProperties': {'type': 'integer'}}
        self.assertEqual(validate({'a': 'x', 'n': 1}, typed), [])
        self.assertEqual(validate({'a': 'x', 'n': 's'}, typed), ['/n: expected integer, got str'])

    def test_object_keywords_ignore_other_types(self):
        schema = {'required': ['a'], 'properties': {'a': {'type': 'string'}}, 'minItems': 1, 'minimum': 5,
                  'minLength': 3}
        for value in (None, 'abc', [1], 7):
            self.assertEqual(validate(value, schema), [], value)

    def test_items_and_counts(self):
        schema = {'type': 'array', 'items': {'type': 'integer'}, 'minItems': 1, 'maxItems': 2}
        self.assertEqual(validate([1, 2], schema), [])
        self.assertEqual(validate([], schema), ['(root): fewer than 1 items'])
        self.assertEqual(validate([1, 2, 3], schema), ['(root): more than 2 items'])
        self.assertEqual(validate([1, 'x'], schema), ['/1: expected integer, got str'])

    def test_numeric_and_string_bounds(self):
        self.assertEqual(validate(0, {'minimum': 0, 'maximum': 100}), [])
        self.assertEqual(validate(100, {'minimum': 0, 'maximum': 100}), [])
        self.assertEqual(len(validate(-0.1, {'minimum': 0})), 1)
        self.assertEqual(len(validate(100.1, {'maximum': 100})), 1)
        self.assertEqual(validate('é' * 40, {'minLength': 1, 'maxLength': 40}), [])
        self.assertEqual(len(validate('', {'minLength': 1})), 1)
        self.assertEqual(len(validate('x' * 41, {'maxLength': 40})), 1)

    def test_any_of_and_one_of(self):
        nullable = {'anyOf': [{'type': 'object', 'required': ['a']}, {'type': 'null'}]}
        self.assertEqual(validate(None, nullable), [])
        self.assertEqual(validate({'a': 1}, nullable), [])
        errors = validate({}, nullable)
        self.assertEqual(len(errors), 1)
        self.assertIn("missing required property 'a'", errors[0])
        one = {'oneOf': [{'type': 'integer'}, {'type': 'number'}]}
        self.assertEqual(validate(1.5, one), [])
        self.assertEqual(validate(1, one), ['(root): matches 2 schemas, expected exactly one'])
        self.assertEqual(validate('x', one), ['(root): matches 0 schemas, expected exactly one'])

    def test_boolean_schemas_and_annotations(self):
        self.assertEqual(validate(1, True), [])
        self.assertEqual(validate(1, False), ['(root): no value is allowed here'])
        self.assertEqual(validate(1, {'title': 't', 'description': 'd', '$schema': 'x', '$defs': {}}), [])

    def test_unsupported_assertion_keywords_raise(self):
        for keyword, value in (('pattern', '^a'), ('exclusiveMinimum', 0), ('allOf', []), ('not', {}),
                               ('prefixItems', []), ('uniqueItems', True), ('patternProperties', {})):
            with self.subTest(keyword=keyword), self.assertRaises(ValueError):
                validate('a', {keyword: value})

    def test_nested_paths_escape_pointer_characters(self):
        schema = {'properties': {'a/b': {'properties': {'c~d': {'type': 'string'}}}}}
        self.assertEqual(validate({'a/b': {'c~d': 1}}, schema), ['/a~1b/c~0d: expected string, got int'])


class ReferenceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name) / 'contracts'
        (self.base / 'nested').mkdir(parents=True)
        (self.base / 'shared.json').write_text(json.dumps({
            '$defs': {'Thing': {'type': 'object', 'required': ['size'],
                                'properties': {'size': {'$ref': '#/$defs/Size'}}},
                      'Size': {'type': 'integer', 'minimum': 1},
                      'Nested': {'$ref': 'nested/inner.json#/$defs/Inner'}}}), encoding='utf-8')
        (self.base / 'nested' / 'inner.json').write_text(json.dumps({
            '$defs': {'Inner': {'$ref': '#/$defs/Word'}, 'Word': {'type': 'string', 'maxLength': 3}}}),
            encoding='utf-8')
        (Path(self.temp.name) / 'outside.json').write_text('{"type": "string"}', encoding='utf-8')

    def test_local_pointer(self):
        schema = {'$defs': {'Size': {'type': 'integer'}, 'a/b': {'type': 'string'}},
                  'properties': {'n': {'$ref': '#/$defs/Size'}, 's': {'$ref': '#/$defs/a~1b'}}}
        self.assertEqual(validate({'n': 1, 's': 'x'}, schema), [])
        self.assertEqual(validate({'n': 'x', 's': 1}, schema),
                         ['/n: expected integer, got str', '/s: expected string, got int'])

    def test_relative_files_and_their_own_local_pointers(self):
        schema = {'$ref': 'shared.json#/$defs/Thing'}
        self.assertEqual(validate({'size': 2}, schema, self.base), [])
        self.assertEqual(validate({'size': 0}, schema, self.base), ['/size: 0 is less than 1'])
        nested = {'$ref': 'shared.json#/$defs/Nested'}
        self.assertEqual(validate('abc', nested, self.base), [])
        self.assertEqual(validate('abcd', nested, self.base), ['(root): longer than 3 characters'])
        self.assertEqual(validate({'type': 'x'}, {'$ref': 'shared.json'}, self.base), [])

    def test_ref_applies_together_with_sibling_keywords(self):
        schema = {'$defs': {'N': {'type': 'integer'}}, '$ref': '#/$defs/N', 'maximum': 5}
        self.assertEqual(validate(3, schema), [])
        self.assertEqual(validate(6, schema), ['(root): 6 is greater than 5'])

    def test_files_need_base_dir_and_stay_inside_it(self):
        with self.assertRaises(ValueError):
            validate({}, {'$ref': 'shared.json#/$defs/Thing'})
        for reference in ('../outside.json', '/etc/passwd', 'https://example.com/schema.json'):
            with self.subTest(reference=reference), self.assertRaises(ValueError):
                validate('x', {'$ref': reference}, self.base)

    def test_unresolvable_and_looping_references_raise(self):
        with self.assertRaises(ValueError):
            validate(1, {'$ref': '#/$defs/Missing'})
        with self.assertRaises(ValueError):
            validate(1, {'$ref': 'shared.json#/$defs/Missing'}, self.base)
        with self.assertRaises(ValueError):
            validate(1, {'$defs': {'A': {'$ref': '#/$defs/A'}}, '$ref': '#/$defs/A'})
        with self.assertRaises(ValueError):
            validate(1, {'$defs': {'A': {'anyOf': [{'$ref': '#/$defs/A'}]}}, '$ref': '#/$defs/A'})


if __name__ == '__main__':
    unittest.main()
