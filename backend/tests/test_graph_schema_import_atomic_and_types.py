"""模板 zip 导入「一个失败全批回滚」，以及校验器的类型 / 整串匹配。

过去每个条目各自 ``insert_schema``（各自提交），所以「合法条目 + 坏条目」或同名两份
会把前面的合法条目留在库里；加密条目（``RuntimeError``）和损坏的 deflate 数据
（``zlib.error``）没被捕获，变成 500。名字正则用 ``.match`` 加 ``$``，``"Person\\n"``
能通过；JSON 类型不对（数字名字、列表类型、字符串实体……）抛 ``TypeError`` /
``AttributeError``，也是 500。
"""
import io
import json
import zipfile

import pytest

from graph.repository import graph_schema_store
from graph.service import graph_schema_service as svc
from shared.errors.api import KbApiError


def _doc(schema_id, name):
    return {'schema_id': schema_id, 'schema_name': name, 'schema_desc': 'd',
            'entities': [{'entity_type': 'Person', 'entity_desc': 'd',
                          'properties': [{'name': 'p', 'type': 'STRING', 'desc': 'd',
                                          'is_primary': True}]}],
            'edges': []}


def _zip(*entries, compression=zipfile.ZIP_STORED):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, 'w', compression=compression) as archive:
        for name, payload in entries:
            archive.writestr(name, payload if isinstance(payload, (bytes, str))
                             else json.dumps(payload, ensure_ascii=False))
    return buffer.getvalue()


@pytest.fixture
def store(monkeypatch):
    calls = {'batches': []}
    monkeypatch.setattr(graph_schema_store, 'is_schema_exist', lambda schema_id, name: False)
    monkeypatch.setattr(graph_schema_store, 'insert_schemas',
                        lambda records, created_by: calls['batches'].append(list(records)))

    def _no_single_insert(**kwargs):
        raise AssertionError('import must insert the whole batch in one transaction')
    monkeypatch.setattr(graph_schema_store, 'insert_schema', _no_single_insert)
    return calls


def test_valid_batch_is_inserted_in_one_call(store):
    result = svc.import_schema('b.zip', _zip(('a.json', _doc('s1', 'one')), ('b.json', _doc('s2', 'two'))),
                               'emp', None)
    assert result['successCount'] == 2
    assert [[r['schema_id'] for r in batch] for batch in store['batches']] == [['s1', 's2']]


@pytest.mark.parametrize('second', [
    {'schema_name': 'bad name!'},                 # 校验失败
    {'schema_id': 's1'},                          # 与包内前一条 id 重复
    {'schema_name': 'one'},                       # 与包内前一条名字重复
])
def test_a_bad_entry_after_a_valid_one_saves_nothing(store, second):
    bad = {**_doc('s2', 'two'), **second}
    with pytest.raises(KbApiError):
        svc.import_schema('b.zip', _zip(('a.json', _doc('s1', 'one')), ('b.json', bad)), 'emp', None)
    assert store['batches'] == []


def test_corrupt_deflate_data_is_an_import_error(store):
    payload = bytearray(_zip(('a.json', _doc('s1', 'one') | {'schema_desc': 'x' * 500}),
                             compression=zipfile.ZIP_DEFLATED))
    start = payload.index(b'a.json') + len('a.json')
    payload[start + 10:start + 30] = b'\xff' * 20     # 破坏压缩数据，保留目录
    with pytest.raises(KbApiError) as error:
        svc.import_schema('b.zip', bytes(payload), 'emp', None)
    assert error.value.key == 'RetCode.graph.schema.import.failed'
    assert store['batches'] == []


def test_encrypted_entry_is_an_import_error(store, monkeypatch):
    def _encrypted(self, name, pwd=None):
        raise RuntimeError('File a.json is encrypted, password required for extraction')
    monkeypatch.setattr(zipfile.ZipFile, 'read', _encrypted)
    with pytest.raises(KbApiError) as error:
        svc.import_schema('b.zip', _zip(('a.json', _doc('s1', 'one'))), 'emp', None)
    assert error.value.key == 'RetCode.graph.schema.import.failed'


@pytest.mark.parametrize('name', ['demo\n', 'demo\r\n'])
def test_schema_name_with_trailing_newline_is_rejected(name):
    with pytest.raises(KbApiError) as error:
        svc.validate_schema_name(name)
    assert error.value.key == 'RetCode.graph.schema.name.invalid.chars'


def test_class_type_and_property_name_with_trailing_newline_are_rejected():
    with pytest.raises(KbApiError):
        svc.validate_class_type('Person\n')
    with pytest.raises(KbApiError):
        svc.validate_property_name('name\n', 'null', 'reserved', 'length', 'chars')


def _entity(**overrides):
    entity = {'entity_type': 'Person', 'entity_desc': 'd',
              'properties': [{'name': 'p', 'type': 'STRING', 'desc': 'd', 'is_primary': True}]}
    entity.update(overrides)
    return entity


@pytest.mark.parametrize('schema', [
    {'schema_name': 5},
    {'schema_desc': ['d']},
    {'entities': 'Person'},
    {'entities': ['Person']},
    {'entities': [_entity(entity_type=5)]},
    {'entities': [_entity(entity_type=['Person'])]},
    {'entities': [_entity(properties='p')]},
    {'entities': [_entity(properties=[{'name': ['p'], 'type': 'STRING', 'desc': 'd', 'is_primary': True}])]},
    {'entities': [_entity(properties=[{'name': 'p', 'type': ['STRING'], 'desc': 'd', 'is_primary': True}])]},
    {'edges': {'edge_type': 'Knows'}},
    {'edges': ['Knows']},
], ids=['int-name', 'list-desc', 'str-entities', 'str-entity', 'int-entity-type', 'list-entity-type',
        'str-properties', 'list-property-name', 'list-property-type', 'dict-edges', 'str-edge'])
def test_wrong_json_types_are_validation_errors_not_server_errors(schema):
    doc = {'schema_name': 'demo', 'schema_desc': 'd', 'entities': [_entity()], 'edges': []}
    doc.update(schema)
    with pytest.raises(KbApiError):
        svc.validate_graph_schema_obj(doc)
