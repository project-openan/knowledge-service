"""Exercise a fresh service installation through its HTTP API.

图谱部分依赖 ``deploy/docker-compose.ci.yml`` 里的确定性 mock 模型网关；
CI 用叠加层启动，生产 Compose 不需要它。
"""

import json
import os
import secrets
import time

import requests

BASE = 'http://localhost:8091/api/knowledge-service/v1'

#: 抽图是异步任务；mock 网关毫秒级返回，给足导入与向量化时间即可。
GRAPH_TIMEOUT_SECONDS = 120


def request(session, method, path, status, **kwargs):
    url = f'{BASE}{path}'
    if 'timeout' not in kwargs:
        kwargs['timeout'] = 20
    response = session.request(method, url, **kwargs)
    if response.status_code != status:
        raise RuntimeError(f'{method} {path}: expected {status}, got '
                           f'{response.status_code}: {response.text[:500]}')
    return response


def submit_graph_extraction(session, name, operator_id, **overrides):
    """multipart：``file`` + ``data``（JSON 字符串）。"""
    payload = {
        'name': name,
        'description': 'compose smoke test',
        'props': {'embeddingModel': overrides.pop('embedding_model')},
        'operatorId': operator_id,
        'coverFlag': True,
        'kwargs': {'llm': 'deepseek-chat', 'chunkSize': 512, 'overlap': 128,
                   'extractionProfile': 'general'},
    }
    payload.update(overrides)
    files = {'file': ('acceptance.md',
                      '# Acceptance\n\nAlice works at Acme.\n'.encode(),
                      'text/markdown')}
    return request(session, 'POST', '/graph-extractions', 202,
                   files=files, data={'data': json.dumps(payload)})


def wait_for_graph(session, kbase_id):
    deadline = time.monotonic() + GRAPH_TIMEOUT_SECONDS
    last = None
    while time.monotonic() < deadline:
        row = request(session, 'GET', f'/knowledge-bases/{kbase_id}', 200).json()
        last = row
        if row.get('status') not in (0, 1, 2, 3, 4):
            return row
        time.sleep(1)
    raise RuntimeError(f'graph extraction did not finish in '
                       f'{GRAPH_TIMEOUT_SECONDS}s: {last}')


def main():
    with requests.Session() as session:
        session.headers['Origin'] = 'http://localhost:8091'
        assert request(session, 'GET', '/health', 200).text == 'ok'

        initial_password = os.environ['RKB_ADMIN_PASSWORD']
        new_password = secrets.token_urlsafe(24) + 'A1!'
        request(session, 'POST', '/auth/login', 200,
                json={'username': 'admin', 'password': initial_password})
        request(session, 'POST', '/auth/password', 204,
                json={'currentPassword': initial_password, 'newPassword': new_password})
        request(session, 'POST', '/auth/login', 200,
                json={'username': 'admin', 'password': new_password})
        request(session, 'GET', '/graph-schemas', 200)
        request(session, 'GET', '/workflows', 200)
        request(session, 'GET', '/models', 200)

        # ---- 图谱域端到端 --------------------------------------------------
        # 1) 缺 schemaId 的专业算子必须在**提交期** 422，而不是 202 之后落 103。
        rejected = session.post(
            f'{BASE}/graph-extractions',
            files={'file': ('reject.md', b'# Reject\n', 'text/markdown')},
            data={'data': json.dumps({
                'name': 'Graph smoke rejected',
                'props': {'embeddingModel': 'bge-base-zh-v1.5'},
                'operatorId': -5,
                'kwargs': {'llm': 'deepseek-chat'},
            })}, timeout=20)
        if rejected.status_code != 422:
            raise RuntimeError(f'graph extraction without schema should be 422, '
                               f'got {rejected.status_code}: {rejected.text[:500]}')

        # 2) 通用算子完整跑通：建库 → 算子 → 导入 → 状态 5，且库里真有实体/边。
        #    叠加层刻意不配 MODEL_GATEWAY_URL，所以 embedding 不会从 .env 播种；
        #    模拟用户在「模型管理」页登记一个端点（这条链也顺带被验证）。
        embedding_models = request(session, 'GET', '/system/embedding-models', 200).json()
        if not embedding_models:
            created = session.post(f'{BASE}/models', timeout=20, json={
                'modelKind': 'embedding',
                'modelName': 'bge-base-zh-v1.5',
                'displayName': 'bge-base-zh-v1.5',
                'baseUrl': 'http://mock-model-gateway:8000',
                'embeddingsPath': '/embeddings',
                'dimension': 1024,
                'enabled': True,
                'isDefault': True,
            })
            if created.status_code not in (201, 409):
                raise RuntimeError(f'failed to register embedding model: '
                                   f'{created.status_code}: {created.text[:500]}')
            embedding_models = request(
                session, 'GET', '/system/embedding-models', 200).json()
        if not embedding_models:
            raise RuntimeError('embedding model list is still empty after registration')
        # 故意不传 category：端点必须自己钉成图谱库（10）。
        accepted = submit_graph_extraction(
            session, 'Graph smoke test', -6, embedding_model=embedding_models[0])
        graph_id = accepted.json()['id']
        row = wait_for_graph(session, graph_id)
        if row.get('status') != 5:
            raise RuntimeError(f'graph extraction failed: {row}')
        detail = request(session, 'GET', f'/knowledge-bases/{graph_id}/graph', 200).json()
        stats = detail.get('stats') or {}
        if (stats.get('entityCount') or 0) < 2 or (stats.get('edgeCount') or 0) < 1:
            raise RuntimeError(f'graph output is empty: stats={stats}')

        # 3) 抽取失败/成功后基座都带文件；删除必须直接级联，而不是 409。
        request(session, 'DELETE', f'/knowledge-bases/{graph_id}', 204)

        # 4) 专业算子也跑一遍；模板故意省略 is_index/is_embedding/direction
        #    （文档标为可选），提交层必须补齐后再交给算子。
        request(session, 'POST', '/graph-schemas', 201, json={
            'schema_id': 'CiSmokeSchema',
            'schema_name': 'CiSmokeSchema',
            'schema_desc': 'compose smoke schema',
            'entities': [{
                'entity_type': 'Entity', 'entity_desc': 'an entity',
                'properties': [
                    {'name': 'entity_name', 'type': 'STRING', 'desc': 'name',
                     'is_primary': True},
                    {'name': 'entity_description', 'type': 'STRING', 'desc': 'desc'},
                    {'name': 'chunk_id', 'type': 'STRING', 'desc': 'chunk'},
                ]}],
            'edges': [{
                'edge_type': 'Relation', 'edge_desc': 'a relation',
                'source_entity': 'Entity', 'target_entity': 'Entity',
                'properties': [
                    {'name': 'relationship_description', 'type': 'STRING',
                     'desc': 'desc'},
                    {'name': 'relationship_keywords', 'type': 'STRING',
                     'desc': 'keywords'},
                ]}],
        })
        pro = submit_graph_extraction(
            session, 'Graph smoke professional', -5,
            embedding_model=embedding_models[0], schemaId='CiSmokeSchema')
        pro_id = pro.json()['id']
        pro_row = wait_for_graph(session, pro_id)
        if pro_row.get('status') != 5:
            raise RuntimeError(f'professional graph extraction failed: {pro_row}')
        pro_detail = request(
            session, 'GET', f'/knowledge-bases/{pro_id}/graph', 200).json()
        pro_stats = pro_detail.get('stats') or {}
        if (pro_stats.get('entityCount') or 0) < 2:
            raise RuntimeError(f'professional graph output is empty: {pro_stats}')
        request(session, 'DELETE', f'/knowledge-bases/{pro_id}', 204)

        knowledge_base = request(session, 'POST', '/knowledge-bases', 201,
                                 json={'name': 'Knowledge service smoke test', 'props': {}})
        kbase_path = '/knowledge-bases/' + knowledge_base.json()['id']
        request(session, 'GET', kbase_path, 200)
        request(session, 'GET', f'{kbase_path}/directories', 200)
        request(session, 'GET', f'{kbase_path}/chunks', 200)
        request(session, 'DELETE', kbase_path, 204)
    print('Compose smoke test passed')


if __name__ == '__main__':
    main()
