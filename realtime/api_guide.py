"""SearchFlow's integration guide and job-status contract."""
from pathlib import Path


def guide_text():
    text = Path(__file__).with_name('api-guide.md').read_text(encoding='utf-8')
    from realtime.product import middle_images_enabled
    if middle_images_enabled():
        text = text.replace('`google_images` 新采集已退役，单条和批量提交均返回 `410 google_images_retired`，不预留搜索额度；已存图片仍可按原权限读取与导出图片 URL、来源页及尺寸。',
                            '`google_images` 已启用按需图片搜索，每笔最多 20 张，保存图片 URL、来源页、缩略图及已知尺寸；不下载原图。结果经中台固定版本核验后交付。')
        text = text.replace('`410 google_images_retired` 表示图片新采退役，', '')
    return text


def catalog_document(catalog, default):
    if catalog == 'google':
        from .google_api import openapi
        return openapi()
    if catalog == 'insights':
        from .insights_schema import openapi
        return openapi()
    return default()


def essential_data_catalog(document):
    """Select the operations needed to complete each workflow in the API tool."""
    groups = [
        ('history', '查询与下载已有数据', '先查一条历史记录，再用返回的 request_id 读详情或下载。', [
            ('get', '/v1/data/requests', 'requests 是记录列表，next_cursor 用于继续翻页。'),
            ('get', '/v1/data/requests/{id}', 'request.occurrences 包含这次查询的结果。'),
            ('get', '/v1/data/requests/{id}/export', '下载这次查询的 CSV 或 JSONL 文件。'),
        ]),
        ('search', '采集网页、新闻和趋势', '提交后沿 poll_url 查状态，完成后沿 data_url 读取或沿 export_url 下载。图片仅保留历史读取与导出。', [
            ('post', '/v1/search', '202 表示已受理，返回任务 id 和 poll_url。'),
            ('post', '/v1/search/batch', '202 表示整批已受理，jobs 包含每笔任务及各自的 poll_url。'),
            ('get', '/v1/jobs/{id}/status', '返回排队、运行或终态。result_ready 为 true 时返回读取和下载地址。'),
            ('get', '/v1/jobs/{id}/data', '读取已完成任务的结构化结果。'),
            ('get', '/v1/jobs/{id}/export', '下载任务结果。profile=full 保留完整字段。'),
        ]),
        ('maps', '采集地图商家', '用地图任务返回的 status_url 等到完成，再读商家或下载。', [
            ('post', '/v1/google/local/jobs', '返回 id、status_url、results_url、export_url 和建议轮询间隔。'),
            ('get', '/v1/google/local/jobs/{id}', '返回任务状态和结果到期时间。'),
            ('get', '/v1/google/local/jobs/{id}/results', '读取同一任务的商家快照。'),
            ('get', '/v1/google/local/jobs/{id}/export', '下载同一快照的 CSV 或 JSONL。'),
        ]),
        ('subscriptions', '定期同步已有数据', '创建并启用订阅，拉取批次。保存数据后确认，系统才推进进度。', [
            ('post', '/v1/data/subscriptions', '返回订阅 id。新订阅默认暂停。'),
            ('post', '/v1/data/subscriptions/{id}/resume', '启用订阅。'),
            ('post', '/v1/data/subscriptions/{id}/pull', '返回 batch_id 和 sha256。没有可领数据时 batch_id 为空。'),
            ('get', '/v1/data/subscriptions/{id}/batches/{batch_id}/export', '按批次 ID 下载数据。'),
            ('post', '/v1/data/subscriptions/{id}/batches/{batch_id}/ack', '核对摘要后返回 acknowledged，确认接收。'),
        ]),
    ]
    from realtime.product import middle_images_enabled
    if middle_images_enabled():
        group = groups[1]
        groups[1] = (group[0], '采集网页、新闻、趋势和图片',
                     '提交后沿 poll_url 查询；图片每笔最多 20 张，仅保存图片链接及元数据。', group[3])
    examples = {
        '/v1/search': {'query': 'sodium ion battery', 'source': 'google_web', 'region': 'US', 'language': 'en', 'max_items': 10},
        '/v1/search/batch': {'searches': [{'query': 'solar cells'}, {'query': 'wind turbines'}]},
        '/v1/google/local/jobs': {'mode': 'text', 'query': 'coffee in Singapore', 'language': 'en', 'max_places': 5},
        '/v1/data/subscriptions': {'name': '网页数据同步', 'start_mode': 'now',
                                   'filters': {'scope': 'public', 'source': 'google_web'}},
        '/v1/data/subscriptions/{id}/resume': {},
        '/v1/data/subscriptions/{id}/pull': {},
        '/v1/data/subscriptions/{id}/batches/{batch_id}/ack': {'sha256': '替换为批次返回的 SHA256'},
    }
    query_examples = {
        '/v1/data/requests': {'scope': 'public', 'source': 'google_web', 'limit': 1},
        '/v1/jobs/{id}/export': {'profile': 'full', 'format': 'jsonl'},
    }
    available = document['paths']
    document['paths'] = paths = {}
    document['x-searchflow-groups'] = []
    for group_id, title, description, entries in groups:
        document['x-searchflow-groups'].append({'id': group_id, 'title': title, 'description': description})
        for method, path, result in entries:
            operation = available[path][method]
            paths[path] = {method: operation}
            operation.update(tags=[title], **{'x-searchflow-group': group_id, 'x-searchflow-result': result})
            if path in query_examples:
                operation['x-searchflow-example-query'] = query_examples[path]
            if path not in examples:
                continue
            example = examples[path]
            if 'requestBody' not in operation:
                schema = {'type': 'object', 'additionalProperties': False}
                if example:
                    schema.update(required=['sha256'], properties={'sha256': {'type': 'string'}})
                operation['requestBody'] = {'required': True, 'content': {'application/json': {'schema': schema}}}
            operation['requestBody']['content']['application/json']['example'] = example
    return document


def extend_contract(doc):
    """Describe the lightweight polling route and the async submission response."""
    paths = doc['paths']
    components = doc['components']
    schemas = components.setdefault('schemas', {})
    schemas['SearchSubmission'] = {
        'type': 'object', 'required': ['id', 'reused', 'status_url', 'poll_url'],
        'properties': {'id': {'type': 'string', 'format': 'uuid'}, 'reused': {'type': 'boolean'},
                       'status_url': {'type': 'string'}, 'poll_url': {'type': 'string'}},
    }
    date_time = {'type': 'string', 'format': 'date-time', 'nullable': True}
    schemas['SearchStatus'] = {
        'type': 'object', 'required': ['id', 'status', 'result_ready'],
        'properties': {
            'id': {'type': 'string', 'format': 'uuid'},
            'status': {'type': 'string', 'enum': ['queued', 'running', 'succeeded', 'failed', 'cancelled']},
            'created_at': date_time, 'started_at': date_time, 'completed_at': date_time,
            'deadline_at': date_time, 'queue_expires_at': date_time, 'charged': {'type': 'integer'},
            'error_code': {'type': 'string', 'nullable': True},
            'result_ready': {'type': 'boolean'},
            'data_url': {'type': 'string', 'description': '结果就绪时返回。GET 读取完整结构化结果的相对路径。'},
            'export_url': {'type': 'string', 'description': '结果就绪时返回。GET 下载完整 JSONL 的相对路径。'},
            'response': {'type': 'object', 'nullable': True, 'properties': {
                'stage': {'type': 'string'},
                'collection_retry_code': {'type': 'string'},
                'retry_at': {'type': 'number', 'description': 'Unix 秒，预计最早重试时间'},
                'readback_verified': {'type': 'boolean'},
            }},
        },
    }
    paths['/v1/docs'] = {'get': {'summary': '阅读完整接入指南', 'security': [],
        'responses': {'200': {'description': 'Markdown 接入指南',
                              'content': {'text/plain': {'schema': {'type': 'string'}}}}}}}
    paths['/v1/capabilities'] = {'get': {'summary': '查询实时可用来源和额度规则', 'security': [],
        'responses': {'200': {'description': '能力状态', 'content': {'application/json': {'schema': {'type': 'object'}}}}}}}
    search = paths['/v1/search']['post']
    search['description'] = (
        '异步提交。网页最多交付 100 个去重链接，默认尝试前 11 页。'
        '每空间在途上限见 /v1/usage。网页任务排队时保留记录，执行时限从调度开始。')
    properties = search['requestBody']['content']['application/json']['schema']['properties']
    from realtime.product import middle_images_enabled
    images_enabled = middle_images_enabled()
    properties['source']['enum'] = list(dict.fromkeys(
        [source for source in properties['source']['enum'] if source != 'google_images']
        + (['google_images'] if images_enabled else [])))
    properties['source']['description'] = (
        '各来源实时可用状态见 /v1/capabilities；图片每笔最多 20 张，仅保存链接和元数据，不下载原图。'
        if images_enabled else '各来源实时可用状态见 /v1/capabilities；图片新请求已退役，返回 410 google_images_retired，历史读取与导出保留。')
    properties['max_items'] = {'type':'integer','minimum':1,'maximum':100,
        'description':'最多交付数量，省略时按来源取默认值。Web 默认 100，尝试前 11 页。'}
    properties.setdefault('trends_mode', {'type':'string','enum':['keyword','regional_hotlist'],'default':'keyword'})
    properties.setdefault('trends_time_range', {'type':'string',
        'enum':['now 7-d','today 1-m','today 3-m','today 12-m','today 5-y'],'default':'today 3-m'})
    if '422' in search['responses']:
        search['responses']['422']['description'] = '来源或查询模式不接受此参数'
    submission = {'$ref':'#/components/schemas/SearchSubmission'}
    search['responses']['202']['content'] = {'application/json': {'schema': submission}}
    batch = paths['/v1/search/batch']['post']
    batch['description'] = '原子提交 1–20 笔。每笔占用一个在途位和一次预留额度，返回各自的 poll_url。'
    for operation in (search, batch):
        if images_enabled:
            operation['responses'].pop('410', None)
            continue
        operation['responses']['410'] = {
            'description': '图片新采集已退役，整笔或整批拒绝且不预留搜索额度；已存图片读取与导出保留。',
            'content': {'application/json': {
                'schema': {'type': 'object', 'required': ['code', 'error', 'request_id'], 'properties': {
                    'code': {'type': 'string', 'enum': ['google_images_retired']},
                    'error': {'type': 'string'},
                    'request_id': {'type': 'string', 'format': 'uuid'},
                }},
                'example': {'code': 'google_images_retired', 'error': '图片新采集已退役',
                            'request_id': '00000000-0000-4000-8000-000000000001'},
            }},
        }
    batch['responses']['202']['content'] = {'application/json': {'schema': {
        'type':'object','properties':{'jobs':{'type':'array','items':submission},'atomic':{'type':'boolean'}}}}}
    paths['/v1/jobs/{id}/status'] = {'get': {
        'summary':'轮询任务状态和队列时限',
        'description':('轻量查询无需传输原始结果。started_at 表示网页任务获调度的时间，旧任务可能为空。'
                       'result_ready 为 true 时，可用 data_url 读取，用 export_url 下载。两个地址均需沿用原请求凭据。'),
        'parameters':[{'in':'path','name':'id','required':True,'schema':{'type':'string','format':'uuid'}}],
        'responses':{
            '200':{'description':'任务状态','content':{'application/json':{'schema':{'$ref':'#/components/schemas/SearchStatus'}}}},
            '401':{'description':'客户 API 密钥缺失、无效或已撤销'},
            '404':{'description':'任务不存在或不属于此空间'},
            '429':{'description':'API 频率限制，遵守 Retry-After'},
        }}}
    doc['externalDocs'] = {'description':'数据 API 接入指南和查询示例', 'url':'/v1/docs'}
    return doc
