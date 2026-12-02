"""Keep image retry decisions tied to persisted provider responses."""

from datetime import datetime
import math

from .image_collection_config import DEFAULT_IMAGE_LIMIT
from .product import ProductError

IMAGE_DELIVERY_RESERVE_SECONDS = 30
IMAGE_RATE_COOLDOWN_SECONDS = 180


class ImageRateWait(ProductError):
    def __init__(self, retry_at):
        super().__init__('upstream_rate_limited', '图片来源限流，等待冷却', 429)
        self.retry_at = retry_at


def check_image_backoff(rows, *, deadline, requested, now):
    if any(r.get('classification') in ('results', 'empty') for r in rows):
        return
    if any(r.get('classification') == 'captcha' or r.get('error_code') == 'google_captcha' for r in rows):
        raise ProductError('google_captcha', 'Google 图片搜索要求人工验证', 502)
    rate_limited = [r for r in rows if r.get('http_status') == 429]
    if not rate_limited:
        return
    if len(rate_limited) == 1:
        row = rate_limited[0]
        completed = row.get('received_at') or row['completed_at']
        if isinstance(completed, str):
            completed = datetime.fromisoformat(completed)
        retry_at = completed.timestamp() + IMAGE_RATE_COOLDOWN_SECONDS
        response = row.get('response') or {}
        evidence = response.get('image_rate_limit') or {}
        hinted = evidence.get('retry_at')
        if type(hinted) in (float, int) and math.isfinite(hinted):
            retry_at = max(retry_at, hinted)
        budget = 95 if requested > DEFAULT_IMAGE_LIMIT else 25
        if max(now, retry_at) + budget <= deadline:
            if now < retry_at:
                raise ImageRateWait(retry_at)
            return
    raise ProductError('upstream_rate_limited', '图片来源在本次任务时间内仍然限流', 502)
