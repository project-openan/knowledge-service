"""同一边类型可在不同实体对之间有不同定义；边定义的 properties 可缺省。

schema 校验与导入引擎允许同一 ``edge_type`` 有多个定义（例如 Product→Part 与
Product→Function 两个 ``Contain``）。GraphChecker 与专业抽取算子过去只按
``edge_type`` 建索引，后一个定义覆盖前一个：合法的 Product→Part 边
``{quantity: 4}`` 被改写成 ``{context: ''}``，``check_edge_data`` 也拒绝它。
没有 ``properties`` 的边定义（API 存为 ``None``）则让算子与 GraphChecker 抛
``TypeError``。
"""
import importlib.util
from pathlib import Path

import pytest

from graph.service.graph_extract_api import normalize_operator_schema
from ingestion.client.graph_checker import GraphChecker

OPERATOR = Path(__file__).resolve().parents[2] / 'deploy/operators/professional-graph-extract/graph_extract.py'


def _prop(name, type_='STRING', primary=False):
    return {'name': name, 'type': type_, 'is_primary': primary, 'is_embedding': False,
            'is_index': False, 'desc': name}


def _entity(entity_type):
    return {'entity_type': entity_type, 'entity_desc': entity_type, 'properties': [_prop('name', primary=True)]}


SCHEMA = {
    'entities': [_entity('Product'), _entity('Part'), _entity('Function')],
    'edges': [
        {'edge_type': 'Contain', 'edge_desc': 'product has parts', 'direction': 'one-way',
         'source_entity': 'Product', 'target_entity': 'Part', 'properties': [_prop('quantity', 'INTEGER')]},
        {'edge_type': 'Contain', 'edge_desc': 'product offers functions', 'direction': 'one-way',
         'source_entity': 'Product', 'target_entity': 'Function', 'properties': [_prop('context')]},
        {'edge_type': 'Mention', 'edge_desc': 'no properties', 'direction': 'one-way',
         'source_entity': 'Part', 'target_entity': 'Function', 'properties': None},
    ],
}


def _edge(edge_type, source_id, target_id, properties):
    return {'edge_type': edge_type, 'edge_id': f'{edge_type}_1', 'source_id': source_id,
            'target_id': target_id, 'properties': properties}


def test_checker_picks_the_definition_of_the_edge_endpoints():
    checker = GraphChecker(SCHEMA)
    assert checker.find_edge_definition('Contain', 'Product', 'Part')['edge_desc'] == 'product has parts'
    assert checker.find_edge_definition('Contain', 'Product', 'Function')['edge_desc'] == 'product offers functions'
    # 端点未知且类型有多个定义：不猜
    assert checker.find_edge_definition('Contain') is None
    # 只有一个定义时按类型回退
    assert checker.find_edge_definition('Mention')['edge_desc'] == 'no properties'


@pytest.mark.parametrize('edge', [
    _edge('Contain', 'Product_1', 'Part_1', {'quantity': 4}),
    _edge('Contain', 'Product_1', 'Function_1', {'context': 'x'}),
    _edge('Mention', 'Part_1', 'Function_1', {}),
])
def test_check_edge_data_accepts_each_valid_edge(edge):
    assert GraphChecker(SCHEMA).check_edge_data(edge) == (True, None)


def test_check_edge_data_rejects_properties_of_the_other_definition():
    ok, error = GraphChecker(SCHEMA).check_edge_data(_edge('Contain', 'Product_1', 'Part_1', {'context': 'x'}))
    assert ok is False
    assert 'quantity' in error


def test_entity_type_of_keeps_underscores_in_the_type():
    assert GraphChecker.entity_type_of('Network_Element_12') == 'Network_Element'
    assert GraphChecker.entity_type_of('noid') is None
    assert GraphChecker.entity_type_of(None) is None


def test_normalize_operator_schema_fills_missing_edge_properties():
    normalized = normalize_operator_schema(SCHEMA)
    assert normalized['edges'][2]['properties'] == []
    assert SCHEMA['edges'][2]['properties'] is None  # 深拷贝，不改调用方对象


def _operator():
    spec = importlib.util.spec_from_file_location('professional_graph_extract', OPERATOR)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    class _Operator(module.LGraphOperator):
        def operate(self):
            return None

    operator = _Operator({}, SCHEMA, '.', {})
    operator._init_counter_primary_map()
    operator._get_edge_direction()
    operator._get_schema()
    return module, operator


def test_operator_parses_an_edge_definition_without_properties():
    module, _ = _operator()
    parser = module.SchemaParser(SCHEMA)
    parser.parse_edges()
    assert [edge.edge_type for edge in parser.result['edges']] == ['Contain', 'Contain', 'Mention']


def test_operator_keeps_the_properties_of_each_contain_definition():
    _, operator = _operator()
    edges = operator.valid_edges_schema([
        _edge('Contain', 'Product_1', 'Part_1', {'quantity': 4}),
        _edge('Contain', 'Product_1', 'Function_1', {'context': 'x'}),
    ], 0)
    assert [edge['properties'] for edge in edges] == [{'quantity': 4}, {'context': 'x'}]
