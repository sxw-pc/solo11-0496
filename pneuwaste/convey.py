"""有向管网、原子预留与跨班接班。"""
from . import ledger
from .store import integer, require, text


def segment(ctx):
    origin = text(ctx.data['origin'], '起点')
    target = text(ctx.data['target'], '终点')
    require(origin != target, '管段两端必须不同')
    ctx.create(ctx.key, '管段', origin=origin, target=target,
               group=text(ctx.data['group'], '互斥组'),
               expected=text(ctx.data['expected'], '期望阀位'), actual=text(ctx.data['actual'], '实测阀位'))
    return {}


def valve(ctx):
    obj = ctx.get(ctx.key, '管段')
    ctx.update(obj, actual=text(ctx.data['actual'], '实测阀位'))
    return {}


def fan(ctx):
    state = ctx.data['state']
    require(state in ('就绪', '中断'), '未知风机工况')
    obj = ctx.find(ctx.key)
    if obj:
        ctx.update(ctx.get(ctx.key, '风机'), state=state)
    else:
        ctx.create(ctx.key, '风机', state=state)
    return {}


def path_objects(ctx, cycle, route=None):
    return [ctx.get(key, '管段') for key in (cycle['path'] if route is None else route)]


def resources(path):
    return {key for part in path for key in ('管段/' + part['id'], '互斥组/' + part['group'])}


def equipment(ctx, cycle, path):
    fan_obj = ctx.get(cycle['fan'], '风机')
    require(fan_obj['state'] == '就绪', '风机工况不可用')
    for part in path:
        require(part['actual'] == part['expected'], '阀不到位：' + part['id'])
    return {'fan': fan_obj['evidence'],
            'valves': {part['id']: part['evidence'] for part in path}}


def claim(ctx, cycle, path):
    for resource in sorted(resources(path)):
        owner = ctx.db.execute('SELECT cycle FROM locks WHERE resource=?', (resource,)).fetchone()
        require(not owner or owner[0] == cycle, '互斥设备已占用：' + resource)
        if not owner:
            ctx.db.execute('INSERT INTO locks VALUES (?,?)', (resource, cycle))


def trim(ctx, cycle, keep):
    for row in ctx.db.execute('SELECT resource FROM locks WHERE cycle=?', (cycle,)).fetchall():
        if row[0] not in keep:
            ctx.db.execute('DELETE FROM locks WHERE resource=?', (row[0],))


def reconcile(ctx, cycle):
    """封仓周期按操作完成后的真实余额逐项交回设备，并在管内走空时结清站端预留。

    未提交封仓确认的旧周期返回 None，保持原占用方式。互斥组随仍留料的管段
    逐项保留：组内任一管段仍有本趟物料，整组继续占用。
    """
    if not cycle.get('sealed'):
        return None
    held_places = {item['place'] for item in ledger.holdings(ctx, 'cycle', ctx.key)
                   if item['place'] in cycle['path']}
    retained = [part for part in path_objects(ctx, cycle) if part['id'] in held_places]
    keep = resources(retained)
    released = []
    for row in ctx.db.execute('SELECT resource FROM locks WHERE cycle=? ORDER BY resource', (ctx.key,)).fetchall():
        if row[0] not in keep:
            ctx.db.execute('DELETE FROM locks WHERE resource=?', (row[0],))
            released.append(row[0])
    reservation_closed = False
    if not held_places:
        reservation_closed = ctx.db.execute(
            'DELETE FROM reservations WHERE cycle=?', (ctx.key,)).rowcount > 0
    held = [row[0] for row in ctx.db.execute(
        'SELECT resource FROM locks WHERE cycle=? ORDER BY resource', (ctx.key,)).fetchall()]
    return {'交回设备': released, '仍占用': held, '留料管段': sorted(held_places),
            '预留已结清': reservation_closed}


def seal(ctx):
    cycle = ctx.get(ctx.key, '周期')
    require(cycle['state'] in ('预留', '运行') and not cycle.get('sealed'), '当前周期不可确认停止离仓')
    evidence = text(ctx.data['evidence'], '封仓确认证据')
    ctx.update(cycle, sealed=True)
    result = reconcile(ctx, {**cycle, 'sealed': True})
    return {'decision': '已封仓：本趟停止离仓，仓内份额留原账', 'seal_evidence': evidence, **result}


def start(ctx):
    from .station import allowance

    require(ctx.find(ctx.key) is None, '周期已提交')
    source = ctx.get(ctx.data['bunker'], '蓄仓')
    stage = ctx.get(ctx.data['stage'], '暂存位')
    require(stage['mode'] == '正常' and stage['category'] == source['category'], '站端类别不符')
    route = ctx.data['path']
    require(isinstance(route, list) and route and all(isinstance(key, str) for key in route), '需要有向管段路径')
    require(len(set(route)) == len(route), '路径有重复管段')
    path = path_objects(ctx, {}, route)
    require(path[0]['origin'] == source['id'] and path[-1]['target'] == stage['separator'] and
            all(a['target'] == b['origin'] for a, b in zip(path, path[1:])), '路径不可达')
    nodes = [path[0]['origin'], *(part['target'] for part in path)]
    require(len(set(nodes)) == len(nodes), '路径不得回环')
    liters = integer(ctx.data['reserve'], '预留升数', 1)
    data = {'path': route, 'stage': stage['id'], 'bunker': source['id'], 'category': source['category'],
            'fan': ctx.data['fan'], 'crew': text(ctx.data['crew'], '班组'), 'state': '预留', 'resumed': False}
    readings = equipment(ctx, data, path)
    require(allowance(ctx, stage) >= liters, '站端可预留容积不足或有隔离待转物料')
    ctx.create(ctx.key, '周期', **data)
    claim(ctx, ctx.key, path)
    ctx.db.execute('INSERT INTO reservations VALUES (?,?,?)', (ctx.key, stage['id'], liters))
    return {'transition': ['待判', '预留'], 'reserved': liters, 'path': route, 'readings': readings}


def cycle_item(ctx, cycle):
    item = ledger.share(ctx, ctx.data['share'])
    require(item['cycle'] == cycle['id'] and item['place'] in cycle['path'], '份额不在本周期管段')
    return item


def release(ctx):
    cycle = ctx.get(ctx.key, '周期')
    require(not cycle.get('sealed'), '本趟已封仓，停止离仓：仓内份额留原账，可由其他周期取走')
    require(cycle['state'] in ('预留', '运行') and not cycle['resumed'], '当前周期不可离仓释放')
    equipment(ctx, cycle, path_objects(ctx, cycle))
    item = ledger.share(ctx, ctx.data['share'])
    require(item['place'] == cycle['bunker'] and item['state'] == '正常', '份额不在蓄仓或已隔离')
    batch = ctx.get(item['batch'], '批次')
    require(batch['category'] == cycle['category'], '批次类别与周期不符')
    inlet = ctx.get(batch['port'], '投料口')
    require(inlet['opening'] == '释放到位', '开仓门阀未到位')
    evidence = text(ctx.data['evidence'], '释放实测证据')
    result = ledger.measured(ctx, item, cycle['path'][0], cycle=ctx.key)
    ctx.update(cycle, state='运行')
    return {**result, 'decision': '当时放行', 'door_evidence': inlet['evidence'], 'measurement': evidence}


def next_segment(ctx, cycle, item):
    index = cycle['path'].index(item['place']) + 1
    require(index < len(cycle['path']) and ctx.data['target'] == cycle['path'][index], '只能迁移到下一相邻管段')
    text(ctx.data['evidence'], '通过实测证据')
    return cycle['path'][index]


def move(ctx):
    cycle = ctx.get(ctx.key, '周期')
    require(cycle['state'] == '运行', '周期未运行')
    item = cycle_item(ctx, cycle)
    route = cycle['path'][cycle['path'].index(item['place']):]
    equipment(ctx, cycle, path_objects(ctx, cycle, route))
    target = next_segment(ctx, cycle, item)
    result = ledger.measured(ctx, item, target, cycle=ctx.key)
    ctx.update(cycle)
    return {**result, '交回': reconcile(ctx, cycle)}


def interrupt(ctx):
    cycle = ctx.get(ctx.key, '周期')
    require(cycle['state'] in ('预留', '运行'), '周期不可中断')
    reason = ctx.data['reason']
    require(reason in ('堵塞', '阀不到位', '风机中断'), '未知中断原因')
    position = ctx.get(ctx.data['segment'], '管段')['id']
    require(position in cycle['path'], '中断位置不在周期路径')
    items = ledger.holdings(ctx, 'cycle', ctx.key)
    affected = {item['place'] for item in items} | {position}
    retained = [part for part in path_objects(ctx, cycle) if part['id'] in affected]
    trim(ctx, ctx.key, resources(retained))
    confirmed = [{k: item[k] for k in ('id', 'place', 'grams', 'liters')} for item in items]
    ctx.update(cycle, state='暂停', reason=reason, interruption=position, confirmed=confirmed,
               interruption_evidence=text(ctx.data['evidence'], '中断证据'))
    return {'reason': reason, 'last_confirmed': confirmed, 'segment': position}


def clean(ctx):
    cycle = ctx.get(ctx.key, '周期')
    require(cycle['state'] == '暂停', '清管需要当前暂停周期')
    item = cycle_item(ctx, cycle)
    order = ctx.data['order']
    crew = text(ctx.data['crew'], '接班班组')
    ctx.create(order, '清管单', cycle=ctx.key, crew=crew, source=item['id'],
               evidence_ref=text(ctx.data['evidence'], '清管实测证据'))
    state = {'正常': '人工回收', '在途混物': '混物处置', '在途隔离': '回收隔离'}[item['state']]
    result = ledger.measured(ctx, item, ledger.RECOVERY, state=state)
    ctx.update(cycle, crew=crew)
    return {**result, 'order': order}


def resume(ctx):
    cycle = ctx.get(ctx.key, '周期')
    require(cycle['state'] == '暂停', '续送需要当前暂停周期')
    item = cycle_item(ctx, cycle)
    items = ledger.holdings(ctx, 'cycle', ctx.key)
    first = min(cycle['path'].index(held['place']) for held in items)
    path = path_objects(ctx, cycle, cycle['path'][first:])
    equipment(ctx, cycle, path)
    terminal = item['place'] == cycle['path'][-1]
    target = item['place'] if terminal else next_segment(ctx, cycle, item)
    if terminal:
        require(ctx.data['target'] == target, '末段续送须引用末段实物')
        text(ctx.data['evidence'], '续送实测证据')
    claim(ctx, ctx.key, path)
    trim(ctx, ctx.key, resources(path))
    crew = text(ctx.data['crew'], '接班班组')
    ctx.update(cycle, state='运行', crew=crew, resumed=True, resume_from=item['place'])
    ctx.checkpoint('续送登记后、实物分录前')
    result = ledger.measured(ctx, item, target, cycle=ctx.key)
    return {**result, 'crew': crew, 'transition': ['暂停', '运行'], '交回': reconcile(ctx, cycle)}


def finish(ctx):
    cycle = ctx.get(ctx.key, '周期')
    require(cycle['state'] in ('预留', '运行', '暂停'), '周期不可结案')
    require(not ledger.holdings(ctx, 'cycle', ctx.key), '仍有管段留存物料')
    trim(ctx, ctx.key, set())
    ctx.db.execute('DELETE FROM reservations WHERE cycle=?', (ctx.key,))
    ctx.update(cycle, state='完成')
    return {'transition': [cycle['state'], '完成']}


HANDLERS = {'segment': segment, 'valve': valve, 'fan': fan, 'start': start, 'release': release,
            'move': move, 'seal': seal, 'interrupt': interrupt, 'clean': clean, 'resume': resume,
            'finish': finish}
