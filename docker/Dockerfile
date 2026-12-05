# 基础镜像可替换，方便国内网络用镜像站：
#   docker compose build --build-arg BASE_IMAGE=docker.1ms.run/library/python:3.12-slim
ARG BASE_IMAGE=python:3.12-slim
FROM ${BASE_IMAGE}

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    TZ=Asia/Shanghai \
    MODELSCOPE_CACHE=/models

RUN sed -i 's|deb.debian.org|mirrors.tuna.tsinghua.edu.cn|g' \
        /etc/apt/sources.list.d/debian.sources 2>/dev/null || true \
    && apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg tini \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# torch 必须单独走 CPU 源。走 PyPI 默认源会拉 CUDA 版本，镜像直接多出 2GB。
RUN pip install --index-url https://download.pytorch.org/whl/cpu \
        torch==2.4.1 torchaudio==2.4.1

COPY requirements.txt ./
RUN pip install -i https://pypi.tuna.tsinghua.edu.cn/simple -r requirements.txt

COPY app ./app

# 把镜像和源码仓库关联起来：GitHub 读到这个 label 后，包页面会显示源码链接，
# 仓库侧栏也会出现 Packages。改了仓库地址记得同步改这里。
LABEL org.opencontainers.image.source="https://github.com/qia4849/asr-transcribe" \
      org.opencontainers.image.title="asr-transcribe" \
      org.opencontainers.image.description="电话录音批量转写：FunASR + Docker，三层增量扫描 + SQLite 幂等续跑"

# tini 负责转发 SIGTERM，保证 docker stop 时能跑完当前这条再退出
ENTRYPOINT ["/usr/bin/tini", "--"]
CMD ["python", "-m", "app.main"]
