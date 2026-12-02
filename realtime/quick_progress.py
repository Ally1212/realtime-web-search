"""Website polling details derived from persisted jobs and page observations."""
from __future__ import annotations

from datetime import datetime, timezone

# The website Web runner attempts pages 1 to 11.
WEB_PAGES = 11


def website_progress(db, job, aid):
    now = datetime.now(timezone.utc)
    started = job['started_at']
    source = job.pop('progress_source')
    provider = job.pop('progress_provider')
    depth = job.pop('progress_depth')
    campaign = job.pop('progress_campaign')
    end = job['completed_at'] or now
    progress = {
        'elapsed_seconds': max(0, int((end-job['created_at']).total_seconds())),
        'queue_elapsed_seconds': max(0, int(((started or end)-job['created_at']).total_seconds())),
        'running_seconds': max(0, int((end-started).total_seconds())) if started else None,
    }
    if source != 'google_web' or provider != 'middle':
        return progress
    queued = job['status'] == 'queued' and started is None
    if queued:
        progress['queue_ahead'] = db.execute("""
            SELECT count(*) AS n FROM sf_jobs
            WHERE status='queued' AND enqueued_at IS NULL
              AND parameters->>'provider'='middle' AND parameters->>'source'='google_web'
              AND coalesce(queue_expires_at,deadline_at)>now()
              AND (created_at,id)<(%s,%s)
        """, (job['created_at'], job['id'])).fetchone()['n']
    if campaign:
        pages = db.execute("""
            SELECT count(DISTINCT r.page) AS attempted,
                   count(DISTINCT r.page) FILTER (WHERE r.classification IN ('results','empty')) AS completed
            FROM serp_campaign_requests cr JOIN serp_requests r USING (request_id)
            WHERE cr.campaign_id=%s AND r.page BETWEEN 1 AND %s AND r.completed_at<=%s
        """, (campaign, WEB_PAGES, end)).fetchone()
        progress['web_pages'] = {'attempted': pages['attempted'], 'completed': pages['completed'], 'planned': WEB_PAGES}
    if job['status'] in ('queued', 'running') and job['queue_expires_at']:
        recent = db.execute("""
            SELECT count(*) AS samples,
                   percentile_disc(0.5) WITHIN GROUP (ORDER BY runtime)::int AS p50,
                   percentile_disc(0.8) WITHIN GROUP (ORDER BY runtime)::int AS p80,
                   percentile_disc(0.5) WITHIN GROUP (ORDER BY waiting)::int AS queue_p50,
                   percentile_disc(0.8) WITHIN GROUP (ORDER BY waiting)::int AS queue_p80
            FROM (
                SELECT extract(epoch FROM completed_at-enqueued_at) AS runtime,
                       extract(epoch FROM enqueued_at-created_at) AS waiting
                FROM sf_jobs WHERE account_id=%s AND status='succeeded' AND enqueued_at IS NOT NULL
                    AND queue_expires_at IS NOT NULL AND parameters->>'source'='google_web'
                    AND parameters->>'provider'='middle'
                    AND parameters->>'depth' IS NOT DISTINCT FROM %s
                    AND created_at>=now()-interval '48 hours'
                ORDER BY created_at DESC LIMIT 30
            ) samples
        """, (aid, depth)).fetchone()
        if recent['samples']>=5:
            progress['recent_timing'] = dict(recent)
    return progress
