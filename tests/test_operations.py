import copy
import json
import io
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stdout
from pathlib import Path

import pneuwaste
from pneuwaste.__main__ import main, read_fixture, run_fixture
from pneuwaste.report import report
from pneuwaste.store import Conflict, Store

ROOT = Path(__file__).resolve().parents[1]
FIX = ROOT / 'fixtures'
DEMO = ROOT / 'pneuwaste' / 'data'


def event(id, kind, obj, expect=0, **data):
    return {'id': id, 'kind': kind, 'object': obj, 'expect': expect,
            'at': '2026-04-12T08:42:00+08:00', 'data': data}


def cli(*args):
    output = io.StringIO()
    with redirect_stdout(output):
        try:
            status = main(list(map(str, args)))
        except SystemExit as exc:
            status = exc.code
    if status:
        raise AssertionError(f'入口返回 {status}：{output.getvalue()}')
    return output.getvalue()


def index(rows, key='id'):
    return {row[key]: row for row in rows}


class Operations(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        print(f'被测试包：{pneuwaste.__file__}', flush=True)

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / 'work.sqlite'

    def assertConserved(self, snapshot):
        self.assertTrue(all(batch['conserved'] for batch in snapshot['批次']))
        totals = {}
        for line in snapshot['实物分录']:
            totals[line['event']] = totals.get(line['event'], 0) + line['grams']
        receipts = index(snapshot['事件'])
        for id, grams in totals.items():
            if receipts[id]['kind'] != 'deposit':
                self.assertEqual(grams, 0, id)

    def test_all_independent_cli_fixtures_and_reopen(self):
        expectations = {
            ('intake', 'normal'): {'投-仓': 110}, ('intake', 'failure'): {},
            ('convey', 'normal'): {'运-仓': 10, '运-暂存': 100},
            ('convey', 'failure'): {'运-仓': 10, '运-段1': 40, '运-段2': 60},
            ('station', 'normal'): {'站-箱1': 110}, ('station', 'failure'): {'站-暂存': 110},
        }
        for (domain, variant), places in expectations.items():
            with self.subTest(domain=domain, variant=variant):
                path = self.path.with_name(f'{domain}-{variant}.sqlite')
                result = json.loads(cli(domain, '--db', path, '--fixture', FIX / f'{domain}-{variant}.json'))
                self.assertGreaterEqual(len(result['回执']), 3)
                output = json.loads(cli('report', '--db', path))
                self.assertEqual({item['place']: item['grams']
                                  for item in output['批次'][0]['positions']}, places)
                self.assertConserved(output)
                self.assertTrue(json.loads(cli('audit', '--db', path))['ok'])
                if domain == 'station' and variant == 'failure':
                    self.assertEqual(index(output['暂存位'])['站-暂存']['occupied'], 6)
                    self.assertEqual(result['回执'][-1]['reason'], '压实机行程未完成')
                if domain == 'convey' and variant == 'failure':
                    self.assertEqual(len(result['回执'][-1]['last_confirmed']), 2)
                    self.assertEqual(result['回执'][-1]['reason'], '堵塞')

    def test_admission_distinct_reasons_and_idempotence_after_reopen(self):
        with Store(self.path) as store:
            original = run_fixture(store, FIX / 'intake-normal.json')['回执'][-1]
            datum = read_fixture(FIX / 'intake-normal.json')[1][-1]
            store.apply(event('closed', 'door', '投-口', 1, opening='未到位'))
            candidates = [('门阀未到位', '纸类', 1), ('投料类别与蓄仓不符', '玻璃类', 1),
                          ('蓄仓容积不足', '纸类', 4)]
            for i, (reason, category, liters) in enumerate(candidates):
                if i == 1:
                    store.apply(event('open', 'door', '投-口', 2, opening='投料到位'))
                receipt = store.apply(event(f'in-{i}', 'deposit', f'批-{i}', port='投-口', category=category,
                                            grams=5, liters=liters, output=f'份额-{i}'))
                self.assertEqual(receipt['reason'], reason)
        with Store(self.path) as reopened:
            snapshot = reopened.snapshot()
            self.assertEqual(reopened.apply(datum), original)
            changed = copy.deepcopy(datum)
            changed['data']['grams'] = 999
            with self.assertRaises(Conflict):
                reopened.apply(changed)
            self.assertEqual(snapshot, reopened.snapshot())
            self.assertEqual(len(snapshot['movements']), 1)
            self.assertEqual(sum(x['grams'] for x in snapshot['holdings']), 110)
            self.assertTrue(reopened.audit()['ok'])

    def test_paths_readings_and_invalid_transfers(self):
        fixture, _ = read_fixture(FIX / 'convey-failure.json')
        start, release, move, _ = fixture['events']
        with Store(self.path) as store:
            for item in fixture['setup']:
                self.assertTrue(store.apply(item)['ok'])
            route = start['data']['path']
            wrong = copy.deepcopy(start)
            wrong['id'] = '反向'
            wrong['data']['path'] = list(reversed(route))
            self.assertEqual(store.apply(wrong)['reason'], '路径不可达')
            store.apply(event('闭阀', 'valve', '运-段2', 1, actual='关闭'))
            self.assertIn('阀不到位', store.apply({**start, 'id': '错阀'})['reason'])
            store.apply(event('开阀', 'valve', '运-段2', 2, actual='开启'))
            store.apply(event('停机', 'fan', '运-风机', 1, state='中断'))
            self.assertIn('风机', store.apply({**start, 'id': '缺风'})['reason'])
            self.assertFalse(store.snapshot()['locks'])
            store.apply(event('复机', 'fan', '运-风机', 2, state='就绪'))
            self.assertTrue(store.apply(start)['ok'])
            self.assertTrue(store.apply(release)['ok'])
            invalid = {**move, 'id': '超余额', 'data': {**move['data'], 'grams': 101}}
            self.assertEqual(store.apply(invalid)['reason'], '上游份额余额不足')
            invalid = {**move, 'id': '跳段', 'data': {**move['data'], 'target': '分离器'}}
            self.assertIn('相邻', store.apply(invalid)['reason'])
            self.assertTrue(store.apply(move)['ok'])
            self.assertEqual(index(report(store)['暂存位'])['运-暂存']['occupied'], 0)
            self.assertConserved(report(store))

    def test_valve_and_fan_interruption_preserve_position(self):
        fixture, _ = read_fixture(FIX / 'convey-failure.json')
        for reason in ('阀不到位', '风机中断'):
            with self.subTest(reason=reason):
                path = self.path.with_name(reason + '.sqlite')
                with Store(path) as store:
                    for item in fixture['setup'] + fixture['events'][:2]:
                        self.assertTrue(store.apply(item)['ok'])
                    if reason == '阀不到位':
                        reading = event('失位', 'valve', '运-段1', 1, actual='关闭')
                    else:
                        reading = event('失速', 'fan', '运-风机', 1, state='中断')
                    self.assertTrue(store.apply(reading)['ok'])
                    interrupt = event('中断', 'interrupt', '运-周期', 2, reason=reason,
                                      segment='运-段1', evidence=reading['id'])
                    receipt = store.apply(interrupt)
                    self.assertEqual(receipt['last_confirmed'][0]['place'], '运-段1')
                    self.assertEqual(receipt['reason'], reason)
                    snapshot = report(store)
                    self.assertEqual({x['resource'] for x in snapshot['设备占用']},
                                     {'管段/运-段1', '互斥组/运-阀组1'})
                    self.assertConserved(snapshot)
                    self.assertTrue(store.audit()['ok'])

    def test_two_connections_compete_for_equipment_or_last_liters(self):
        for resource in ('阀组', '站端'):
            with self.subTest(resource=resource):
                path = self.path.with_name(resource + '.sqlite')
                fixture, _ = read_fixture(FIX / 'convey-failure.json')
                first = fixture['events'][0]
                other = {**first, 'id': 'second', 'object': '周期乙', 'data': {**first['data'], 'crew': '竹组'}}
                with Store(path) as store:
                    for item in fixture['setup']:
                        store.apply(item)
                    if resource == '站端':
                        for obj, origin, target in [('另1', '运-仓', '另节点'), ('另2', '另节点', '分离器')]:
                            self.assertTrue(store.apply(event(obj, 'segment', obj, origin=origin, target=target,
                                                              group=obj, expected='开启', actual='开启'))['ok'])
                        other['data']['path'] = ['另1', '另2']
                        for action in (first, other):
                            action['data']['reserve'] = 20
                barrier = threading.Barrier(2)

                def contend(action):
                    with Store(path) as connection:
                        barrier.wait(timeout=8)
                        return connection.apply(action)

                with ThreadPoolExecutor(2) as pool:
                    results = list(pool.map(contend, (first, other)))
                winner = next(r for r in results if r['ok'])
                loser = next(r for r in results if not r['ok'])
                self.assertIn('互斥设备' if resource == '阀组' else '站端可预留', loser['reason'])
                with Store(path) as store:
                    snapshot = store.snapshot()
                    self.assertEqual({row['cycle'] for row in snapshot['reservations'] + snapshot['locks']},
                                     {winner['object']})
                    self.assertEqual(len(snapshot['locks']), 4)
                    self.assertTrue(store.audit()['ok'])

    def test_late_observation_keeps_past_decision_and_mixed_contact(self):
        _, operations = read_fixture(DEMO / '1-observation.json')
        with Store(self.path) as store:
            for item in operations:
                result = store.apply(item)
                if item['kind'] == 'observe':
                    self.assertEqual(result['reviews'][0]['original']['decision'], '当时放行')
                    self.assertEqual({share['state'] for share in report(store)['批次'][0]['positions']},
                                     {'隔离待复检', '在途混物'})
                if item['kind'] == 'arrive':
                    self.assertFalse(result['accepted_normal'])
                    self.assertEqual(result['to'], '站端隔离待转位')
                if item['id'] == '观察-启动再周期':
                    self.assertFalse(result['ok'])
                if item['kind'] == 'correct':
                    self.assertIn('在途混物', {share['state'] for share in report(store)['批次'][0]['positions']})
            snapshot = report(store)
            self.assertEqual({s['place']: s['state'] for s in snapshot['批次'][0]['positions']},
                             {'观察-仓': '正常', '观察-隔离增补': '混物处置'})
            self.assertTrue(store.audit()['ok'])
            self.assertConserved(snapshot)

    def test_post_arrival_observation_transfers_current_station_balance(self):
        with Store(self.path) as store:
            run_fixture(store, FIX / 'station-failure.json')
            observe = event('观察在站', 'observe', '站-批', 1, actual_category='混类', evidence='模拟留样',
                            order='站复核', ranges=[{'share': '站-仓份', 'scope': '在站范围', 'contact': '混入'}])
            observe['at'] = '2026-04-12T08:03:00+08:00'
            receipt = store.apply(observe)
            self.assertTrue(receipt['ok'])
            self.assertEqual(receipt['affected'][0]['from'], '站-暂存')
            self.assertEqual(receipt['affected'][0]['to'], '站端隔离待转位')
            output = report(store)
            self.assertEqual(index(output['暂存位'])['站-暂存']['occupied'], 0)
            self.assertConserved(output)
            self.assertEqual(index(output['事件'])['站-到达周期']['receipt']['to'], '站-暂存')

    def test_compaction_failure_then_one_success_and_one_load(self):
        with Store(self.path) as store:
            run_fixture(store, FIX / 'station-failure.json')
            before = report(store)
            self.assertEqual(before['批次'][0]['positions'][0]['liters'], 6)
            compact = event('压复', 'compact', '压实机', 2, share='站-站份周期', record='复压记录',
                            success=True, liters=3, evidence='恢复后行程记录')
            self.assertTrue(store.apply(compact)['ok'])
            self.assertTrue(store.apply(compact)['ok'])
            load = event('装复', 'load', '站-箱1', 1, share='站-站份周期', output='站装箱份', batch='站-批',
                         liters=2, evidence='模拟装箱回执')
            self.assertTrue(store.apply(load)['ok'])
            self.assertTrue(store.apply(load)['ok'])
            self.assertFalse(store.apply({**load, 'id': '装重', 'expect': 2})['ok'])
            snapshot = report(store)
            self.assertEqual(len(index(snapshot['容器'])['站-箱1']['manifest']), 1)
            self.assertEqual(len([x for x in snapshot['实物分录'] if x['event'] == '装复']), 2)
            self.assertEqual(index(snapshot['暂存位'])['站-暂存']['occupied'], 0)
            self.assertConserved(snapshot)
            self.assertTrue(store.audit()['ok'])

    def test_cross_shift_fault_rollback_and_reopen_before_retry(self):
        _, operations = read_fixture(DEMO / '2-handover.json')
        at_resume = next(i for i, item in enumerate(operations) if item['id'] == '接班-恢复续送')
        resume = operations[at_resume]
        with Store(self.path) as store:
            receipts = [store.apply(item) for item in operations[:at_resume]]
            self.assertEqual(receipts[-2]['reason'], '对象版本过期')
            clean = next(item for item in operations if item['kind'] == 'clean')
            self.assertEqual(store.apply(clean)['grams'], 20)
            repeated = {**clean, 'id': '双重清管', 'expect': 6,
                        'data': {**clean['data'], 'output': '重复回收'}}
            self.assertIn('对象已存在', store.apply(repeated)['reason'])
            before = store.snapshot()
            self.assertEqual({x['resource'] for x in before['locks']}, {'管段/接班-段1', '互斥组/接班-阀组1'})
            checkpoints = []

            def interrupted(checkpoint):
                checkpoints.append(checkpoint)
                raise RuntimeError('模拟提交中断')

            with self.assertRaisesRegex(RuntimeError, '模拟提交中断'):
                store.apply(resume, fault=interrupted)
            self.assertEqual(checkpoints, ['续送登记后、实物分录前'])
            self.assertEqual(store.snapshot(), before)
        with Store(self.path) as reopened:
            self.assertEqual(reopened.snapshot(), before)
            self.assertTrue(reopened.apply(resume)['ok'])
            for item in operations[at_resume + 1:]:
                self.assertTrue(reopened.apply(item)['ok'])
            data = report(reopened)
            self.assertEqual({x['place']: x['grams'] for x in data['批次'][0]['positions']},
                             {'接班-仓': 20, '人工回收': 20, '接班-暂存': 30, '接班-箱1': 30})
            self.assertEqual(len([item for item in data['对象'] if item['kind'] == '清管单']), 1)
            self.assertEqual(len([item for item in data['对象'] if item['kind'] == '分离器接收单']), 2)
            self.assertFalse(data['预留'])
            self.assertConserved(data)
            self.assertTrue(reopened.audit()['ok'])

    def test_exchange_atomicity_and_weighing_responsibility(self):
        _, operations = read_fixture(DEMO / '3-exchange.json')
        # The press is shared by the three demo paths. Run the earlier paths in order.
        with Store(self.path) as store:
            for path in sorted(DEMO.glob('[12]*.json')):
                run_fixture(store, path, demo=True)
            prior = None
            replacement = None
            for item in operations:
                if item['id'] == '换箱-换箱失败':
                    prior = report(store)
                result = store.apply(item)
                if item['id'] == '换箱-换箱失败':
                    after = report(store)
                    self.assertFalse(result['ok'])
                    for key in ('容器', '暂存位', '设备占用', '预留', '实物分录'):
                        self.assertEqual(prior[key], after[key])
                if item['id'] == '换箱-满载拒启':
                    self.assertIn('可预留容积不足', result['reason'])
                if item['id'] == '换箱-换箱提交':
                    self.assertEqual(result['allowance']['换箱-暂存'], 10)
                    replacement = index(report(store)['容器'])['换箱-箱2']
                if item['id'] == '换箱-启动丙':
                    self.assertTrue(result['ok'])
                if item['id'] == '换箱-旧箱迟到称量':
                    self.assertEqual(result['delta'], 4)
            snapshot = report(store)
            boxes = index(snapshot['容器'])
            old = boxes['换箱-箱1']
            self.assertEqual((old['sealed']['grams'], old['sealed']['ledger_grams'], old['grams']), (93, 90, 90))
            self.assertEqual(boxes['换箱-箱2'], replacement)
            self.assertEqual((replacement['generation'], replacement['occupied'], replacement['grams']), (2, 2, 75))
            correction = snapshot['封存更正'][0]
            self.assertEqual((correction['container'], correction['container_generation']), ('换箱-箱1', 1))
            self.assertEqual((correction['responsible'], correction['seal_evidence']), ('虚构值班乙', '换箱-换箱提交'))
            self.assertEqual(index(snapshot['对象'])['换箱-称重3']['state'], '待核')
            self.assertConserved(snapshot)
            self.assertTrue(store.audit()['ok'])

    def test_batch_settlement_group_scope_and_next_shift_proof(self):
        def ts(hour, minute):
            return f'2026-04-12T{hour:02d}:{minute:02d}:00+08:00'

        versions = {}
        with Store(self.path) as store:
            def apply(id, kind, obj, at, ok=True, generation=1, **data):
                receipt = store.apply({'id': id, 'kind': kind, 'object': obj, 'generation': generation,
                                       'expect': versions.get(obj, 0), 'at': at, 'data': data})
                self.assertEqual(receipt['ok'], ok, receipt)
                if ok:
                    versions[obj] = receipt['version']
                return receipt

            apply('设施-分离', 'separator', '分离器', ts(8, 0), name='青苇模拟站')
            apply('设施-压实', 'press', '压实机', ts(8, 0), separator='分离器')
            apply('设施-隔离', 'stage', '隔离位', ts(8, 0), separator='分离器', mode='隔离', capacity=5)
            apply('设施-仓', 'bunker', '仓', ts(8, 0), category='纸类', capacity=10)
            apply('设施-口', 'port', '口', ts(8, 0), bunker='仓', opening='投料到位')
            apply('设施-段1', 'segment', '段1', ts(8, 0), origin='仓', target='节点',
                  group='阀组1', expected='开启', actual='开启')
            apply('设施-段2', 'segment', '段2', ts(8, 0), origin='节点', target='分离器',
                  group='阀组2', expected='开启', actual='开启')
            apply('设施-风机', 'fan', '风机', ts(8, 0), state='就绪')
            apply('设施-暂存', 'stage', '暂存', ts(8, 0), separator='分离器', mode='正常',
                  category='纸类', capacity=20)
            apply('设施-箱甲', 'container', '箱甲', ts(8, 0), category='纸类', capacity=4)

            def batch(tag, grams, box, hour, minute, box_generation=1):
                def at(offset):
                    return ts(hour, minute + offset)
                apply(f'投{tag}', 'deposit', f'批{tag}', at(0), port='口', category='纸类',
                      output=f'仓份{tag}', grams=grams, liters=8)
                apply(f'门{tag}', 'door', '口', at(1), opening='释放到位')
                apply(f'启{tag}', 'start', f'周期{tag}', at(2), bunker='仓', path=['段1', '段2'],
                      stage='暂存', fan='风机', crew='松组', reserve=8)
                apply(f'放{tag}', 'release', f'周期{tag}', at(3), evidence=f'实测-放{tag}',
                      share=f'仓份{tag}', output=f'管份{tag}', batch=f'批{tag}', grams=grams,
                      source_liters=8, liters=8)
                apply(f'过{tag}', 'move', f'周期{tag}', at(4), evidence=f'实测-过{tag}',
                      share=f'管份{tag}', output=f'末份{tag}', batch=f'批{tag}', grams=grams,
                      source_liters=8, liters=8, target='段2')
                apply(f'到{tag}', 'arrive', f'周期{tag}', at(5), evidence=f'实测-到{tag}',
                      share=f'末份{tag}', output=f'站份{tag}', batch=f'批{tag}', grams=grams,
                      source_liters=8, liters=6, separator='分离器', category='纸类',
                      receipt=f'接收{tag}')
                apply(f'结{tag}', 'finish', f'周期{tag}', at(6))
                apply(f'压{tag}', 'compact', '压实机', at(7), share=f'站份{tag}',
                      record=f'压记{tag}', success=True, liters=4, evidence=f'实测-压{tag}')
                apply(f'装{tag}', 'load', box, at(8), share=f'站份{tag}', output=f'箱份{tag}',
                      batch=f'批{tag}', liters=4, evidence=f'实测-装{tag}',
                      generation=box_generation)
                apply(f'门{tag}回', 'door', '口', at(8), opening='投料到位')

            def swap(old, new, hour, minute, old_generation=1):
                receipt = apply(f'换{old}', 'swap', old, ts(hour, minute), new=new,
                                generation=old_generation)
                versions[new] = 1
                return receipt

            # 用正常装箱和换箱造出各代封存基准。
            batch('甲', 100, '箱甲', 8, 1)
            sealed = swap('箱甲', '箱乙', 8, 10)['sealed']
            self.assertEqual((sealed['grams'], sealed['ledger_grams']), (100, 100))
            batch('乙', 98, '箱乙', 8, 11, 2)
            weighed = apply('称乙', 'weigh', '称乙', ts(8, 19), category='纸类', container='箱乙',
                            container_generation=2, measured_at=ts(8, 19), grams=100,
                            responsible='值班甲', evidence='称重条-乙')
            self.assertEqual(weighed['state'], '在用称重')
            sealed = swap('箱乙', '箱丙', 8, 20, 2)['sealed']
            self.assertEqual((sealed['grams'], sealed['ledger_grams']), (100, 98))
            self.assertEqual(sealed['known_weights'], ['称乙'])
            batch('丙', 90, '箱丙', 8, 21, 3)
            sealed = swap('箱丙', '箱丁', 8, 30, 3)['sealed']
            self.assertEqual((sealed['grams'], sealed['ledger_grams']), (90, 90))
            batch('丁', 100, '箱丁', 8, 31, 4)
            self.assertEqual(swap('箱丁', '箱戊', 8, 40, 4)['sealed']['grams'], 100)
            batch('戊', 120, '箱戊', 8, 41, 5)
            self.assertEqual(swap('箱戊', '箱己', 8, 50, 5)['sealed']['grams'], 120)
            batch('己', 60, '箱己', 8, 51, 6)
            swap('箱己', '箱庚', 9, 0, 6)

            def ticket(number, hour, minute, grams):
                return {'number': number, 'category': '纸类', 'measured_at': ts(hour, minute),
                        'grams': grams, 'evidence': f'磅单-{number}'}

            # 三代箱一轮复秤：交界两张票占满甲、乙，95 克只能归丙。
            first = apply('结-轮1', 'settle', '轮-甲乙丙', ts(9, 1),
                          tickets=[ticket('票-110', 8, 10, 110), ticket('票-120', 8, 10, 120),
                                   ticket('票-95', 8, 20, 95)])
            self.assertEqual(first['state'], '办结')
            self.assertEqual(first['pending'], [])
            self.assertEqual(first['booked_total'], 35)
            self.assertEqual(first['bookings'], [
                {'booking': '轮-甲乙丙/入账1', 'scope': '组', 'tickets': ['票-110', '票-120'],
                 'boxes': ['箱甲', '箱乙'], 'grams': 30},
                {'booking': '轮-甲乙丙/入账2', 'scope': '箱', 'tickets': ['票-95'],
                 'boxes': ['箱丙'], 'grams': 5}])
            # 基准 100 与 120 的相邻两代试一张 110 克交界票：±10 皆可能，按组也无净额可入。
            second = apply('结-轮2', 'settle', '轮-交界', ts(9, 2),
                           tickets=[ticket('票-交界', 8, 40, 110)])
            self.assertEqual((second['state'], second['pending'], second['booked_total']),
                             ('在办', ['票-交界'], 0))
            clash = apply('结-轮重', 'settle', '轮-重', ts(9, 3), ok=False,
                          tickets=[ticket('票-重1', 9, 0, 70), ticket('票-重2', 9, 0, 80)])
            self.assertEqual(clash['reason'], '整轮无相容归属')
            nowhere = apply('结-轮无', 'settle', '轮-无', ts(9, 4), ok=False,
                            tickets=[ticket('票-无着', 9, 1, 50)])
            self.assertEqual(nowhere['reason'], '票无封存候选箱：票-无着')
            again = apply('结-轮票', 'settle', '轮-票', ts(9, 5), ok=False,
                          tickets=[ticket('票-110', 8, 10, 110)])
            self.assertEqual(again['reason'], '复秤票已入他轮结算：票-110')
            reused = apply('结-轮箱', 'settle', '轮-箱', ts(9, 6), ok=False,
                           tickets=[ticket('票-新', 8, 10, 111)])
            self.assertEqual(reused['reason'], '候选箱已入他轮结算：箱甲、箱乙')
            # 当班确认到组：丙按箱 +5，甲乙按组 +30，单箱归属未定。
            account = report(store)['差额账']
            self.assertEqual(account['按箱'], {'箱丙': 5})
            self.assertEqual(account['按组'],
                             [{'round': '轮-甲乙丙', 'boxes': ['箱甲', '箱乙'], 'grams': 30}])
            self.assertEqual(account['生效合计'], 35)
            self.assertEqual(account['待核票'], [{'round': '轮-交界', 'ticket': '票-交界'}])
            # 下一班提交留存的磅单凭证，确认 110 克那张属于甲。
            proof_event = {'id': '证-110归甲', 'kind': 'settle_proof', 'object': '轮-甲乙丙',
                           'expect': versions['轮-甲乙丙'], 'at': ts(9, 10),
                           'data': {'ticket': '票-110', 'container': '箱甲', 'evidence': '留存磅单-110'}}
            proof = store.apply(proof_event)
            self.assertTrue(proof['ok'], proof)
            versions['轮-甲乙丙'] = proof['version']
            self.assertEqual(proof['cleared'], ['轮-甲乙丙/入账1'])
            self.assertEqual(proof['kept'], ['轮-甲乙丙/入账2'])
            self.assertEqual(proof['created'], [
                {'booking': '轮-甲乙丙/入账3', 'scope': '箱', 'tickets': ['票-110'],
                 'boxes': ['箱甲'], 'grams': 10},
                {'booking': '轮-甲乙丙/入账4', 'scope': '箱', 'tickets': ['票-120'],
                 'boxes': ['箱乙'], 'grams': 20}])
            self.assertEqual((proof['booked_total'], proof['pending'], proof['state']), (35, [], '办结'))
            # 另一份申请试图把 120 克票也指给甲：退回，已生效差额照旧。
            rejected = store.apply({'id': '证-120归甲', 'kind': 'settle_proof', 'object': '轮-甲乙丙',
                                    'expect': versions['轮-甲乙丙'], 'at': ts(9, 15),
                                    'data': {'ticket': '票-120', 'container': '箱甲',
                                             'evidence': '另一份申请'}})
            self.assertFalse(rejected['ok'])
            self.assertEqual(rejected['reason'], '补证与已生效入账冲突')
        with Store(self.path) as reopened:
            # 重复提交成功的补证拿回原回执。
            self.assertEqual(reopened.apply(proof_event), proof)
            # 原有单笔称重与封存更正仍按原入口办理。
            late = reopened.apply({'id': '称甲迟', 'kind': 'weigh', 'object': '称甲迟', 'expect': 0,
                                   'at': ts(9, 30),
                                   'data': {'category': '纸类', 'container': '箱甲',
                                            'container_generation': 1, 'measured_at': ts(8, 9),
                                            'grams': 105, 'correction': '更甲',
                                            'reason': '复核旧箱原始称重条', 'responsible': '值班乙',
                                            'evidence': '称重条-甲迟'}})
            self.assertEqual((late['state'], late['delta']), ('封存迟到', 5))
            data = report(reopened)
            account = data['差额账']
            self.assertEqual(account['按箱'], {'箱甲': 10, '箱乙': 20, '箱丙': 5})
            self.assertEqual(account['按组'], [])
            self.assertEqual(account['生效合计'], 35)
            self.assertEqual(account['待核票'], [{'round': '轮-交界', 'ticket': '票-交界'}])
            bookings = index(data['差额入账'])
            # 组款拆到单箱时已结清，原入账依据保留，不重复增加 30 克。
            self.assertEqual(bookings['轮-甲乙丙/入账1']['state'], '结清')
            self.assertEqual(bookings['轮-甲乙丙/入账1']['grams'], 30)
            self.assertEqual(bookings['轮-甲乙丙/入账1']['cleared_by'], '证-110归甲')
            self.assertEqual({box for item in data['差额入账'] for box in item['boxes']},
                             {'箱甲', '箱乙', '箱丙'})
            rounds = index(data['结算轮'])
            self.assertEqual(rounds['轮-甲乙丙']['state'], '办结')
            self.assertEqual(rounds['轮-甲乙丙']['tickets'][0]['candidates'], ['箱甲'])
            self.assertEqual(rounds['轮-交界']['state'], '在办')
            # 原封存凭证及 98 克实物明细继续可查，复秤差额只进差额账。
            boxes = index(data['容器'])
            self.assertEqual((boxes['箱乙']['sealed']['grams'],
                              boxes['箱乙']['sealed']['ledger_grams']), (100, 98))
            self.assertEqual(boxes['箱乙']['manifest'][0]['grams'], 98)
            self.assertEqual(boxes['箱乙']['grams'], 98)
            settled = {'结-轮1', '结-轮2', '证-110归甲', '证-120归甲'}
            self.assertFalse({row['event'] for row in data['实物分录']} & settled)
            corrections = data['封存更正']
            self.assertEqual(len(corrections), 1)
            self.assertEqual((corrections[0]['container'], corrections[0]['delta'],
                              corrections[0]['baseline']), ('箱甲', 5, 100))
            self.assertConserved(data)
            self.assertTrue(reopened.audit()['ok'])

    def test_demo_help_and_replay_detects_projection_difference(self):
        for domain in ('intake', 'convey', 'station', 'demo', 'report', 'audit'):
            self.assertIn('SQLite 数据库路径', cli(domain, '--help'))
        demo = json.loads(cli('demo', '--db', self.path))
        self.assertEqual(len(demo['演示']), 3)
        self.assertTrue(demo['演示'][1]['恢复验证'][0]['rollback'])
        self.assertTrue(json.loads(cli('audit', '--db', self.path))['ok'])
        with Store(self.path) as store:
            store.db.execute("UPDATE holdings SET liters=liters+1 WHERE id='换箱-仓份丙'")
            self.assertEqual(store.audit()['mismatches'], ['holdings'])


if __name__ == '__main__':
    unittest.main()
