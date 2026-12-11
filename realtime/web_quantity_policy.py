"""Describe bounded delivery independently of full search-range coverage."""


POLICY = 'best_effort_max_items_v1'


def delivery_summary(requested, returned, *, stop_reason, scope_complete):
    if type(requested) is not int or requested < 1 or type(returned) is not int or not 0 <= returned <= requested:
        raise ValueError('Invalid bounded delivery counts')
    fulfilled = returned >= requested
    return dict(delivery_policy=POLICY, requested_max_items=requested, returned_count=returned,
                quantity_fulfilled=fulfilled, stop_reason='max_items_reached' if fulfilled else stop_reason,
                scope_complete=bool(scope_complete),
                delivery_status='complete' if returned else 'none',
                message=('已达到本次结果数量上限；不代表搜索范围全部覆盖。' if fulfilled else
                         '已尽力交付确认结果，未达到数量上限；请查看结束原因。' if returned else
                         '本次没有确认交付的结果；请查看结束原因。'))
