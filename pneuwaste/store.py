"""序列化事件、版本检查和 SQLite 事务。"""
import hashlib
import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

RULE = 1
TABLES = ('events', 'objects', 'holdings', 'movements', 'locks', 'reservations',
          'assessment_targets', 'assessment_steps')


def encode(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False)


class Reject(Exception):
    """可持久化的业务拒绝。"""


class Conflict(ValueError):
    """同一事件身份提交了不同内容。"""


def require(condition, message):
    if not condition:
        raise Reject(message)


def integer(value, name, minimum=0):
    require(type(value) is int and minimum <= value <= 2**53 - 1, f'{name}须为有效整数')
    return value


def text(value, name):
    require(isinstance(value, str) and value.strip() and value == value.strip(), f'{name}须为非空文本')
    return value


def instant(value):
    try:
        parsed = datetime.fromisoformat(value)
        if parsed.tzinfo is None:
            raise ValueError
        return parsed.astimezone(timezone.utc)
    except (ValueError, TypeError, OverflowError) as exc:
        raise Reject('时刻须包含时区') from exc


class Store:
    def __init__(self, path):
        self.db = sqlite3.connect(path, timeout=10, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.execute('PRAGMA foreign_keys=ON')
        try:
            with self.transaction(write=True):
                version = self.db.execute('PRAGMA user_version').fetchone()[0]
                if version > 1:
                    raise ValueError('数据库版本过新')
                if version == 0:
                    sql = Path(__file__).with_name('migrations').joinpath('001.sql').read_text(encoding='utf-8')
                    statement = ''
                    for line in sql.splitlines(keepends=True):
                        statement += line
                        if sqlite3.complete_statement(statement):
                            self.db.execute(statement)
                            statement = ''
                    self.db.execute('PRAGMA user_version=1')
        except BaseException:
            self.db.close()
            raise

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.db.close()

    @contextmanager
    def transaction(self, write=False):
        self.db.execute('BEGIN IMMEDIATE' if write else 'BEGIN')
        try:
            yield
            self.db.commit()
        except BaseException:
            self.db.rollback()
            raise

    def apply(self, event, *, fault=None):
        from . import intake, convey, station

        if not isinstance(event, dict):
            raise ValueError('事件须为 JSON 对象')
        body = encode(event)
        digest = hashlib.sha256(body.encode('utf-8')).hexdigest()
        event_id = text(event.get('id'), '事件 ID')
        kind = text(event.get('kind'), '事件类型')
        object_id = text(event.get('object'), '对象 ID')
        generation = integer(event.get('generation', 1), '代次', 1)
        instant(event.get('at'))
        with self.transaction(write=True):
            prior = self.db.execute('SELECT digest,receipt FROM events WHERE id=?', (event_id,)).fetchone()
            if prior:
                if prior['digest'] != digest:
                    raise Conflict(f'事件内容冲突：{event_id}')
                return json.loads(prior['receipt'])
            seq = self.db.execute('SELECT coalesce(max(seq),0)+1 FROM events').fetchone()[0]
            ctx = Operation(self.db, event, fault)
            self.db.execute('SAVEPOINT decision')
            try:
                handler = next((module.HANDLERS[kind] for module in (intake, convey, station)
                                if kind in module.HANDLERS), None)
                require(handler is not None, '未知操作')
                ctx.check_version()
                result = handler(ctx)
            except (Reject, KeyError) as exc:
                self.db.execute('ROLLBACK TO decision')
                result = {'ok': False, 'reason': str(exc) if isinstance(exc, Reject) else f'缺少字段 {exc.args[0]}'}
            self.db.execute('RELEASE decision')
            current = ctx.find(object_id)
            changes = [dict(row) for row in self.db.execute(
                'SELECT id,kind,version FROM objects WHERE evidence=? ORDER BY id', (event_id,))]
            receipt = {'id': event_id, 'kind': kind, 'object': object_id, 'seq': seq,
                       'rule': RULE, 'generation': generation,
                       'version': current['version'] if current else 0, 'changes': changes, 'ok': True, **result}
            self.db.execute('INSERT INTO events VALUES (?,?,?,?,?,?,?,?,?,?)',
                            (seq, event_id, kind, object_id, generation, event['at'], digest, RULE, body, encode(receipt)))
            return receipt

    def snapshot(self):
        with self.transaction():
            return {table: [dict(row) for row in self.db.execute(f'SELECT * FROM {table} ORDER BY rowid')]
                    for table in TABLES}

    def audit(self):
        source = self.snapshot()
        with Store(':memory:') as replay:
            for event in source['events']:
                replay.apply(json.loads(event['payload']))
            actual = replay.snapshot()
        mismatches = [key for key in TABLES if source[key] != actual[key]]
        return {'ok': not mismatches, 'events': len(source['events']), 'mismatches': mismatches}


class Operation:
    def __init__(self, db, event, fault):
        self.db = db
        self.event = event
        self.id = event['id']
        self.key = event['object']
        self.data = event.get('data', {})
        self.generation = event.get('generation', 1)
        self.fault = fault

    def check_version(self):
        require(isinstance(self.data, dict), '操作数据须为对象')
        current = self.find(self.key)
        expected = integer(self.event.get('expect'), '预期版本')
        require(expected == (current['version'] if current else 0), '对象版本过期')
        if current:
            require(self.generation == current.get('generation', 1), '对象代次不匹配')

    def find(self, key):
        row = self.db.execute('SELECT * FROM objects WHERE id=?', (key,)).fetchone()
        if row:
            return {**json.loads(row['data']), 'id': row['id'], 'kind': row['kind'],
                    'version': row['version'], 'evidence': row['evidence']}
        return None

    def get(self, key, kind):
        text(key, '引用对象')
        obj = self.find(key)
        require(obj is not None and obj['kind'] == kind, f'找不到{kind}对象：{key}')
        return obj

    def all(self, kind):
        return [self.find(row[0]) for row in self.db.execute('SELECT id FROM objects WHERE kind=? ORDER BY id', (kind,))]

    def create(self, key, kind, **data):
        text(key, '对象 ID')
        require(key not in ('站端隔离待转位', '人工回收'), '对象编号与系统位置冲突')
        require(self.find(key) is None, f'对象已存在：{key}')
        data.setdefault('generation', self.generation if key == self.key else 1)
        self.db.execute('INSERT INTO objects VALUES (?,?,?,?,?)', (key, kind, 1, encode(data), self.id))

    def update(self, obj, **changes):
        data = {k: v for k, v in obj.items() if k not in ('id', 'kind', 'version', 'evidence')}
        cursor = self.db.execute('UPDATE objects SET version=version+1,data=?,evidence=? WHERE id=? AND version=?',
                                 (encode(data | changes), self.id, obj['id'], obj['version']))
        require(cursor.rowcount == 1, '引用对象版本过期')

    def checkpoint(self, name):
        if self.fault:
            self.fault(name)
