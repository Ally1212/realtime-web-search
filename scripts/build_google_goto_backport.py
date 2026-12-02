import argparse
import ast
import hashlib
import json
from pathlib import Path


def transport_class(tree):
    matches = [node for node in tree.body
               if isinstance(node, ast.ClassDef) and node.name == 'GoogleTransport']
    if len(matches) != 1:
        raise ValueError('Expected one GoogleTransport class')
    return matches[0]


def method_nodes(tree):
    return {node.name: node for node in transport_class(tree).body
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))}


def method_text(source, node):
    start = min([node.lineno, *[decorator.lineno for decorator in node.decorator_list]]) - 1
    return ''.join(source.splitlines(keepends=True)[start:node.end_lineno])


def backport(source, reference):
    source_tree, reference_tree = ast.parse(source), ast.parse(reference)
    originals, replacements = method_nodes(source_tree), method_nodes(reference_tree)
    names = ('_resolve_google_goto', '_google_goto_refresh')
    if names[0] not in originals or names[1] in originals:
        raise ValueError('Only the legacy resolver without waiting-page support may be patched')
    if any(name not in replacements for name in names):
        raise ValueError('Reference lacks required compatibility methods')
    original = originals[names[0]]
    if any(argument.arg == 'deadline' for argument in original.args.kwonlyargs):
        raise ValueError('Source resolver is not the legacy version')
    lines = source.splitlines(keepends=True)
    start = min([original.lineno, *[node.lineno for node in original.decorator_list]]) - 1
    replacement = '\n\n'.join(method_text(reference, replacements[name]).rstrip() for name in names) + '\n'
    candidate = ''.join(lines[:start]) + replacement + ''.join(lines[original.end_lineno:])
    has_regex = any(isinstance(node, ast.Import) and any(alias.name == 're' and alias.asname is None
                                                       for alias in node.names)
                    for node in source_tree.body)
    if not has_regex:
        tree = ast.parse(candidate)
        imports = [node for node in tree.body if isinstance(node, (ast.Import, ast.ImportFrom))]
        if not imports:
            raise ValueError('Source has no import section')
        insert_after = max(node.end_lineno for node in imports)
        lines = candidate.splitlines(keepends=True)
        candidate = ''.join(lines[:insert_after]) + '\nimport re\n' + ''.join(lines[insert_after:])
    candidate_tree = ast.parse(candidate)
    updated = method_nodes(candidate_tree)
    for name, original_method in originals.items():
        if name != names[0] and ast.dump(original_method) != ast.dump(updated[name]):
            raise ValueError(f'Unrelated method changed: {name}')
    if set(updated) != set(originals) | {names[1]}:
        raise ValueError('Unexpected method set')
    for name in names:
        if ast.dump(updated[name]) != ast.dump(replacements[name]):
            raise ValueError(f'Compatibility method differs: {name}')
    compile(candidate, 'free_google.py', 'exec')
    return candidate


def main():
    parser = argparse.ArgumentParser(description='Build an isolated waiting-page compatibility candidate; never installs it')
    parser.add_argument('--source', type=Path, required=True)
    parser.add_argument('--reference', type=Path, required=True)
    parser.add_argument('--before-sha256', required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    original = args.source.read_bytes()
    if hashlib.sha256(original).hexdigest() != args.before_sha256:
        raise ValueError('Source digest changed')
    reference = args.reference.read_bytes()
    candidate = backport(original.decode(), reference.decode()).encode()
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with args.output.open('xb') as stream:
        stream.write(candidate)
    print(json.dumps(dict(source_sha256=args.before_sha256,
                          reference_sha256=hashlib.sha256(reference).hexdigest(),
                          candidate_sha256=hashlib.sha256(candidate).hexdigest(),
                          output=str(args.output), installed=False,
                          changed_methods=['_resolve_google_goto', '_google_goto_refresh'])))


if __name__ == '__main__':
    main()
