"""Help inside the existing workbench sections."""
from __future__ import annotations

QUICK_GUIDE = '''
<details class="quick-options" id="quickQueueGuide"><summary>排队、交付和批量限制</summary>
<ul>
<li>网页请求默认尝试前 11 页，最多交付 100 个去重链接。结果数量取决于实际可采内容。</li>
<li>当前共有 24 个网页采集位。使用同一个站点 Key 最多容纳 100 笔在途任务，有空位时自动开始。</li>
<li>网页任务从调度开始计算执行时间。已提交的任务会在后端继续执行。关闭页面前尚未提交的批次项需要打开页面恢复。</li>
<li>完成后可读取结果和覆盖说明并下载 CSV 或 JSONL。失败或取消会释放预留额度。</li>
</ul>
<p><a href="/v1/docs" target="_blank" rel="noopener">查看 API 接入指南</a></p>
</details>
'''

GUIDE_STYLE = '''<style>
.sf-data-reference{max-width:900px;margin-inline:auto;overflow-wrap:anywhere;color:#202925}
.sf-data-reference h2{font-size:25px;margin:0 0 10px;letter-spacing:-.02em}
.sf-data-reference p{line-height:1.65;max-width:75ch;margin:0 0 12px}
.sf-data-lead{font-size:16px}
.sf-data-auth{color:#15583d;padding:8px 12px;background:#edf4ef;border-radius:5px}
.sf-data-toc{display:flex;flex-wrap:wrap;gap:8px;margin:16px 0 27px}
.sf-data-topic,.sf-data-rules{border-top:1px solid #dce5df;padding-block:23px;scroll-margin-top:12px}
.sf-data-topic:not(:first-child){margin-top:9px}
.sf-data-operation{padding-block:17px;border-top:1px solid #e8eeea}
.sf-data-operation:first-of-type{margin-top:17px}
.sf-data-operation h3{font-size:18px;margin:0 0 8px}
.sf-data-operation h4{font-size:14px;margin:14px 0 6px}
.sf-data-path{display:flex;gap:8px;align-items:baseline;margin-bottom:8px}
.sf-data-path b{color:#15583d;font:600 12px ui-monospace,monospace}
.sf-data-reference code{white-space:normal}
.sf-data-example{background:#f2f6f3;border:1px solid #e0e8e2;border-radius:7px;margin:10px 0}
.sf-data-code-head{display:flex;justify-content:space-between;align-items:center;padding:7px 12px;font-size:13px}
.sf-data-example pre{border-top:1px solid #e0e8e2;padding:11px 12px;margin:0;white-space:pre-wrap;overflow-wrap:anywhere}
.sf-data-example pre code{white-space:inherit}
.sf-data-example [role=status]:not(:empty){display:block;padding:0 12px 7px;color:#15583d;font-size:13px}
.sf-data-table table{min-width:0}
.sf-data-table :is(th,td){white-space:normal}
.sf-data-table td span{display:block;color:#526159;font-size:11px}
.sf-data-download{display:flex;gap:16px;flex-wrap:wrap}
.sf-data-reference :is(button,a,section):focus-visible{outline:2px solid #15583d;outline-offset:3px}
</style>'''


STAGES = (
    "if(response?.stage==='submitted_to_middle')return '已提交，等待中台调度';"
    "if(response?.stage==='ingest_pending')return '正在入库，准备交付';"
    "if(response?.stage==='readback_pending')return '正在核对结果';"
    "if(response?.stage==='waiting_for_collection'&&response.collection_retry_code==='upstream_rate_limited')return '上游限流，等待恢复';"
    "if(response?.stage==='waiting_for_collection'&&response.collection_retry_code==='google_web_rate_wait')return '等待采集资源';"
)


def extend(page):
    page = page.replace('</head>', GUIDE_STYLE+'</head>', 1)
    page = page.replace('<form id="quickForm">', QUICK_GUIDE+'<form id="quickForm">', 1)
    page = page.replace("function collectionProgress(response){",
                        "function collectionProgress(response){"+STAGES, 1)
    if "e.status==='running'?'采集中':'正在读取结果'" in page:
        page = page.replace('function qStep(', "function qVisibleStage(response){"+STAGES+
                            "return '采集中'}\nfunction qStep(", 1)
        page = page.replace("e.status==='running'?'采集中':'正在读取结果'",
                            "e.status==='running'?qVisibleStage(d.response):'正在读取结果'", 1)
    page = page.replace('逐项获取，每个成功请求使用 1 次额度；页面保持打开，刷新可恢复。',
                        '前一笔完成后提交下一笔。已受理任务会在后台继续；刷新后可恢复进度。')
    page = page.replace('/v1/jobs/TASK_ID\x27', '/v1/jobs/TASK_ID/status\x27')
    sample = "Authorization: Bearer $SEARCHFLOW_API_KEY"
    page = page.replace("'" + sample + "'", '"' + sample + '"')
    return page
