"""中央站接收、压实、换箱、封存称重更正与隔离转位。"""

from . import ledger
from .store import instant, integer, require, text

ORDER_INACTIVE = ('已驳回', '已完成')


def category_of(ctx, item):
    batch = ctx.get(item['batch'], '批次')
    return batch['original_category'] or batch['category']


def pending_shares(ctx, category):
    return [item for item in ledger.holdings(ctx, 'place', ledger.PENDING)
            if category_of(ctx, item) == category]


def blocked_pending(ctx, category):
    """还有待转份额的类别不能恢复输送；办结转位单只登记，不提前放行。"""
    return bool(pending_shares(ctx, category))


def separator(ctx):
    require(not ctx.all('分离器'), '本站已登记分离器')
    ctx.create(ctx.key, '分离器', name=text(ctx.data['name'], '分离器名称'))
    return {}


def press(ctx):
    ctx.create(ctx.key, '压实机', separator=ctx.get(ctx.data['separator'], '分离器')['id'])
    return {}


def stage(ctx):
    mode = ctx.data['mode']
    require(mode in ('正常', '隔离'), '未知暂存用途')
    ctx.create(ctx.key, '暂存位', separator=ctx.get(ctx.data['separator'], '分离器')['id'],
               mode=mode, category=text(ctx.data['category'], '暂存类别') if mode == '正常' else None,
               capacity=integer(ctx.data['capacity'], '暂存容量', 1))
    return {}


def active(ctx, category):
    return next((box for box in ctx.all('容器') if box['category'] == category and box['state'] != '封存'), None)


def reserved(ctx, stage_id, except_cycle=None):
    return ctx.db.execute('SELECT coalesce(sum(liters),0) FROM reservations WHERE stage=? AND cycle<>?',
                          (stage_id, except_cycle or '')).fetchone()[0]


def allowance(ctx, target):
    if blocked_pending(ctx, target['category']) or active(ctx, target['category']) is None:
        return 0
    return max(0, target['capacity'] - ledger.used(ctx, target['id']) - reserved(ctx, target['id']))


def isolation_place(ctx, liters):
    for target in ctx.all('暂存位'):
        if target['mode'] == '隔离' and target['capacity'] - ledger.used(ctx, target['id']) >= liters:
            return target['id']
    return ledger.PENDING


def active_targets(ctx, category):
    return [order for order in ctx.all('转位单')
            if order['state'] not in ORDER_INACTIVE and order['category'] == category]


def step_used(ctx, stage_id, except_order=None):
    """已列入未办结转位单、尚未执行的目标位占用。"""
    return ctx.db.execute(
        'SELECT coalesce(sum(s.liters),0) FROM assessment_steps s '
        'JOIN objects o ON o.id=s.order_id WHERE s.target=? AND s.done_event IS NULL '
        'AND o.id<>? AND o.state NOT IN ('已驳回','已完成')',
        (stage_id, except_order or '')).fetchone()[0]


def movable(ctx, ignore=None):
    """可搬动的整份实物：隔离位内的整份，或列为目标且未执行的待转份额。"""
    live = {item['id'] for item in ledger.holdings(ctx, 'place', ledger.PENDING)}
    moving = set()
    for order in ctx.all('转位单'):
        if order['state'] in ORDER_INACTIVE:
            continue
        moving.update(row[1] for row in order['targets'].items())
    moving = set(moving) & live
    goods = {}
    for item in ledger.holdings(ctx, 'place', ledger.PENDING):
        if item['id'] in moving:
            goods[item['id']] = '待转'
    for target in ctx.all('暂存位'):
        if target['mode'] != '隔离' or target['id'] == ignore:
            continue
        for item in ledger.holdings(ctx, 'place', target['id']):
            goods[item['id']] = '隔离'
    return goods


def plan(ctx, targets, ignore=None):
    """按现场位置拟出逐步顺序；每步先有可放整份的目的位，再释放原位。"""
    live = {}
    for row in ctx.db.execute('SELECT * FROM holdings WHERE grams>0 ORDER BY id'):
        live[row['id']] = dict(row)
    spaces = {}
    for target in ctx.all('暂存位'):
        if target['id'] == ignore:
            spaces[target['id']] = {'capacity': target['capacity'], 'used': 0, 'steps': 0}
        elif target['mode'] == '隔离':
            spaces[target['id']] = {'capacity': target['capacity'], 'used': ledger.used(ctx, target['id']),
                                    'steps': step_used(ctx, target['id'], ignore)}
    hold = {}
    for share_id, item in live.items():
        place = item['place']
        if share_id in targets or place in spaces:
            hold[share_id] = item['liters'] if share_id not in targets else live[share_id]['liters']

    def free(place):
        box = spaces[place]
        return box['capacity'] - box['used'] - box['steps']

    def compacted(place):
        return spaces[place]['used'] - sum(hold.get(share, 0) for share, item in live.items()
                                           if item['place'] == place)

    steps = []
    stuck = set()
    while True:
        moved = False
        for share_id in sorted(targets):
            if share_id in stuck or share_id not in hold:
                continue
            item = live[share_id]
            target_list = targets[share_id]
            if item['place'] == ledger.PENDING or item['place'] == ignore:
                options = [place for place in target_list if free(place) >= item['liters']]
                if not options:
                    continue
                place = min(options, key=lambda p: (-free(p), p))
                spaces[place]['used'] += item['liters']
            else:
                options = [place for place in target_list if place in spaces and free(place) >= item['liters']]
                if not options:
                    continue
                place = min(options, key=lambda p: (-free(p), p))
                spaces[item['place']]['used'] -= item['liters']
                spaces[place]['used'] += item['liters']
                spaces[place]['steps'] = spaces.get(place, spaces[place])
                spaces[place]['steps'] = spaces[place].get('steps', 0)
            steps.append({'share': share_id, 'source': item['place'], 'target': place})
            item['place'] = place
            moved = True
            break
        if moved:
            continue
        for share_id in sorted(targets):
            if share_id in hold:
                continue
            item = live.get(share_id, {'place': None, 'liters': 0})
            if item['place'] is None or item['place'] in (ledger.PENDING, ignore):
                continue
            if item['place'] not in spaces:
                continue
            options = [place for place in targets[share_id] if place in spaces and free(place) >= item['liters']]
            if not options:
                continue
            place = min(options, key=lambda p: (-free(p), p))
            spaces[item['place']]['used'] -= item['liters']
            spaces[place]['used'] += item['liters']
            steps.append({'share': share_id, 'source': item['place'], 'target': place})
            item['place'] = place
            moved = True
            break
        if not moved:
            break
    return steps
def arrive(ctx):
    cycle = ctx.get(ctx.key, '周期')
    require(cycle['state'] == '运行', '周期未运行')
    item = ledger.share(ctx, ctx.data['share'])
    require(item['cycle'] == ctx.key and item['place'] == cycle['path'][-1], '无末段实物可接收')
    stage_obj = ctx.get(cycle['stage'], '暂存位')
    require(ctx.data['separator'] == stage_obj['separator'], '分离器不匹配')
    category = text(ctx.data['category'], '到达实测类别')
    evidence = text(ctx.data['evidence'], '到达实测凭证')
    liters = integer(ctx.data['liters'], '到达升数')
    quota = ctx.db.execute('SELECT liters FROM reservations WHERE cycle=?', (ctx.key,)).fetchone()[0]
    free = stage_obj['capacity'] - ledger.used(ctx, stage_obj['id']) - reserved(ctx, stage_obj['id'], ctx.key)
    batch = ctx.get(item['batch'], '批次')
    mixed = category != cycle['category'] or item['state'] in ('在途混物', '混物处置')
    rejected = mixed or item['state'] != '正常' or batch['category'] != category
    reason = '正常线拒收：错类或在途隔离' if rejected else None
    if rejected:
        place = isolation_place(ctx, liters)
        state = '混物处置' if mixed else '站内隔离'
    elif liters > free or liters > quota:
        place, state = ledger.PENDING, '到站超额待转'
        reason = '实测到达超过可用预留'
    else:
        place, state = stage_obj['id'], '正常'
    receipt = ctx.data['receipt']
    ctx.create(receipt, '分离器接收单', cycle=ctx.key, incoming=item['id'], share=ctx.data['output'],
               separator=stage_obj['separator'], category=category, declared=batch['category'],
               disposition=place, evidence_ref=evidence, reason=reason)
    result = ledger.measured(ctx, item, place, state=state)
    ctx.db.execute('UPDATE reservations SET liters=max(0,liters-?) WHERE cycle=?', (liters, ctx.key))
    ctx.update(cycle)
    return {**result, 'accepted_normal': reason is None, 'reason': reason, 'receipt': receipt}


def place_pending(ctx):
    target = ctx.get(ctx.key, '暂存位')
    require(target['mode'] == '隔离', '待转实物仅可转入隔离位')
    item = ledger.share(ctx, ctx.data['share'])
    require(item['place'] == ledger.PENDING, '实物不在隔离待转位')
    liters = integer(ctx.data['liters'], '隔离实测升数')
    require(ledger.used(ctx, ctx.key) + liters <= target['capacity'], '隔离位余量不足')
    text(ctx.data['evidence'], '隔离转位证据')
    result = ledger.measured(ctx, item, ctx.key)
    ctx.update(target)
    return result


def compact(ctx):
    machine = ctx.get(ctx.key, '压实机')
    item = ledger.share(ctx, ctx.data['share'])
    stage_obj = ctx.get(item['place'], '暂存位')
    require(stage_obj['separator'] == machine['separator'] and stage_obj['mode'] == '正常' and
            item['state'] == '正常' and not item['compact'], '份额不具备压实条件')
    batch = ctx.get(item['batch'], '批次')
    require(stage_obj['category'] == batch['category'], '当前类别与正常暂存位不符')
    success = ctx.data['success']
    require(type(success) is bool, '压实结果须为布尔值')
    evidence = text(ctx.data['evidence'], '压实凭证')
    liters = integer(ctx.data['liters'], '压实后容积') if success else item['liters']
    require(liters <= item['liters'], '压实后容积不可增加')
    record = ctx.data['record']
    reason = None if success else text(ctx.data['reason'], '压实失败原因')
    ctx.create(record, '压实批次', machine=ctx.key, share=item['id'], success=success, grams=item['grams'],
               before=item['liters'], after=liters, evidence_ref=evidence, reason=reason)
    if success:
        ledger.revolume(ctx, item, liters, record)
    ctx.update(machine, latest=record)
    return {'ok': success, 'record': record, 'reason': reason, 'liters': liters}


def new_box(ctx, key, category, capacity, generation, opened_at):
    ctx.create(key, '容器', category=category, capacity=integer(capacity, '容器容量', 1),
               generation=generation, state='空箱', opened_at=opened_at, manifest=[])


def container(ctx):
    require(bool(ctx.all('分离器')), '须先登记本站分离器')
    category = text(ctx.data['category'], '容器类别')
    require(active(ctx, category) is None and not any(box['category'] == category for box in ctx.all('容器')),
            '该类别已有容器历史，须通过换箱登记')
    require(ctx.generation == 1, '首箱代次须为 1')
    new_box(ctx, ctx.key, category, ctx.data['capacity'], 1, ctx.event['at'])
    return {}


def load_into(ctx, box, data):
    require(box['state'] in ('空箱', '在用'), '容器不可装箱')
    require(instant(ctx.event['at']) >= instant(box['opened_at']), '装箱早于容器启用')
    item = ledger.share(ctx, data['share'])
    require(item['compact'] and item['state'] == '正常', '份额未合格压实')
    require(data['batch'] == item['batch'], '父批次不匹配')
    category = ctx.get(item['batch'], '批次')['category']
    require(category == box['category'], '容器类别不符')
    liters = integer(data['liters'], '装箱实测升数', 1)
    space = box['capacity'] - ledger.used(ctx, box['id'])
    require(liters <= space, '容器余量不足')
    evidence = text(data['evidence'], '装箱证据')
    result = ledger.transfer(ctx, item, box['id'], key=data['output'], grams=item['grams'],
                             liters=item['liters'], received_liters=liters, state='箱内')
    line = {**result, 'compaction': item['compact'], 'event': ctx.id, 'at': ctx.event['at'], 'evidence_ref': evidence}
    state = '满载' if liters == space else '在用'
    ctx.update(box, manifest=[*box['manifest'], line], state=state)
    return {**line, 'container_state': state}


def load(ctx):
    return load_into(ctx, ctx.get(ctx.key, '容器'), ctx.data)


def swap(ctx):
    box = ctx.get(ctx.key, '容器')
    require(box['state'] == '满载', '仅满载容器可以换箱')
    now = instant(ctx.event['at'])
    require(now >= instant(box['opened_at']), '封存早于启用')
    require(all(now >= instant(line['at']) for line in box['manifest']), '封存早于已知装箱')
    known = [item for item in ctx.all('称重') if item.get('container') == ctx.key and item['state'] == '在用称重']
    require(all(now >= instant(item['measured_at']) for item in known), '封存早于已知称重')
    known.sort(key=lambda item: (instant(item['measured_at']), item['arrival']))
    ledger_grams = sum(line['grams'] for line in box['manifest'])
    baseline = known[-1]['grams'] if known else ledger_grams
    sealed = {'manifest': box['manifest'], 'known_weights': [item['id'] for item in known],
              'grams': baseline, 'ledger_grams': ledger_grams, 'weighing_delta': baseline - ledger_grams,
              'liters': ledger.used(ctx, ctx.key)}
    ctx.update(box, state='封存', sealed_at=ctx.event['at'], sealed=sealed)
    ctx.checkpoint('旧箱封存后、新箱启用前')
    new_id = ctx.data['new']
    new_box(ctx, new_id, box['category'], box['capacity'], box['generation'] + 1, ctx.event['at'])
    loading = ctx.data.get('load')
    require(loading is None or isinstance(loading, dict), '换箱联动作业须为对象')
    result = load_into(ctx, ctx.get(new_id, '容器'), loading) if loading is not None else None
    return {'sealed': sealed, 'new': new_id, 'new_generation': box['generation'] + 1, 'loading': result,
            'allowance': {target['id']: allowance(ctx, target) for target in ctx.all('暂存位')
                          if target['mode'] == '正常' and target['category'] == box['category']}}


def weigh(ctx):
    measured = instant(ctx.data['measured_at'])
    require(measured <= instant(ctx.event['at']), '称量时刻晚于登记时刻')
    grams = integer(ctx.data['grams'], '称量克数')
    responsible = text(ctx.data['responsible'], '称重责任人')
    evidence = text(ctx.data['evidence'], '称重证据')
    category = text(ctx.data['category'], '称重类别')
    reference = ctx.data.get('container')
    generation = ctx.data.get('container_generation')
    if reference is not None:
        text(reference, '容器引用')
    if generation is not None:
        integer(generation, '容器代次', 1)
    candidates = [box for box in ctx.all('容器') if box['category'] == category and
                  (reference is None or box['id'] == reference) and
                  (generation is None or box['generation'] == generation) and
                  instant(box['opened_at']) <= measured and
                  ('sealed_at' not in box or measured <= instant(box['sealed_at']))]
    arrival = ctx.db.execute('SELECT coalesce(max(seq),0)+1 FROM events').fetchone()[0]
    data = {'grams': grams, 'measured_at': ctx.data['measured_at'], 'responsible': responsible,
            'evidence_ref': evidence, 'category': category, 'arrival': arrival}
    if len(candidates) != 1:
        ctx.create(ctx.key, '称重', **data, state='待核', candidates=[box['id'] for box in candidates])
        return {'state': '待核', 'reason': '称重无法唯一绑定容器代次'}
    box = candidates[0]
    data.update(container=box['id'], container_generation=box['generation'])
    if box['state'] != '封存':
        ctx.create(ctx.key, '称重', **data, state='在用称重')
        return {'state': '在用称重', 'container': box['id'], 'container_generation': box['generation']}
    delta = grams - box['sealed']['grams']
    reason = text(ctx.data['reason'], '迟到称重更正理由')
    ctx.create(ctx.key, '称重', **data, state='封存迟到')
    record = ctx.data['correction']
    ctx.create(record, '封存更正单', **data, delta=delta, baseline=box['sealed']['grams'],
               reason=reason, weight=ctx.key, seal_evidence=box['evidence'], sealed_version=box['version'])
    return {'state': '封存迟到', 'correction': record, 'delta': delta,
            'container': box['id'], 'container_generation': box['generation']}


HANDLERS = {'separator': separator, 'press': press, 'stage': stage, 'arrive': arrive,
            'place_pending': place_pending, 'compact': compact, 'container': container,
            'load': load, 'swap': swap, 'weigh': weigh}
