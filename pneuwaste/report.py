"""从同一读事务生成中文裁定和可查询的明细。"""
import json
from collections import defaultdict

from . import ledger, station
from .store import Operation


def report(store):
    with store.transaction():
        events = []
        for row in store.db.execute('SELECT * FROM events ORDER BY seq'):
            event = dict(row)
            event['payload'] = json.loads(event['payload'])
            event['receipt'] = json.loads(event['receipt'])
            receipt = event['receipt']
            suffix = receipt.get('reason') or ('已登记' if receipt['ok'] else '拒绝')
            event['裁定'] = f"{event['id']}：{suffix}"
            events.append(event)
        by_evidence = {item['id']: item for item in events}
        ctx = Operation(store.db, {'id': '', 'object': ''}, None)
        objects = [ctx.find(row[0]) for row in store.db.execute('SELECT id FROM objects ORDER BY id')]
        balances = defaultdict(list)
        for row in store.db.execute('SELECT * FROM holdings WHERE grams>0 ORDER BY id'):
            item = dict(row)
            item['evidence_rule'] = by_evidence[item['evidence']]['rule']
            balances[item['batch']].append(item)
        batches = []
        for batch in (obj for obj in objects if obj['kind'] == '批次'):
            shares = balances[batch['id']]
            total = sum(item['grams'] for item in shares)
            batches.append({**batch, 'positions': shares, 'accounted_grams': total,
                            'conserved': total == batch['accepted_grams']})
        stages = [{**target, 'occupied': ledger.used(ctx, target['id']),
                   'reserved': station.reserved(ctx, target['id']),
                   'allowance': station.allowance(ctx, target) if target['mode'] == '正常' else 0}
                  for target in objects if target['kind'] == '暂存位']
        boxes = [{**box, 'occupied': ledger.used(ctx, box['id']),
                  'grams': sum(item['grams'] for item in ledger.holdings(ctx, 'place', box['id']))}
                 for box in objects if box['kind'] == '容器']
        rounds = [obj for obj in objects if obj['kind'] == '结算轮']
        bookings = [obj for obj in objects if obj['kind'] == '差额入账']
        effective = [item for item in bookings if item['state'] == '生效']
        differences = {'生效合计': sum(item['grams'] for item in effective),
                       '按箱': {item['boxes'][0]: item['grams']
                               for item in effective if item['scope'] == '箱'},
                       '按组': [{'round': item['round'], 'boxes': item['boxes'], 'grams': item['grams']}
                               for item in effective if item['scope'] == '组'],
                       '待核票': [{'round': obj['id'], 'ticket': number}
                                 for obj in rounds for number in obj['pending']]}
        return {'批次': batches, '暂存位': stages, '容器': boxes, '事件': events, '对象': objects,
                '预留': [dict(row) for row in store.db.execute('SELECT * FROM reservations ORDER BY cycle')],
                '设备占用': [dict(row) for row in store.db.execute('SELECT * FROM locks ORDER BY resource')],
                '实物分录': [dict(row) for row in store.db.execute('SELECT * FROM movements ORDER BY seq')],
                '封存更正': [obj for obj in objects if obj['kind'] == '封存更正单'],
                '结算轮': rounds, '差额入账': bookings, '差额账': differences}
