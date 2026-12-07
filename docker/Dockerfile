# RepoPilot 任务执行镜像
#
# **为什么预构建而不是运行时 pip install**：
# 容器默认 network=none（安全要求），运行时根本装不了依赖。
# 把 pytest 预装进镜像，才能同时满足「断网」与「能跑测试」。
#
# **固定版本**：基础镜像固定 Python 3.12 补丁版本，pytest 固定版本。
# 绝不写 latest——否则今天能跑的评测明天可能挂，结论不可复现。
FROM python:3.12.9-slim-bookworm

LABEL org.opencontainers.image.title="repopilot-executor"
LABEL org.opencontainers.image.description="RepoPilot 任务执行环境（断网 + 只读根文件系统）"
LABEL repopilot.managed="true"

# pytest 及常用测试插件。版本固定，避免依赖漂移。
RUN pip install --no-cache-dir --disable-pip-version-check \
        pytest==8.3.5 \
        pytest-asyncio==0.25.3 \
        pytest-cov==6.0.0 \
    && python -m pytest --version

# 不设 WORKDIR：由 ContainerManager 通过 -w 指定挂载点
# 不设 CMD：由 ContainerManager 传 sleep infinity 保持容器存活
