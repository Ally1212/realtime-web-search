#!/usr/bin/env python3
"""CAS install/rollback of pinned Google safety and contract slices."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import tempfile


NAMES = ('image_collection_config.py', 'product.py', 'serp_console.py')
SLICES = dict(
    admission=NAMES,
    image_worker=('google_images.py', 'serp_worker.py'),
    image_runtime=('image_collection_config.py', 'google_images.py', 'serp_worker.py',
                   'middle_ingest.py', 'middle_direct.py', 'middle_live_runtime.py'),
    live_contract=('middle_platform_client.py',),
    public_contract=('api_guide.py', 'api-guide.md'),
    first_page=('live_collection.py', 'discovery.py', 'serp_worker.py',
                'middle_live_runtime.py', 'middle_direct.py'),
    standard_body=('middle_ingest.py', 'middle_live_runtime.py', 'middle_direct.py'),
    domain_labels=('google_serp_domains.py', 'middle_live_runtime.py', 'middle_direct.py'),
    website_owner=('middle_direct.py',),
    proxy_admission=('middle_live_runtime.py',),
    web_redirect_parallel=('free_google.py',),
    web_queue_listener=('middle_live_runtime.py',),
    web_queue_submit=('product.py',),
)


def file_hash(path):
    if path.is_symlink() or not path.is_file():
        raise ValueError('regular owned release file required')
    return hashlib.sha256(path.read_bytes()).hexdigest()


def file_state(path):
    return file_hash(path) if path.exists() or path.is_symlink() else None


def replace_file(source, target):
    descriptor, temporary = tempfile.mkstemp(prefix='.aiapp124-', dir=target.parent)
    os.close(descriptor)
    try:
        shutil.copy2(source, temporary)
        existing = target.exists()
        stat = target.stat() if existing else target.parent.stat()
        os.chmod(temporary, stat.st_mode & 0o777 if existing else 0o644)
        if os.geteuid() == 0:
            os.chown(temporary, stat.st_uid, stat.st_gid)
        with open(temporary, 'rb') as stream:
            os.fsync(stream.fileno())
        os.replace(temporary, target)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def install(release, target, *, apply=False, rollback=False):
    release, target = Path(release).resolve(strict=True), Path(target).resolve(strict=True)
    manifest = json.loads((release / 'manifest.json').read_text())
    files = manifest['files']
    names = SLICES.get(manifest.get('slice', 'admission'))
    if names is None or [item['name'] for item in files] != list(names):
        raise ValueError('release slice differs')
    backup = release / 'backup'
    for item in files:
        name = item['name']
        before, after = item['before_sha256'], item['after_sha256']
        if before is None and (manifest.get('slice') != 'domain_labels' or name != 'google_serp_domains.py'):
            raise ValueError('only the domain module may be added')
        if file_hash(release / 'candidate' / name) != after:
            raise ValueError('candidate digest differs')
        candidate = (release / 'candidate' / name).read_bytes()
        if name.endswith('.py'):
            compile(candidate, name, 'exec')
        elif not candidate.decode('utf-8').strip():
            raise ValueError('empty documentation candidate')
        if file_state(target / name) != (after if rollback else before):
            raise ValueError('live digest changed; no files replaced')
        if rollback and file_state(backup / name) != before:
            raise ValueError('backup digest differs')
    if not apply:
        return dict(status='preflight_pass', files=len(files), rollback=rollback, mutated=False)
    if not rollback:
        backup.mkdir(mode=0o700)
        for item in files:
            if item['before_sha256'] is not None:
                shutil.copy2(target / item['name'], backup / item['name'])
        for item in files:
            if file_state(backup / item['name']) != item['before_sha256']:
                raise ValueError('backup verification failed')
    replaced = []
    try:
        for item in files:
            name = item['name']
            if file_state(target / name) != (item['after_sha256'] if rollback else item['before_sha256']):
                raise ValueError('live digest changed during install')
            if rollback and item['before_sha256'] is None:
                (target / name).unlink()
            else:
                replace_file((backup if rollback else release / 'candidate') / name, target / name)
            replaced.append(item)
    except Exception:
        if not rollback:
            for item in reversed(replaced):
                if file_state(target / item['name']) == item['after_sha256']:
                    if item['before_sha256'] is None:
                        (target / item['name']).unlink()
                    else:
                        replace_file(backup / item['name'], target / item['name'])
        raise
    for item in files:
        if file_state(target / item['name']) != (item['before_sha256'] if rollback else item['after_sha256']):
            raise ValueError('installed digest differs')
    result = dict(status='rolled_back' if rollback else 'installed', files=len(files),
                  mutated=True, release_id=manifest['release_id'], services_restarted=False)
    (release / ('rollback-receipt.json' if rollback else 'install-receipt.json')).write_text(
        json.dumps(result, sort_keys=True) + '\n')
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--release', required=True)
    parser.add_argument('--target', required=True)
    parser.add_argument('--apply', action='store_true')
    parser.add_argument('--rollback', action='store_true')
    args = parser.parse_args(argv)
    try:
        result = install(args.release, args.target, apply=args.apply, rollback=args.rollback)
    except (OSError, ValueError, KeyError, TypeError):
        print(json.dumps(dict(status='refused', services_restarted=False)))
        return 2
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
