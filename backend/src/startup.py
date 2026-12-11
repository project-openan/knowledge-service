"""服务启动装配（FastAPI lifespan）。

为什么不在 ``app.py`` 模块级执行：沙箱执行用户算子走 multiprocessing 的
spawn/forkserver，子进程会重新执行入口模块的顶层语句；模块级副作用会在每个
子进程重复一次。放进 lifespan 后只有真正启动服务才执行。
"""

import os
from contextlib import asynccontextmanager

from infrastructure.logging.logutil import log

_started = False


def start_background():
    """幂等启动：认证中间件类属性 + 文件存储后端启动期自检。"""
    global _started
    if _started:
        log.warning('start_background 已被调用过，忽略重复启动')
        return
    _started = True

    # 认证中间件只做类属性赋值（无 IO），但必须在有任何请求之前完成。
    from auth.middleware import AuthMiddleware
    from infrastructure.fs import paths

    # 内置公开路径（/health、/auth/status|login|logout）在中间件里写死；
    # filterfree 只是运维额外加的前缀白名单，保持为空。
    AuthMiddleware.filterfree = []
    AuthMiddleware.set_log_path(os.environ.get('LOG_DIR') or paths.get_log_dir())

    # AUTH_MODE 拼错（例如遗留的 jwt）必须阻止启动，而不是静默变成无鉴权。
    # 本地账号：首次启动播种 admin（异常只记日志，不阻断服务启动）。
    from auth import bootstrap, service as auth_service

    auth_service.validate_auth_mode()
    bootstrap.ensure_initial_admin()

    # 默认算子：新装库的 operator 表为空时，「新建知识图谱」的算子下拉没有内容。
    # 与 admin 播种同策略：失败只记日志，不阻断服务启动。
    from operators import bootstrap as operator_bootstrap

    operator_bootstrap.ensure_default_operators()

    # 模型注册表同样要在**第一次请求之前**播种：/system/embedding-models、
    # /system/llm-models 都直接读注册表，而懒播种只挂在 /models 上 ——
    # 新装部署如果没人先打开「模型管理」，建图页的 Embedding 下拉是空的，
    # 构建按钮永远不可用（图谱领域看起来「整个没工作」）。
    _seed_model_registry()

    # 文件域后端：显式构造一次，把「选了 minio 但 SDK 没装 / 端点没配」这类配置
    # 错误暴露在启动期，而不是第一次上传时。
    from infrastructure.storage.backend import backend_name, storage_backend

    log.info('知识库文件存储后端: %s', backend_name())
    storage_backend()

    # 文件导入使用 DB 队列：启动时就开始认领库里已有的 PENDING/RETRY 任务，
    # 不依赖「有人重新上传」来唤醒 worker。单测环境用 RKB_TASK_QUEUE_DB=0 关闭。
    if os.environ.get('RKB_TASK_QUEUE_DB', '1').strip().lower() not in (
            '0', 'false', 'no', 'off'):
        from knowledge_base.task import runtime as task_runtime
        from graph import task_runtime as graph_task_runtime

        task_runtime.start()
        graph_task_runtime.start()


def _seed_model_registry() -> None:
    """把 ``deploy/.env`` 里的模型播种进注册表（幂等，失败只记日志）。

    注册表是模型清单的权威来源，``/system/embedding-models`` 与
    ``/system/llm-models`` 都只读它；懒播种挂在 ``/models`` 上，而建图页不会先
    调那个接口。启动期播种让「新装部署的下拉」与「.env 里配的模型」一致。
    播种后失效解析层缓存（进程刚起通常还没读，但热重载场景下有）。
    """
    try:
        from model.repository_pg import PgModelStore
        from model.seed import seed_if_empty

        written = seed_if_empty(PgModelStore())
        if written:
            log.info('model registry seeded %d row(s) from deploy config', written)
    except Exception:                                              # noqa: BLE001
        # 与 admin / 算子播种同策略：注册表不可用时不阻断启动，解析层会回落 .env。
        log.warning('model registry seeding skipped', exc_info=True)
    finally:
        # **无条件失效**：装配期（``build_router`` / 画布能力快照）可能已经读过
        # 注册表并把空结果缓存了 30s；即使这次 ``seed_if_empty`` 返回 0，
        # 也要清掉那份缓存，否则首屏的下拉仍是空的。
        from model import resolver

        resolver.invalidate()


def stop_background():
    global _started
    from knowledge_base.task import runtime as task_runtime
    from graph import task_runtime as graph_task_runtime

    task_runtime.shutdown()
    graph_task_runtime.shutdown()
    _started = False


@asynccontextmanager
async def build_lifespan(app):
    start_background()
    try:
        yield
    finally:
        stop_background()
