"""CI 用的确定性 OpenAI 兼容模型网关。

只服务 ``deploy/docker-compose.ci.yml`` 的抽图端到端用例：

* ``POST /v1/chat/completions`` 返回一份固定的通用图谱抽取 JSON
  （两个实体 + 一条关系），不依赖外部模型；
* ``POST /embeddings`` / ``POST /v1/embeddings`` 返回 1024 维确定性向量
  （与 ``EMBEDDING_DIMENSION`` 默认值一致）；
* ``GET /models`` / ``GET /v1/models`` 给模型探测一个稳定清单。

纯标准库，镜像直接 ``python3 mock_model_gateway.py`` 即可。
"""

from __future__ import annotations

import json
import re
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

DIMENSION = 1024

#: 抽图算子的 prompt 很长，不能从这里「猜」实体；固定返回即可，测试只验链路。
EXTRACTION = {
    'entities': [
        {'entity_name': 'Alice', 'entity_type': 'Entity',
         'entity_description': 'A person mentioned in the acceptance document.'},
        {'entity_name': 'Acme', 'entity_type': 'Entity',
         'entity_description': 'A company mentioned in the acceptance document.'},
    ],
    'relationships': [
        {'source_entity': 'Alice', 'target_entity': 'Acme',
         'relationship_description': 'Alice works at Acme.',
         'relationship_keywords': ['employment']},
    ],
}

#: 专业算子（-5）的 prompt 要的是裸数组；按 prompt 里的目标句区分 NER / RE。
PRO_NER = [
    {'entity_type': 'Entity',
     'properties': {'entity_name': 'Alice',
                    'entity_description': 'A person mentioned in the document.'}},
    {'entity_type': 'Entity',
     'properties': {'entity_name': 'Acme',
                    'entity_description': 'A company mentioned in the document.'}},
]


def _professional_edges(prompt: str) -> list[dict]:
    ids = re.findall(r'"entity_id"\s*:\s*"([^"]+)"', prompt)
    source = ids[0] if ids else 'Entity_1'
    target = ids[1] if len(ids) > 1 else 'Entity_2'
    return [{'edge_type': 'Relation', 'source_id': source, 'target_id': target,
             'properties': {'relationship_description': 'Alice works at Acme.',
                            'relationship_keywords': 'employment'}}]


def _completion_for(prompt: str) -> str:
    if '提取出实体之间的关系边' in prompt:
        return json.dumps(_professional_edges(prompt))
    if '识别出所需的所有实体类型' in prompt:
        return json.dumps(PRO_NER)
    return json.dumps(EXTRACTION)


def _embedding(index: int) -> list[float]:
    return [((index + step) % 97) / 97.0 for step in range(DIMENSION)]


class Handler(BaseHTTPRequestHandler):
    server_version = 'MockModelGateway/1.0'

    def _send(self, payload: dict) -> None:
        body = json.dumps(payload).encode()
        self.send_response(200)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):  # noqa: N802 - BaseHTTPRequestHandler API
        if re.search(r'/v?1?/models$', self.path.rstrip('/')):
            return self._send({'object': 'list',
                               'data': [{'id': 'deepseek-chat', 'object': 'model'}]})
        return self._send({'ok': True})

    def do_POST(self):  # noqa: N802 - BaseHTTPRequestHandler API
        length = int(self.headers.get('Content-Length') or 0)
        try:
            body = json.loads(self.rfile.read(length) or b'{}')
        except ValueError:
            body = {}

        if 'embeddings' in self.path:
            inputs = body.get('input')
            if isinstance(inputs, str):
                inputs = [inputs]
            if isinstance(inputs, list) and inputs and isinstance(inputs[0], list):
                # token-id 形态：每个样本都是一组 id
                inputs = [str(item) for item in inputs]
            data = [{'object': 'embedding', 'index': index,
                     'embedding': _embedding(index)}
                    for index, _ in enumerate(inputs or [])]
            return self._send({'object': 'list', 'data': data,
                               'model': body.get('model', 'mock-embedding')})

        if 'rerank' in self.path:
            documents = body.get('documents') or []
            return self._send({'results': [
                {'index': index, 'relevance_score': 1.0 - index * 0.01}
                for index in range(len(documents))]})

        messages = body.get('messages') or []
        prompt = '\n'.join(str(message.get('content') or '')
                           for message in messages)
        return self._send({
            'id': 'chatcmpl-mock',
            'object': 'chat.completion',
            'model': body.get('model', 'deepseek-chat'),
            'choices': [{'index': 0,
                         'message': {'role': 'assistant',
                                     'content': _completion_for(prompt)},
                         'finish_reason': 'stop'}],
            'usage': {'prompt_tokens': 1, 'completion_tokens': 1,
                      'total_tokens': 2},
        })

    def log_message(self, *args):  # noqa: D401 - 静默，避免 CI 日志刷屏
        return


def main() -> None:
    ThreadingHTTPServer(('0.0.0.0', 8000), Handler).serve_forever()


if __name__ == '__main__':
    main()
