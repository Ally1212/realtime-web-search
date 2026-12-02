"""OpenAPI for the explicit real-time SERP profile, not the deep-search API."""


def openapi():
    search = dict(type='object', additionalProperties=False, required=['query'], properties={
        'query': dict(type='string', minLength=1, maxLength=300),
        'region': dict(type='string', default='US'),
        'language': dict(type='string', enum=['en', 'zh'], default='en'),
        'max_items': dict(type='integer', minimum=1, maximum=20, default=20)})
    organic_item = dict(type='object', properties={
        'organic_position': dict(type='integer', nullable=True),
        'title': dict(type='string', nullable=True), 'snippet': dict(type='string', nullable=True),
        'domain': dict(type='string', nullable=True), 'canonical_url': dict(type='string', nullable=True),
        'tranco_rank': dict(type='integer', nullable=True, minimum=1, maximum=100000),
        'tranco_status': dict(type='string', enum=['available', 'not_loaded', 'stale', 'domain_unavailable']),
        'is_forum_or_ugc': dict(type='boolean', nullable=True),
        'is_low_authority_domain': dict(type='boolean', nullable=True)})
    result = dict(type='object', properties={
        'run_id': dict(type='string', format='uuid'),
        'status': dict(type='string', enum=['pending', 'succeeded', 'failed', 'cancelled']),
        'result_ready': dict(type='boolean'),
        'result': dict(type='object', description='已保存的搜索观测',
                       properties={'organic_items': dict(type='array', items=organic_item)}),
        'persistence_status': dict(type='string', enum=['pending', 'verified', 'failed', 'cancelled']),
        'readback_verified': dict(type='boolean'),
        'usage_units_charged': dict(type='integer', minimum=0, maximum=1),
        'credits_charged': dict(type='integer', nullable=True,
                               description='中台 Credits 账单未知时为 null；不得用网站用量额度冒充'),
        'poll_url': dict(type='string')})
    paths = {}
    for path, method, summary, schema in (
        ('/v1/google/serp/query', 'post', '实时 Google Web 查询；采集结果不等待中台读回', search),
        ('/v1/google/serp/batch', 'post', '原子受理最多 100 词，仍受空间额度和在途名额限制',
         dict(type='object', required=['searches'], additionalProperties=False,
              properties={'searches': dict(type='array', minItems=1, maxItems=100, items=search)})),
        ('/v1/google/serp/{run_id}', 'get', '读取持久化查询及独立入库状态', None),
        ('/v1/google/serp/batches/{batch_id}', 'get', '按原始顺序读取批次', None),
    ):
        operation = dict(summary=summary, parameters=[], responses={
            '200': dict(description='已采集结果或明确终态', content={'application/json': dict(schema=result)})
            if 'batch' not in path else dict(description='批次状态'),
            '202': dict(description='上游尚未返回；run_id 已持久化，使用 poll_url 轮询'),
            '400': dict(description='参数、JSON 或幂等键无效'),
            '401': dict(description='凭据无效'), '404': dict(description='记录不存在或无权访问'),
            '409': dict(description='幂等键冲突'), '429': dict(description='额度、并发或调用频率超限')})
        if schema is not None:
            operation['requestBody'] = dict(required=True, content={'application/json': dict(schema=schema)})
            operation['parameters'].append({'name': 'Idempotency-Key', 'in': 'header', 'required': True,
                                            'schema': dict(type='string', minLength=1, maxLength=120)})
        for name in ('run_id', 'batch_id'):
            if '{' + name + '}' in path:
                operation['parameters'].append({'name': name, 'in': 'path', 'required': True,
                                                'schema': dict(type='string', format='uuid')})
        paths[path] = {method: operation}
    for path, summary in (('/v1/google/paa', '读取真实已保存的相关追问'),
                          ('/v1/google/autocomplete', '读取明确采集并保存的 Google 联想词；不将相关搜索冒充联想词'),
                          ('/v1/google/aio/citations', '读取明确标为引用的 AIO 来源，不将普通链接冒充引用')):
        paths[path] = {'get': dict(summary=summary,
            parameters=[{'name': 'run_id', 'in': 'query', 'required': True,
                         'schema': dict(type='string', format='uuid')}],
            responses={'200': dict(description='真实观测及 availability；unknown 不冒充零结果'),
                       '202': dict(description='查询尚未完成'), '404': dict(description='无权读取此查询')})}
    paths['/v1/google/trends/series'] = {'get': dict(
        summary='读取已保存的关键词趋势时序；先用 /v1/search 创建 google_trends keyword 任务',
        description='传入 job_id 或 request_id，且只能选择一个。此读取不发起新采集、不拼接不同窗口的 0–100 尺度。'
                    '不传这两个参数时，保留原 Google 域服务的授权指标接口契约。',
        parameters=[{'name': name, 'in': 'query', 'schema': dict(type='string', format='uuid')}
                    for name in ('job_id', 'request_id')],
        responses={'200': dict(description='真实时序、缺失状态或失败终态'),
                   '202': dict(description='原任务尚未完成'), '400': dict(description='查询参数无效'),
                   '404': dict(description='记录不存在或无权读取'), '409': dict(description='来源或固定版本状态不匹配')})}
    return dict(openapi='3.0.3', info=dict(title='SearchFlow Real-time SERP API', version='1.0.0',
                description='正常同步目标 <8 秒。上游未返回时最多等待 7.5 秒后返回 202；'
                            '202 不计为正常搜索时延达标。同步结果与中台入库、账单状态分别核验。'),
                servers=[{'url': '/'}], security=[{'bearerAuth': []}],
                components=dict(securitySchemes={'bearerAuth': dict(type='http', scheme='bearer')}), paths=paths)
