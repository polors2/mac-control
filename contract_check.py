"""A small JSON Schema (2020-12) validator for this repository's contracts.

It covers the keywords the contracts use: type (including null; integer and
number exclude booleans), enum, const, required, properties,
additionalProperties, items, minItems/maxItems, minimum/maximum,
minLength/maxLength, anyOf, oneOf, and $ref to a local JSON pointer or to a
relative file inside base_dir. Annotations such as title and description are
ignored. Any other assertion keyword raises ValueError rather than passing
silently. Standard library only; Python 3.9 compatible.
"""
import json
from pathlib import Path
from urllib.parse import unquote

ANNOTATIONS = {'$schema', '$id', '$comment', '$defs', 'definitions', 'title', 'description', 'default',
               'examples', 'deprecated', 'readOnly', 'writeOnly', 'format', 'contentMediaType',
               'contentEncoding'}
SUPPORTED = {'type', 'enum', 'const', 'required', 'properties', 'additionalProperties', 'items', 'minItems',
             'maxItems', 'minimum', 'maximum', 'minLength', 'maxLength', 'anyOf', 'oneOf', '$ref'}
MAX_REF_DEPTH = 64


def validate(instance, schema, base_dir=None):
    """Return a list of error messages; an empty list means the instance is valid.

    Relative file references ('other.json#/pointer') are read from base_dir and
    must stay inside it.
    """
    root = Path(base_dir).resolve() if base_dir is not None else None
    validator = _Validator(root)
    errors = []
    validator.check(instance, schema, '', _Document(schema, root), errors, 0)
    return errors


class _Document:
    def __init__(self, data, directory):
        self.data = data
        self.directory = directory


def _type_matches(instance, name):
    if name == 'null':
        return instance is None
    if name == 'boolean':
        return isinstance(instance, bool)
    if name == 'object':
        return isinstance(instance, dict)
    if name == 'array':
        return isinstance(instance, list)
    if name == 'string':
        return isinstance(instance, str)
    if name == 'number':
        return isinstance(instance, (int, float)) and not isinstance(instance, bool)
    if name == 'integer':
        if isinstance(instance, bool):
            return False
        return isinstance(instance, int) or (isinstance(instance, float) and instance.is_integer())
    raise ValueError(f'Unsupported JSON Schema type: {name!r}')


def _equal(left, right):
    """JSON equality: true is not 1, and 1 equals 1.0."""
    if isinstance(left, bool) or isinstance(right, bool):
        return isinstance(left, bool) and isinstance(right, bool) and left == right
    if isinstance(left, (int, float)) and isinstance(right, (int, float)):
        return left == right
    if isinstance(left, list) and isinstance(right, list):
        return len(left) == len(right) and all(_equal(a, b) for a, b in zip(left, right))
    if isinstance(left, dict) and isinstance(right, dict):
        return left.keys() == right.keys() and all(_equal(left[key], right[key]) for key in left)
    return type(left) is type(right) and left == right


def _number(instance):
    return isinstance(instance, (int, float)) and not isinstance(instance, bool)


def _where(path):
    return path or '(root)'


def _join(path, key):
    return f"{path}/{str(key).replace('~', '~0').replace('/', '~1')}"


class _Validator:
    def __init__(self, base_dir):
        self.base_dir = base_dir
        self.files = {}

    def load(self, reference, document):
        if '://' in reference or reference.startswith('/'):
            raise ValueError(f'Only relative file references are supported: {reference!r}')
        if self.base_dir is None or document.directory is None:
            raise ValueError(f'A base_dir is required to resolve {reference!r}')
        path = (document.directory / unquote(reference)).resolve()
        try:
            path.relative_to(self.base_dir)
        except ValueError:
            raise ValueError(f'Reference {reference!r} leaves base_dir') from None
        if path not in self.files:
            self.files[path] = _Document(json.loads(path.read_text(encoding='utf-8')), path.parent)
        return self.files[path]

    def resolve(self, reference, document):
        target, _, fragment = reference.partition('#')
        if target:
            document = self.load(target, document)
        node = document.data
        if fragment:
            if not fragment.startswith('/'):
                raise ValueError(f'Only JSON pointer fragments are supported: {reference!r}')
            for part in fragment[1:].split('/'):
                part = unquote(part).replace('~1', '/').replace('~0', '~')
                if isinstance(node, list):
                    node = node[int(part)]
                elif isinstance(node, dict) and part in node:
                    node = node[part]
                else:
                    raise ValueError(f'Unresolvable reference {reference!r}')
        return node, document

    def check(self, instance, schema, path, document, errors, depth):
        if schema is True:
            return
        if schema is False:
            errors.append(f'{_where(path)}: no value is allowed here')
            return
        if not isinstance(schema, dict):
            raise ValueError(f'Invalid schema at {_where(path)}: {schema!r}')
        unknown = set(schema) - SUPPORTED - ANNOTATIONS
        if unknown:
            raise ValueError(f'Unsupported JSON Schema keyword(s): {", ".join(sorted(unknown))}')

        if '$ref' in schema:
            if depth >= MAX_REF_DEPTH:
                raise ValueError(f'Reference chain too deep at {_where(path)}')
            target, target_document = self.resolve(schema['$ref'], document)
            self.check(instance, target, path, target_document, errors, depth + 1)

        if 'type' in schema:
            names = schema['type'] if isinstance(schema['type'], list) else [schema['type']]
            if not any(_type_matches(instance, name) for name in names):
                errors.append(f'{_where(path)}: expected {" or ".join(names)}, got {type(instance).__name__}')
                return
        if 'enum' in schema and not any(_equal(instance, value) for value in schema['enum']):
            errors.append(f'{_where(path)}: {instance!r} is not one of {schema["enum"]!r}')
        if 'const' in schema and not _equal(instance, schema['const']):
            errors.append(f'{_where(path)}: {instance!r} is not {schema["const"]!r}')

        if _number(instance):
            if 'minimum' in schema and instance < schema['minimum']:
                errors.append(f'{_where(path)}: {instance!r} is less than {schema["minimum"]!r}')
            if 'maximum' in schema and instance > schema['maximum']:
                errors.append(f'{_where(path)}: {instance!r} is greater than {schema["maximum"]!r}')
        if isinstance(instance, str):
            if 'minLength' in schema and len(instance) < schema['minLength']:
                errors.append(f'{_where(path)}: shorter than {schema["minLength"]} characters')
            if 'maxLength' in schema and len(instance) > schema['maxLength']:
                errors.append(f'{_where(path)}: longer than {schema["maxLength"]} characters')
        if isinstance(instance, list):
            if 'minItems' in schema and len(instance) < schema['minItems']:
                errors.append(f'{_where(path)}: fewer than {schema["minItems"]} items')
            if 'maxItems' in schema and len(instance) > schema['maxItems']:
                errors.append(f'{_where(path)}: more than {schema["maxItems"]} items')
            if 'items' in schema:
                for index, item in enumerate(instance):
                    self.check(item, schema['items'], _join(path, index), document, errors, 0)
        if isinstance(instance, dict):
            for key in schema.get('required', []):
                if key not in instance:
                    errors.append(f'{_where(path)}: missing required property {key!r}')
            properties = schema.get('properties', {})
            for key, value in instance.items():
                if key in properties:
                    self.check(value, properties[key], _join(path, key), document, errors, 0)
                elif 'additionalProperties' in schema:
                    self.check(value, schema['additionalProperties'], _join(path, key), document, errors, 0)

        if 'anyOf' in schema:
            failures = [self.collect(instance, option, path, document, depth) for option in schema['anyOf']]
            if all(failures):
                details = '; '.join(error for failure in failures for error in failure)
                errors.append(f'{_where(path)}: does not match any allowed schema ({details})')
        if 'oneOf' in schema:
            matches = sum(not self.collect(instance, option, path, document, depth) for option in schema['oneOf'])
            if matches != 1:
                errors.append(f'{_where(path)}: matches {matches} schemas, expected exactly one')

    def collect(self, instance, schema, path, document, depth):
        # Same instance, so keep the reference depth: a schema that refers to itself cannot loop forever.
        errors = []
        self.check(instance, schema, path, document, errors, depth)
        return errors
