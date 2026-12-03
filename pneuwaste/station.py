"""中央站接收、压实、换箱、封存称重更正与封存后复秤差额结算。"""

from . import ledger
from .store import instant, integer, require, text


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
    pending = ledger.holdings(ctx, 'place', ledger.PENDING)
    blocked = any(ctx.get(item['batch'], '批次')['original_category'] == target['category'] or
                  ctx.get(item['batch'], '批次')['category'] == target['category'] for item in pending)
    if blocked or active(ctx, target['category']) is None:
        return 0
    return max(0, target['capacity'] - ledger.used(ctx, target['id']) - reserved(ctx, target['id']))


def isolation_place(ctx, liters):
    for target in ctx.all('暂存位'):
        if target['mode'] == '隔离' and target['capacity'] - ledger.used(ctx, target['id']) >= liters:
            return target['id']
    return ledger.PENDING


def isolate(ctx, item, output, state, scope):
    place = isolation_place(ctx, item['liters'])
    return ledger.transfer(ctx, item, place, key=output, grams=item['grams'], liters=item['liters'],
                           received_liters=item['liters'], state=state, scope=scope)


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


GRANULARITY = '箱级唯一归属差额与组级确定净额入账'


def assign_all(order, cand):
    """增广路匹配：每张票落到一代箱、每代箱至多用一次；无法全部分配时返回 None。"""
    owner = {}

    def augment(ticket, seen):
        for box in cand.get(ticket, ()):
            if box in seen:
                continue
            seen.add(box)
            if box not in owner or augment(owner[box], seen):
                owner[box] = ticket
                return True
        return False

    for ticket in order:
        if not augment(ticket, set()):
            return None
    return {ticket: box for box, ticket in owner.items()}


def plan_bookings(tickets, boxes, message):
    """在已固定的候选上计算本轮入账项与待核票。

    每种相容解释里每张票落一代箱、每代箱至多用一次，漏交的票不视为零克。
    唯一归属的票按箱入账；一组票占用的箱集合与组内净差额都确定时按组入账；
    其余票留待补证，不为它们假定归属。
    """
    cand = {index: list(ticket['candidates']) for index, ticket in enumerate(tickets)}
    require(assign_all(list(cand), cand) is not None, message)
    possible = {}
    for index, options in cand.items():
        others = [other for other in cand if other != index]
        possible[index] = [box for box in options if assign_all(
            others, {other: [rest for rest in cand[other] if rest != box]
                     for other in others}) is not None]
    root = {}

    def find(node):
        root.setdefault(node, node)
        while root[node] != node:
            root[node] = root[root[node]]
            node = root[node]
        return node

    for index, options in possible.items():
        for box in options:
            left, right = find(('票', index)), find(('箱', box))
            if left != right:
                root[left] = right
    groups = {}
    for index, options in possible.items():
        group = groups.setdefault(find(('票', index)), {'票': [], '箱': set()})
        group['票'].append(index)
        group['箱'].update(options)
    items, pending = [], []
    for key in sorted(groups, key=lambda ident: min(groups[ident]['票'])):
        group = groups[key]
        occupied = sorted(group['箱'], key=lambda box: (boxes[box]['generation'], box))
        numbers = [tickets[index]['number'] for index in group['票']]
        if len(group['票']) == 1 and len(occupied) == 1:
            only = group['票'][0]
            items.append({'scope': '箱', 'tickets': numbers, 'boxes': occupied,
                          'grams': tickets[only]['grams'] - boxes[occupied[0]]['baseline']})
        elif len(group['票']) == len(occupied):
            items.append({'scope': '组', 'tickets': sorted(numbers), 'boxes': occupied,
                          'grams': sum(tickets[index]['grams'] for index in group['票']) -
                                   sum(boxes[box]['baseline'] for box in occupied)})
        else:
            pending.extend(numbers)
    return items, sorted(pending)


def basis_for(item):
    if item['scope'] == '箱':
        return f"票{item['tickets'][0]}在本轮唯一归属{item['boxes'][0]}"
    return f"票{'、'.join(item['tickets'])}占用箱组{'、'.join(item['boxes'])}，组内净差额确定，单箱归属待核"


def create_booking(ctx, seq, item, boxes, basis):
    bid = f"{ctx.key}/入账{seq}"
    ctx.create(bid, '差额入账', round=ctx.key, scope=item['scope'], tickets=item['tickets'],
               boxes=item['boxes'],
               generations={box: boxes[box]['generation'] for box in item['boxes']},
               baselines={box: boxes[box]['baseline'] for box in item['boxes']},
               grams=item['grams'], state='生效', basis=basis)
    return {'booking': bid, **item}


def settle(ctx):
    raw = ctx.data['tickets']
    require(isinstance(raw, list) and raw, '本轮须至少一张复秤票')
    prior = ctx.all('结算轮')
    settled_numbers = {ticket['number'] for obj in prior for ticket in obj['tickets']}
    settled_boxes = {box for obj in prior for box in obj['boxes']}
    registered = instant(ctx.event['at'])
    known_boxes = ctx.all('容器')
    tickets = []
    for entry in raw:
        require(isinstance(entry, dict), '复秤票须为对象')
        number = text(entry['number'], '票号')
        require(all(number != ticket['number'] for ticket in tickets), '本轮票号重复：' + number)
        require(number not in settled_numbers, '复秤票已入他轮结算：' + number)
        category = text(entry['category'], '票类别')
        measured = instant(entry['measured_at'])
        require(measured <= registered, '称量时刻晚于登记时刻')
        grams = integer(entry['grams'], '复秤克数')
        evidence = text(entry['evidence'], '票来源凭证')
        container = entry.get('container')
        generation = entry.get('container_generation')
        if container is not None:
            text(container, '票附箱号')
        if generation is not None:
            integer(generation, '票附代次', 1)
        candidates = [box for box in known_boxes
                      if box['category'] == category and box['state'] == '封存' and
                      (container is None or box['id'] == container) and
                      (generation is None or box['generation'] == generation) and
                      instant(box['opened_at']) <= measured <= instant(box['sealed_at'])]
        candidates.sort(key=lambda box: (instant(box['opened_at']), box['id']))
        require(candidates, '票无封存候选箱：' + number)
        reused = [box['id'] for box in candidates if box['id'] in settled_boxes]
        require(not reused, '候选箱已入他轮结算：' + '、'.join(reused))
        tickets.append({'number': number, 'category': category, 'measured_at': entry['measured_at'],
                        'grams': grams, 'evidence_ref': evidence, 'container': container,
                        'generation': generation, 'candidates': [box['id'] for box in candidates]})
    boxes = {}
    for ticket in tickets:
        for bid in ticket['candidates']:
            if bid not in boxes:
                box = ctx.get(bid, '容器')
                boxes[bid] = {'generation': box['generation'], 'baseline': box['sealed']['grams'],
                              'sealed_at': box['sealed_at'], 'seal_evidence': box['evidence']}
    items, pending = plan_bookings(tickets, boxes, '整轮无相容归属')
    bookings = [create_booking(ctx, seq, item, boxes, basis_for(item))
                for seq, item in enumerate(items, 1)]
    state = '办结' if not pending else '在办'
    ctx.create(ctx.key, '结算轮', granularity=GRANULARITY, tickets=tickets, boxes=boxes,
               bookings=[item['booking'] for item in bookings], booking_seq=len(bookings),
               pending=pending, proofs=[], state=state)
    return {'round': ctx.key, 'granularity': GRANULARITY, 'bookings': bookings, 'pending': pending,
            'booked_total': sum(item['grams'] for item in items), 'state': state}


def settle_proof(ctx):
    round_obj = ctx.get(ctx.key, '结算轮')
    number = text(ctx.data['ticket'], '补证票号')
    evidence = text(ctx.data['evidence'], '补证凭证')
    container = ctx.data.get('container')
    generation = ctx.data.get('container_generation')
    require(container is not None or generation is not None, '补证须附箱号或代次')
    if container is not None:
        text(container, '补证箱号')
    if generation is not None:
        integer(generation, '补证代次', 1)
    tickets = [dict(ticket) for ticket in round_obj['tickets']]
    index = next((i for i, ticket in enumerate(tickets) if ticket['number'] == number), None)
    require(index is not None, '票不在本轮：' + number)
    boxes = round_obj['boxes']
    current = tickets[index]['candidates']
    shrunk = [box for box in current if (container is None or box == container) and
              (generation is None or boxes[box]['generation'] == generation)]
    require(shrunk, '补证与已固定候选不符')
    require(len(shrunk) < len(current), '补证未缩小候选')
    effective = [ctx.get(bid, '差额入账') for bid in round_obj['bookings']]
    effective = [booking for booking in effective if booking['state'] == '生效']
    for old in effective:
        if old['scope'] == '箱' and old['tickets'] == [number]:
            require(old['boxes'][0] in shrunk, '补证与已生效入账冲突')
    tickets[index]['candidates'] = shrunk
    items, pending = plan_bookings(tickets, boxes, '补证后无相容归属')
    remaining = list(items)
    kept, cleared, created = [], [], []
    seq = round_obj['booking_seq']
    for old in effective:
        hit = next((item for item in remaining if item['scope'] == old['scope'] and
                    item['tickets'] == old['tickets'] and item['boxes'] == old['boxes'] and
                    item['grams'] == old['grams']), None)
        if hit is not None:
            remaining.remove(hit)
            kept.append(old['id'])
            continue
        require(old['scope'] == '组', '补证与已生效入账冲突')
        covering = [item for item in remaining if set(item['tickets']) <= set(old['tickets'])]
        require(sorted(no for item in covering for no in item['tickets']) == sorted(old['tickets']) and
                sorted({box for item in covering for box in item['boxes']}) == sorted(old['boxes']) and
                sum(item['grams'] for item in covering) == old['grams'], '补证后入账无法结清')
        for item in covering:
            remaining.remove(item)
        ctx.update(old, state='结清', cleared_by=ctx.id)
        cleared.append(old['id'])
        for item in covering:
            seq += 1
            created.append(create_booking(ctx, seq, item, boxes, '补证拆分：' + basis_for(item)))
    for item in remaining:
        seq += 1
        created.append(create_booking(ctx, seq, item, boxes, '补证后确定：' + basis_for(item)))
    proofs = [*round_obj['proofs'], {'ticket': number, 'container': container,
                                     'generation': generation, 'evidence_ref': evidence,
                                     'event': ctx.id}]
    state = '办结' if not pending else '在办'
    ctx.update(round_obj, tickets=tickets,
               bookings=[*round_obj['bookings'], *(item['booking'] for item in created)],
               booking_seq=seq, pending=pending, proofs=proofs, state=state)
    total = sum(ctx.get(bid, '差额入账')['grams'] for bid in kept)
    total += sum(item['grams'] for item in created)
    return {'round': ctx.key, 'ticket': number, 'candidates': shrunk, 'kept': kept,
            'cleared': cleared, 'created': created, 'pending': pending,
            'booked_total': total, 'state': state}


HANDLERS = {'separator': separator, 'press': press, 'stage': stage, 'arrive': arrive,
            'place_pending': place_pending, 'compact': compact, 'container': container,
            'load': load, 'swap': swap, 'weigh': weigh, 'settle': settle,
            'settle_proof': settle_proof}
