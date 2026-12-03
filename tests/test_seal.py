"""封仓确认、按真实余额逐项交回设备与站端额度的离线回归。"""
import tempfile
import unittest
from pathlib import Path

from pneuwaste.report import report
from pneuwaste.store import Store


def ev(id, kind, obj, expect=0, at=None, **data):
    return {'id': id, 'kind': kind, 'object': obj, 'expect': expect,
            'at': at or '2026-04-12T08:00:00+08:00', 'data': data}


class SealHandoverTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / 'seal.sqlite'

    def apply(self, store, event):
        receipt = store.apply(event)
        self.assertTrue(receipt['ok'], f"{event['id']} 被拒：{receipt.get('reason')}")
        return receipt

    def version(self, store, key):
        row = store.db.execute('SELECT version FROM objects WHERE id=?', (key,)).fetchone()
        return row[0] if row else 0

    def locks(self, store):
        return {row['resource']: row['cycle'] for row in store.snapshot()['locks']}

    def obj(self, store, key):
        return next(item for item in report(store)['对象'] if item['id'] == key)

    def state_of(self, store, key):
        return self.obj(store, key)['state']

    def reservations(self, store):
        return {row['cycle']: row['liters'] for row in store.snapshot()['reservations']}

    def build(self, store, *, groups=('GP', 'GQ', 'GR'), capacity=100, deposit=(60, 6),
              branch=False, extra_d=False):
        gp, gq, gr = groups
        setup = [
            ev('设施-分离', 'separator', '分离器', name='青苇模拟站'),
            ev('设施-压实', 'press', '压实机', separator='分离器'),
            ev('设施-隔离', 'stage', '隔离位', separator='分离器', mode='隔离', capacity=20),
            ev('暂存甲', 'stage', '暂存甲', separator='分离器', mode='正常',
               category='纸类', capacity=capacity),
            ev('箱1', 'container', '箱1', category='纸类', capacity=100),
            ev('仓', 'bunker', '仓', category='纸类', capacity=100),
            ev('口', 'port', '口', bunker='仓', opening='投料到位'),
            ev('P', 'segment', 'P', origin='仓', target='节点1', group=gp,
               expected='开启', actual='开启'),
            ev('Q', 'segment', 'Q', origin='节点1', target='节点2', group=gq,
               expected='开启', actual='开启'),
            ev('R', 'segment', 'R', origin='节点2', target='分离器', group=gr,
               expected='开启', actual='开启'),
            ev('风机甲', 'fan', '风机甲', state='就绪'),
            ev('投料', 'deposit', '批', port='口', category='纸类', output='仓份',
               grams=deposit[0], liters=deposit[1]),
        ]
        if extra_d:
            setup.append(ev('D', 'segment', 'D', origin='节点1', target='分离器', group='GD',
                            expected='开启', actual='开启'))
        if branch:
            setup += [
                ev('S1', 'segment', 'S1', origin='仓', target='乙节点', group='GS1',
                   expected='开启', actual='开启'),
                ev('S2', 'segment', 'S2', origin='乙节点', target='分离器', group='GS2',
                   expected='开启', actual='开启'),
                ev('风机乙', 'fan', '风机乙', state='就绪'),
            ]
        for item in setup:
            self.apply(store, item)

    def open_release_door(self, store):
        self.apply(store, ev('开仓', 'door', '口', self.version(store, '口'), opening='释放到位'))

    def start_jia(self, store, reserve=10):
        return self.apply(store, ev('甲-start', 'start', '周期甲', self.version(store, '周期甲'),
                                    bunker='仓', path=['P', 'Q', 'R'], stage='暂存甲',
                                    fan='风机甲', crew='甲组', reserve=reserve))

    def assert_conserved(self, store, grams):
        data = report(store)
        self.assertEqual(sum(p['grams'] for b in data['批次'] for p in b['positions']), grams)
        self.assertTrue(store.audit()['ok'])

    def test_independent_groups_release_by_real_balance_and_block_new_release(self):
        with Store(self.path) as store:
            self.build(store, extra_d=True, deposit=(100, 10))
            self.open_release_door(store)
            self.start_jia(store)
            # 60 克全部离仓进入 P，再实测 40 克到 Q，P 仍留 20 克
            self.apply(store, ev('甲-release', 'release', '周期甲', self.version(store, '周期甲'),
                                 evidence='离仓实测', share='仓份', output='P份', batch='批',
                                 grams=60, source_liters=6, liters=6))
            first_move = self.apply(store, ev('甲-move-q1', 'move', '周期甲',
                                              self.version(store, '周期甲'), evidence='过段实测',
                                              share='P份', output='Q份', batch='批',
                                              grams=40, source_liters=4, liters=4, target='Q'))
            # 未封仓的周期保持原占用方式
            self.assertIsNone(first_move['交回'])
            self.assertIn('管段/R', self.locks(store))
            # 封仓：R 从未留料，先交回；P、Q 仍有实物
            sealed = self.apply(store, ev('甲-seal', 'seal', '周期甲',
                                          self.version(store, '周期甲'), evidence='封仓回执'))
            self.assertEqual(sealed['留料管段'], ['P', 'Q'])
            self.assertEqual(set(sealed['交回设备']), {'管段/R', '互斥组/GR'})
            self.assertEqual(set(sealed['仍占用']),
                             {'管段/P', '互斥组/GP', '管段/Q', '互斥组/GQ'})
            self.assertFalse(sealed['预留已结清'])
            # 另一趟经 P 的合格申请被设备占用挡住
            blocked = store.apply(ev('乙-start-blocked', 'start', '周期乙', 0,
                                     bunker='仓', path=['P', 'D'], stage='暂存甲',
                                     fan='风机甲', crew='乙组', reserve=5))
            self.assertFalse(blocked['ok'])
            self.assertIn('互斥设备', blocked['reason'])
            self.assertNotIn('周期乙', self.locks(store).values())
            # 剩余 20 克实测移到 Q 后，P 按真实余额交回
            moved = self.apply(store, ev('甲-move-q2', 'move', '周期甲',
                                         self.version(store, '周期甲'), evidence='过段实测',
                                         share='P份', output='Q份2', batch='批',
                                         grams=20, source_liters=2, liters=2, target='Q'))
            self.assertEqual(set(moved['交回']['交回设备']), {'管段/P', '互斥组/GP'})
            self.assertEqual(moved['交回']['留料管段'], ['Q'])
            # 经 P 且不经 Q、R 的申请按原有 start 开趟
            self.apply(store, ev('乙-start', 'start', '周期乙', 0,
                                 bunker='仓', path=['P', 'D'], stage='暂存甲',
                                 fan='风机甲', crew='乙组', reserve=5))
            yi_locks = {r for r, c in self.locks(store).items() if c == '周期乙'}
            self.assertEqual(yi_locks, {'管段/P', '互斥组/GP', '管段/D', '互斥组/GD'})
            # 甲继续送站：Q 的两份份额依次到 R 再入站
            self.apply(store, ev('甲-move-r1', 'move', '周期甲', self.version(store, '周期甲'),
                                 evidence='过段实测', share='Q份', output='R份', batch='批',
                                 grams=40, source_liters=4, liters=4, target='R'))
            self.apply(store, ev('甲-move-r2', 'move', '周期甲', self.version(store, '周期甲'),
                                 evidence='过段实测', share='Q份2', output='R份2', batch='批',
                                 grams=20, source_liters=2, liters=2, target='R'))
            arrive1 = self.apply(store, ev('甲-arrive1', 'arrive', '周期甲',
                                           self.version(store, '周期甲'), evidence='到达实测',
                                           share='R份', output='站份1', batch='批',
                                           grams=40, source_liters=4, liters=4,
                                           separator='分离器', category='纸类',
                                           receipt='接收单1'))
            self.assertFalse(arrive1['交回']['预留已结清'])
            arrive2 = self.apply(store, ev('甲-arrive2', 'arrive', '周期甲',
                                           self.version(store, '周期甲'), evidence='到达实测',
                                           share='R份2', output='站份2', batch='批',
                                           grams=20, source_liters=2, liters=2,
                                           separator='分离器', category='纸类',
                                           receipt='接收单2'))
            self.assertTrue(arrive2['交回']['预留已结清'])
            self.assertEqual({c for c in self.locks(store).values() if c == '周期甲'}, set())
            # 封仓后新的实测离仓单退回，仓内 40 克份额余额不变
            positions_before = report(store)['批次'][0]['positions']
            rejected = store.apply(ev('甲-release-again', 'release', '周期甲',
                                      self.version(store, '周期甲'), evidence='离仓实测',
                                      share='仓份', output='新离仓份', batch='批',
                                      grams=1, source_liters=1, liters=1))
            self.assertFalse(rejected['ok'])
            self.assertIn('封仓', rejected['reason'])
            self.assertEqual(report(store)['批次'][0]['positions'], positions_before)
            # 甲结案前后都不能动乙的锁
            before_finish = self.locks(store)
            self.apply(store, ev('甲-finish', 'finish', '周期甲',
                                 self.version(store, '周期甲')))
            self.assertEqual(self.locks(store), before_finish)
            # 仓内没送走的实物留在原账，可由另一趟正常取走
            totals = {}
            for p in report(store)['批次'][0]['positions']:
                totals[p['place']] = totals.get(p['place'], 0) + p['grams']
            self.assertEqual(totals, {'仓': 40, '暂存甲': 60})
            self.assert_conserved(store, 100)

    def test_shared_group_itemwise_handover_with_diagnostic_receipt(self):
        with Store(self.path) as store:
            # P 与 R 共用互斥组 G-PR，Q 独立
            self.build(store, groups=('G-PR', 'GQ', 'G-PR'), branch=True)
            self.open_release_door(store)
            self.start_jia(store)
            self.apply(store, ev('甲-release', 'release', '周期甲', self.version(store, '周期甲'),
                                 evidence='离仓实测', share='仓份', output='P份', batch='批',
                                 grams=60, source_liters=6, liters=6))
            self.apply(store, ev('甲-move-q', 'move', '周期甲', self.version(store, '周期甲'),
                                 evidence='过段实测', share='P份', output='Q份', batch='批',
                                 grams=60, source_liters=6, liters=6, target='Q'))
            self.apply(store, ev('甲-move-r', 'move', '周期甲', self.version(store, '周期甲'),
                                 evidence='过段实测', share='Q份', output='R份', batch='批',
                                 grams=60, source_liters=6, liters=6, target='R'))
            # 全部余料已在 R 时封仓：Q 逐项交出，共用组随 R 保留
            sealed = self.apply(store, ev('甲-seal', 'seal', '周期甲',
                                          self.version(store, '周期甲'), evidence='封仓回执'))
            self.assertEqual(sealed['留料管段'], ['R'])
            self.assertEqual(set(sealed['交回设备']), {'管段/P', '管段/Q', '互斥组/GQ'})
            self.assertEqual(set(sealed['仍占用']), {'管段/R', '互斥组/G-PR'})
            # 乙走独立支路，全程不碰 G-PR，当班即可启程
            yi = self.apply(store, ev('乙-start', 'start', '周期乙', 0,
                                      bunker='仓', path=['S1', 'S2'], stage='暂存甲',
                                      fan='风机乙', crew='乙组', reserve=5))
            self.assertTrue(yi['ok'])
            self.assertEqual({r for r, c in self.locks(store).items() if c == '周期乙'},
                             {'管段/S1', '互斥组/GS1', '管段/S2', '互斥组/GS2'})
            self.assertEqual({r for r, c in self.locks(store).items() if c == '周期甲'},
                             {'管段/R', '互斥组/G-PR'})
            # 共用组仍占用的实际效果：想用 P 的新申请被 G-PR 挡住
            blocked = store.apply(ev('丙-start', 'start', '周期丙', 0,
                                     bunker='仓', path=['P', 'Q', 'R'], stage='暂存甲',
                                     fan='风机乙', crew='丙组', reserve=1))
            self.assertFalse(blocked['ok'])
            self.assertIn('互斥组/G-PR', blocked['reason'])
            self.assert_conserved(store, 60)

    def run_paused_with_yi_on_p(self, store):
        self.build(store, extra_d=True)
        self.open_release_door(store)
        self.start_jia(store)
        self.apply(store, ev('甲-release', 'release', '周期甲', self.version(store, '周期甲'),
                             evidence='离仓实测', share='仓份', output='P份', batch='批',
                             grams=60, source_liters=6, liters=6))
        # 全部实物越过 P 后封仓，再在 Q 报堵塞
        self.apply(store, ev('甲-move-q', 'move', '周期甲', self.version(store, '周期甲'),
                             evidence='过段实测', share='P份', output='Q份', batch='批',
                             grams=60, source_liters=6, liters=6, target='Q'))
        self.apply(store, ev('甲-seal', 'seal', '周期甲',
                             self.version(store, '周期甲'), evidence='封仓回执'))
        self.apply(store, ev('甲-interrupt', 'interrupt', '周期甲',
                             self.version(store, '周期甲'), reason='堵塞',
                             segment='Q', evidence='堵塞读数'))
        self.assertEqual(self.state_of(store, '周期甲'), '暂停')
        # 中断已按留料位置交回 P
        self.apply(store, ev('乙-start', 'start', '周期乙', 0,
                             bunker='仓', path=['P', 'D'], stage='暂存甲',
                             fan='风机甲', crew='乙组', reserve=5))
        self.assertEqual(self.locks(store)['管段/P'], '周期乙')

    def test_resume_keeps_yi_locks_and_reopens_after_fault(self):
        with Store(self.path) as store:
            self.run_paused_with_yi_on_p(store)
            resume = ev('甲-resume', 'resume', '周期甲', self.version(store, '周期甲'),
                        evidence='续送实测', share='Q份', output='R份', batch='批',
                        grams=60, source_liters=6, liters=6, target='R', crew='接班组')
            # 续送从实际留料位置 Q 往后走，不夺回乙手里的 P/GP
            receipt = self.apply(store, resume)
            self.assertEqual(self.state_of(store, '周期甲'), '运行')
            self.assertEqual(self.obj(store, '周期甲')['resume_from'], 'Q')
            self.assertEqual(self.locks(store)['管段/P'], '周期乙')
            self.assertEqual(self.locks(store)['互斥组/GP'], '周期乙')
            self.assertEqual({r for r, c in self.locks(store).items() if c == '周期甲'},
                             {'管段/R', '互斥组/GR'})
            self.apply(store, ev('甲-arrive', 'arrive', '周期甲',
                                 self.version(store, '周期甲'), evidence='到达实测',
                                 share='R份', output='站份', batch='批',
                                 grams=60, source_liters=6, liters=6,
                                 separator='分离器', category='纸类', receipt='接收单'))
            self.apply(store, ev('甲-finish', 'finish', '周期甲',
                                 self.version(store, '周期甲')))
            # 甲结案后乙的占用原样保留，两趟份额身份互不串账
            self.assertEqual(self.locks(store)['管段/P'], '周期乙')
            positions = {p['place']: p['grams'] for p in report(store)['批次'][0]['positions']}
            self.assertEqual(positions, {'暂存甲': 60})
            self.assertTrue(store.audit()['ok'])

        # 临时库模拟续送实物分录前中断，重开后余额与乙的占用不变，可重试
        fault_path = self.path.with_name('fault.sqlite')
        with Store(fault_path) as store:
            self.run_paused_with_yi_on_p(store)
            resume = ev('甲-resume', 'resume', '周期甲', self.version(store, '周期甲'),
                        evidence='续送实测', share='Q份', output='R份', batch='批',
                        grams=60, source_liters=6, liters=6, target='R', crew='接班组')
            before = store.snapshot()

            def fault(checkpoint):
                if checkpoint == '续送登记后、实物分录前':
                    raise RuntimeError('模拟提交中断')

            with self.assertRaisesRegex(RuntimeError, '模拟提交中断'):
                store.apply(resume, fault=fault)
            self.assertEqual(store.snapshot(), before)
        with Store(fault_path) as reopened:
            self.assertEqual(reopened.snapshot(), before)
            self.assertEqual(self.state_of(reopened, '周期甲'), '暂停')
            self.assertEqual(self.locks(reopened)['管段/P'], '周期乙')
            held = {p['place']: (p['id'], p['grams'])
                    for p in report(reopened)['批次'][0]['positions'] if p['grams']}
            self.assertEqual(held, {'Q': ('Q份', 60)})
            self.assertTrue(reopened.apply(resume)['ok'])
            self.assertTrue(reopened.audit()['ok'])

    def test_station_quota_settles_independently_and_arrival_is_idempotent(self):
        with Store(self.path) as store:
            # 暂存位容量 20，甲预留 12；乙的设备支路与甲互不冲突
            self.build(store, capacity=20, deposit=(80, 12), branch=True)
            self.open_release_door(store)
            self.start_jia(store, reserve=12)
            self.apply(store, ev('甲-release', 'release', '周期甲', self.version(store, '周期甲'),
                                 evidence='离仓实测', share='仓份', output='P份', batch='批',
                                 grams=80, source_liters=12, liters=12))
            for seq, (share, grams, liters) in enumerate(
                    (('P份', 60, 9), ('P份', 20, 3)), start=1):
                self.apply(store, ev(f'甲-move-q{seq}', 'move', '周期甲',
                                     self.version(store, '周期甲'), evidence='过段实测',
                                     share=share, output=f'Q份{seq}', batch='批',
                                     grams=grams, source_liters=liters, liters=liters, target='Q'))
            self.apply(store, ev('甲-move-r1', 'move', '周期甲', self.version(store, '周期甲'),
                                 evidence='过段实测', share='Q份1', output='R份1', batch='批',
                                 grams=60, source_liters=9, liters=9, target='R'))
            self.apply(store, ev('甲-move-r2', 'move', '周期甲', self.version(store, '周期甲'),
                                 evidence='过段实测', share='Q份2', output='R份2', batch='批',
                                 grams=20, source_liters=3, liters=3, target='R'))
            self.apply(store, ev('甲-seal', 'seal', '周期甲',
                                 self.version(store, '周期甲'), evidence='封仓回执'))
            # 第一笔 6 升入位，末段还有实物，甲仍占 6 升预留
            first = self.apply(store, ev('甲-arrive1', 'arrive', '周期甲',
                                         self.version(store, '周期甲'), evidence='到达实测',
                                         share='R份1', output='站份1', batch='批',
                                         grams=60, source_liters=9, liters=6,
                                         separator='分离器', category='纸类', receipt='接收单1'))
            self.assertTrue(first['accepted_normal'])
            self.assertFalse(first['交回']['预留已结清'])
            self.assertEqual(self.reservations(store), {'周期甲': 6})
            stage = next(s for s in report(store)['暂存位'] if s['id'] == '暂存甲')
            self.assertEqual((stage['occupied'], stage['allowance']), (6, 8))
            # 设备互不冲突的 10 升申请仍被站端拒绝
            blocked = store.apply(ev('乙-start-blocked', 'start', '周期乙', 0,
                                     bunker='仓', path=['S1', 'S2'], stage='暂存甲',
                                     fan='风机乙', crew='乙组', reserve=10))
            self.assertFalse(blocked['ok'])
            self.assertIn('站端可预留', blocked['reason'])
            self.assertNotIn('周期乙', self.reservations(store))
            # 第二笔 2 升入位后管内走空，未用的 4 升收回，乙无须等甲 finish 即可开趟
            second = self.apply(store, ev('甲-arrive2', 'arrive', '周期甲',
                                          self.version(store, '周期甲'), evidence='到达实测',
                                          share='R份2', output='站份2', batch='批',
                                          grams=20, source_liters=3, liters=2,
                                          separator='分离器', category='纸类', receipt='接收单2'))
            self.assertTrue(second['交回']['预留已结清'])
            self.assertEqual(self.state_of(store, '周期甲'), '运行')
            self.apply(store, ev('乙-start', 'start', '周期乙', 0,
                                 bunker='仓', path=['S1', 'S2'], stage='暂存甲',
                                 fan='风机乙', crew='乙组', reserve=10))
            self.assertEqual(self.reservations(store), {'周期乙': 10})
            stage = next(s for s in report(store)['暂存位'] if s['id'] == '暂存甲')
            self.assertEqual(stage['occupied'], 8)
            # 重复提交第二笔到达：回执幂等，不再入账、不再释放额度、不影响乙
            before = store.snapshot()
            repeat_event = ev('甲-arrive2', 'arrive', '周期甲',
                              self.version(store, '周期甲') - 1, evidence='到达实测',
                              share='R份2', output='站份2', batch='批',
                              grams=20, source_liters=3, liters=2,
                              separator='分离器', category='纸类', receipt='接收单2')
            repeat = store.apply(repeat_event)
            self.assertEqual(repeat, second)
            self.assertEqual(store.snapshot(), before)
            self.assertEqual(self.reservations(store), {'周期乙': 10})
            self.assertTrue(store.audit()['ok'])


if __name__ == '__main__':
    unittest.main()
