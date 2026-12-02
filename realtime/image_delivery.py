"""Split one deep Images observation across immutable per-image versions."""

import copy
import json

from .google_data import digest
from .product import ProductError


def image_records(record):
    occurrences = record['occurrences']
    adaptation = record['field_adaptation']
    items = adaptation['items']
    if [item['occurrence_id'] for item in items] != [item['occurrence_id'] for item in occurrences]:
        raise ValueError('Image observation fields do not align')
    common = {key: record[key] for key in ('request_id', 'source', 'completed_at')}
    observation = digest(record)
    for index, (item, occurrence) in enumerate(zip(items, occurrences, strict=True)):
        base, fields = (record, adaptation) if index == 0 else (common, {})
        yield ({**base, 'occurrences': [occurrence], 'field_adaptation': {**fields, 'items': [item]}},
               {'index': index, 'count': len(occurrences), 'observation_sha256': observation})


def merge_image_records(payloads):
    first = payloads[0]['record']
    expected = payloads[0]['image_slice']['observation_sha256']
    common = {key: first[key] for key in ('request_id', 'source', 'completed_at')}
    record = copy.deepcopy(first)
    record['occurrences'] = []
    record['field_adaptation']['items'] = []
    for index, payload in enumerate(payloads):
        part = payload['record']
        if (payload.get('image_slice') != {'index': index, 'count': len(payloads), 'observation_sha256': expected}
                or any(part.get(key) != value for key, value in common.items())
                or len(part['occurrences']) != 1 or len(part['field_adaptation']['items']) != 1):
            raise ValueError('Pinned Images observation differs')
        record['occurrences'].extend(part['occurrences'])
        record['field_adaptation']['items'].extend(part['field_adaptation']['items'])
    if digest(record) != expected:
        raise ValueError('Pinned Images observation checksum differs')
    return record


def image_upload_batch(messages, receipts):
    """Pack unknown events only. Receipts, including on restart, select the next batch."""
    batch, size = [], 2
    for message, receipt in zip(messages, receipts, strict=True):
        if receipt['status'] != 'unknown':
            continue
        length = len(json.dumps(message, allow_nan=False)) + 2
        if length > 700_000:
            raise ProductError('middle_image_payload_too_large', '单个图片版本载荷超过中台安全上限', 502)
        if batch and (len(batch) >= 25 or size + length > 700_000):
            break
        batch.append(message)
        size += length
    return batch
