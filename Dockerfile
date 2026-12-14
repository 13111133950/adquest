# 阶段 7：一个容器装下「能问数」的全部东西。
#
# 为什么造数放进镜像构建，而不是挂宿主机：
#   数据是**合成且确定性**的（`scripts/gen_data.py` 秒级、`load.py` 秒级），
#   镜像自己带库，`docker run` 就能问——否则收的人还得先跑两步脚本、
#   而 `.duckdb` / `data/` 都在 .gitignore 里，克隆下来本来就没有。
#   代价：镜像比挂载大 10MB 左右，换来「一条命令起得来」，值。
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_LINK_MODE=copy \
    ADQUEST_HOST=0.0.0.0 \
    ADQUEST_PORT=8000 \
    ADQUEST_W_VEC=0

WORKDIR /app

# 依赖与代码分开拷：改一行 python 不必重装 20 个包
COPY pyproject.toml uv.lock README.md ./
COPY src ./src
COPY semantic ./semantic
COPY scripts ./scripts
COPY sql ./sql
COPY config ./config

# 三步顺序不能换：造数 → 入仓 → 读库生成语义层。
# `semantic/loader.py` 用 read_only 连库校验，所以只能排在 load 之后；
# 漏了它，镜像里就没有 build/schema.json，服务一问就 500（真实踩过，见 docs/pitfalls）。
RUN pip install --no-cache-dir uv \
 && uv sync --frozen --no-dev --extra service \
 && uv run python scripts/gen_data.py \
 && uv run python scripts/load.py \
 && uv run python semantic/loader.py

# 没有 ollama 就没有向量召回：w_vec=0，`/api/health` 会明确报 `bm25-only`。
# 想开混合检索：compose 里把 ADQUEST_W_VEC 设回 0.3，并让 OLLAMA_BASE 指向宿主机。
EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=4s --start-period=10s --retries=3 \
  CMD python -c "import urllib.request;urllib.request.urlopen('http://127.0.0.1:8000/api/health',timeout=3)"

CMD ["uv", "run", "uvicorn", "adquest.service.app:app", "--host", "0.0.0.0", "--port", "8000"]
