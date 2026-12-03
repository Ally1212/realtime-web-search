"""Carry successful News or Trends continuation state into the existing task journal."""

import argparse
from contextlib import closing
import json
from pathlib import Path
import sqlite3

from psycopg.types.json import Jsonb

from realtime.campaign_store import CampaignStore
from realtime.config import Config
from realtime.middle_keyword import CURSOR_PREFIX, KeywordTask


def migrate(base, path, *, platform, dataset, agent, apply=False):
    report = dict(platform=platform, dataset=dataset, would_import=[], imported=[], already_imported=[])
    with closing(sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True)) as legacy:
        legacy.execute('BEGIN')
        counts = dict(legacy.execute('SELECT status, count(*) FROM keyword_tasks GROUP BY status'))
        if counts.get('active'):
            raise ValueError('Legacy keyword journal has an active lease')
        report['legacy_status_counts'] = counts
        snapshots = legacy.execute("""SELECT id, state FROM keyword_tasks WHERE status = 'succeeded'
            AND substr(json_extract(state,'$.completion.cursor'),1,?) = ? ORDER BY id""",
                                   (len(CURSOR_PREFIX), CURSOR_PREFIX)).fetchall()

    with base.connect() as db:
        if not apply:
            db.execute('SET TRANSACTION READ ONLY')
        for task_id, encoded in snapshots:
            state = json.loads(encoded)
            task = state['task']
            parsed = KeywordTask.parse(task)
            cursor = CURSOR_PREFIX + task_id
            if (parsed.task_id != task_id or task.get('task_type') != 'keyword_search'
                    or parsed.platform != platform or task.get('dataset_id') != dataset
                    or state.get('agent_id') != agent or state.get('scope') != parsed.scope
                    or state['completion']['cursor'] != cursor or state['completion']['checkpoint']['cursor'] != cursor
                    or not isinstance(state.get('pending_items'), list)
                    or not isinstance(state.get('consumed'), list)):
                raise ValueError('Legacy keyword continuation scope or checkpoint is invalid')
            saved = dict(task=task, stage='keyword_succeeded', keyword=state)
            if apply:
                inserted = db.execute("""INSERT INTO sf_middle_direct_tasks(task_id,source_platform,state,status)
                    VALUES (%s,%s,%s,'succeeded') ON CONFLICT (task_id) DO NOTHING RETURNING task_id""",
                                      (task_id, platform, Jsonb(saved))).fetchone()
                if inserted:
                    report['imported'].append(task_id)
                    continue
            existing = db.execute('SELECT source_platform,state,status FROM sf_middle_direct_tasks WHERE task_id=%s',
                                  (task_id,)).fetchone()
            if existing:
                if existing != dict(source_platform=platform, state=saved, status='succeeded'):
                    raise ValueError('Existing PostgreSQL task differs from the legacy checkpoint')
                report['already_imported'].append(task_id)
            else:
                report['would_import'].append(task_id)
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('journal', type=Path, help='Read-only legacy journal from the drained keyword runner')
    parser.add_argument('--platform', required=True, choices=('google_news', 'google_trends'))
    parser.add_argument('--dataset', required=True)
    parser.add_argument('--agent', required=True)
    parser.add_argument('--apply', action='store_true', help='Import after stopping the drained legacy runner')
    options = parser.parse_args()
    base = CampaignStore(Config().database_url, initialize=False)
    result = migrate(base, options.journal, platform=options.platform, dataset=options.dataset,
                     agent=options.agent, apply=options.apply)
    print(json.dumps(result, ensure_ascii=False))


if __name__ == '__main__':
    main()
