import argparse
import ast
import hashlib
import json
from pathlib import Path

from scripts.build_google_goto_backport import method_nodes, method_text


def backport(source, reference):
    original_methods = method_nodes(ast.parse(source))
    reference_methods = method_nodes(ast.parse(reference))
    if '_resolve_openserp_wrappers' in original_methods:
        raise ValueError('Source already contains parallel wrapper resolution')
    if '_google_goto_refresh' not in original_methods:
        raise ValueError('Waiting-page compatibility must already be installed')
    declaration = '            resolved_wrappers = {}\n            for item in rows:'
    replacement = '''            resolved_wrappers = {}
            parallel_wrappers = collection_stop_at is not None and bool(proxy_url)
            if parallel_wrappers:
                wrapper_urls = []
                for row in rows:
                    if not isinstance(row, dict) or str(row.get('type') or '').lower() != 'organic':
                        continue
                    wrapper = str(row.get('url') or '').strip()
                    target = urlsplit(wrapper)
                    host = (target.hostname or '').lower()
                    if (host == 'google.com' or host.endswith('.google.com')) and target.path.rstrip('/') == '/goto':
                        wrapper_urls.append(wrapper)
                wrapper_urls = list(dict.fromkeys(wrapper_urls))
                redirect_deadline = time.monotonic() + max(0, min(90, collection_stop_at - time.time()))
                resolved_wrappers, _ = self._resolve_openserp_wrappers(
                    wrapper_urls, proxy_url, deadline=redirect_deadline, search_deadline=redirect_deadline)
            for item in rows:'''
    substitutions = (
        (declaration, replacement),
        ('                    if url not in resolved_wrappers:\n',
         '                    if not parallel_wrappers and url not in resolved_wrappers:\n'),
        ('                    url = resolved_wrappers[url]\n',
         '                    url = resolved_wrappers.get(url, "")\n'),
    )
    candidate = source
    for before, after in substitutions:
        if candidate.count(before) != 1:
            raise ValueError('Frozen OpenSERP call site differs')
        candidate = candidate.replace(before, after, 1)
    helper = method_text(reference, reference_methods['_resolve_openserp_wrappers'])
    lines = candidate.splitlines(keepends=True)
    end_line = max(node.end_lineno for node in method_nodes(ast.parse(candidate)).values())
    lines.insert(end_line, '\n' + helper.rstrip() + '\n')
    candidate = ''.join(lines)
    imports = [node for node in ast.parse(candidate).body if isinstance(node, (ast.Import, ast.ImportFrom))]
    lines = candidate.splitlines(keepends=True)
    lines.insert(max(node.end_lineno for node in imports), 'from concurrent.futures import ThreadPoolExecutor\n')
    candidate = ''.join(lines)
    updated_methods = method_nodes(ast.parse(candidate))
    for name, original in original_methods.items():
        if name != 'openserp' and ast.dump(original) != ast.dump(updated_methods[name]):
            raise ValueError('Unrelated transport method changed: ' + name)
    if set(updated_methods) != set(original_methods) | {'_resolve_openserp_wrappers'}:
        raise ValueError('Unexpected transport method set')
    compile(candidate, 'free_google.py', 'exec')
    return candidate


def main():
    parser = argparse.ArgumentParser(description='Build a frozen keyword Web parallel-resolution candidate without installing it')
    parser.add_argument('--source', type=Path, required=True)
    parser.add_argument('--reference', type=Path, required=True)
    parser.add_argument('--before-sha256', required=True)
    parser.add_argument('--output', type=Path, required=True)
    options = parser.parse_args()
    source = options.source.read_bytes()
    if hashlib.sha256(source).hexdigest() != options.before_sha256:
        raise ValueError('Frozen source digest changed')
    candidate = backport(source.decode(), options.reference.read_text()).encode()
    with options.output.open('xb') as target:
        target.write(candidate)
    print(json.dumps(dict(candidate_sha256=hashlib.sha256(candidate).hexdigest(), installed=False)))


if __name__ == '__main__':
    main()
