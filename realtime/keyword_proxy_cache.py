"""Publish a least-privilege, read-only proxy snapshot for keyword workers."""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import secrets
import stat


def publish_snapshot(source, destination, group, *, now=None):
    source, destination = Path(source), Path(destination)
    now = now or datetime.now(timezone.utc)
    with os.fdopen(os.open(source, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), 'rb') as handle:
        if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
            raise ValueError('proxy source must be a regular file')
        encoded = handle.read(1_048_577)
    if len(encoded) > 1_048_576:
        raise ValueError('proxy snapshot exceeds size limit')
    payload = json.loads(encoded)
    if not isinstance(payload, dict) or payload.get('version') != 1 or payload.get('profile') != 'private':
        raise ValueError('invalid proxy snapshot identity')
    synced_at = datetime.fromisoformat(payload['synced_at'].replace('Z', '+00:00'))
    if synced_at.tzinfo is None or not -300 <= (now - synced_at).total_seconds() <= 7200:
        raise ValueError('proxy snapshot expired or future-dated')
    records = payload.get('records')
    if not isinstance(records, list) or not 1 <= len(records) <= 2000:
        raise ValueError('invalid proxy snapshot records')
    allowed = {'host', 'port', 'protocol', 'quality', 'latency_ms', 'last_checked'}
    sanitized = []
    for record in records:
        host = record.get('host') if isinstance(record, dict) else None
        if (not isinstance(host, str) or not host or len(host) > 255
                or any(character.isspace() or character in '/@\\' for character in host)
                or type(record.get('port')) is not int or not 1 <= record['port'] <= 65535
                or record.get('protocol') not in {'http', 'socks5'}):
            raise ValueError('invalid proxy record')
        sanitized.append({key: value for key, value in record.items() if key in allowed})
    output = json.dumps(dict(version=1, profile='private', synced_at=payload['synced_at'],
                             records=sanitized), separators=(',', ':')).encode()
    directory_fd = os.open(destination.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    temporary = None
    try:
        directory = os.fstat(directory_fd)
        if directory.st_uid != os.getuid() or directory.st_mode & 0o022:
            raise ValueError('proxy destination must be owned and not writable by others')
        temporary = '.snapshot-' + secrets.token_hex(12)
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                             0o600, dir_fd=directory_fd)
        with os.fdopen(descriptor, 'wb') as handle:
            handle.write(output)
            handle.flush()
            os.fchown(handle.fileno(), os.getuid(), group)
            os.fchmod(handle.fileno(), 0o640)
            os.fsync(handle.fileno())
        os.replace(temporary, destination.name, src_dir_fd=directory_fd, dst_dir_fd=directory_fd)
        os.fsync(directory_fd)
    finally:
        if temporary:
            try:
                os.unlink(temporary, dir_fd=directory_fd)
            except FileNotFoundError:
                pass
        os.close(directory_fd)
    return len(sanitized)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--source', required=True)
    parser.add_argument('--destination', required=True)
    parser.add_argument('--group', required=True, type=int)
    options = parser.parse_args()
    try:
        count = publish_snapshot(options.source, options.destination, options.group)
    except (OSError, ValueError, TypeError, KeyError):
        parser.exit(1, 'Proxy snapshot unavailable or invalid; previous snapshot retained.\n')
    print(f'Published private proxy snapshot: {count} endpoints')


if __name__ == '__main__':
    main()
