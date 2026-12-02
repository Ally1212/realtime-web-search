"""Deployment configuration for the dedicated deep Images provider."""

import json
import os
from pathlib import Path
from urllib.parse import urlsplit

DEFAULT_IMAGE_LIMIT = 20
DEEP_IMAGE_LIMIT = 100
DEEP_IMAGE_DEADLINE_SECONDS = 600
IMAGE_RETIRED_CODE = 'google_images_retired'


def image_collection_enabled():
    value = os.getenv('SEARCHFLOW_IMAGES_ENABLED')
    if value is not None:
        return value.strip().lower() == 'true'
    try:
        path = Path(os.getenv('SEARCHFLOW_IMAGES_ENABLE_CONFIG', '/app/state/private/images-collection.json'))
        config = json.loads(path.read_text())
        return isinstance(config, dict) and config.get('enabled') is True
    except (OSError, ValueError):
        return False


def require_image_collection():
    from .product import ProductError
    if not image_collection_enabled():
        raise ProductError(IMAGE_RETIRED_CODE, 'Google 图片采集未启用；历史记录仍可读取和导出', 410)


def deep_image_provider():
    try:
        path = Path(os.getenv('SEARCHFLOW_IMAGES_CONFIG', '/app/state/searchflow-images-provider.json'))
        value = json.loads(path.read_text())
        endpoint = value.get('openserp_url') if isinstance(value, dict) else None
        if not isinstance(endpoint, str):
            return None
        url = urlsplit(endpoint)
        if (url.scheme in ('http', 'https') and url.hostname and not (url.username or url.password
                or url.query or url.fragment) and url.path in ('', '/')):
            return endpoint.rstrip('/')
    except (OSError, ValueError):
        return None
    return None


def image_max_items():
    if image_collection_enabled():
        return DEFAULT_IMAGE_LIMIT
    return DEEP_IMAGE_LIMIT if deep_image_provider() else DEFAULT_IMAGE_LIMIT
