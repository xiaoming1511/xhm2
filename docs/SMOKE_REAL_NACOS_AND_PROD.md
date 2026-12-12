# 真实 Nacos 兼容性与生产只读 smoke

本文说明两类**不进入 PR 门禁**的验证：

| 验证 | 文件 | 何时运行 | 是否连生产 |
| --- | --- | --- | --- |
| 真实 Nacos 兼容性 | `.github/workflows/nacos-compat.yml`、`tests/smoke/test_nacos_real_smoke.py` | 手动 `workflow_dispatch` / 每周 schedule | 否，只连一次性测试容器 |
| 生产只读 smoke | `tests/smoke/prod_smoke_readonly.py` | 人工手动执行 | 是，需主人授权并显式提供目标 |

PR 门禁仍由 `.github/workflows/ci.yml` 的 `lint-and-test`（Python 3.8/3.12/3.14
矩阵，具体见 `ci.yml`）/ `quality` / `benchmark` / `smoke` 四个 job 负责；上面的
真实 Nacos job 刻意不监听 `pull_request` / `push`，避免每个 PR 都花 1–2 分钟
拉 Nacos 容器。

## 1. 真实 Nacos 兼容性 job

### 为什么需要

`tests/smoke/test_nacos_contract_smoke.py` 用本地假服务锁定了请求格式与
错误分支，但无法证明：

- 真实 Nacos 版本是否仍接受 v1 OpenAPI；
- `Authorization: Bearer <token>` 与登录表单在真实鉴权插件下是否生效；
- 实例注册后查询的可见性与状态码语义。

### 版本与鉴权配置

`nacos-compat.yml` 固定 `nacos/nacos-server:v2.3.2`，**不跟随 latest**：

- Nacos 3 已移除本项目使用的 v1 API，升级前必须先迁移项目代码；
- 2.x 内锁一个小版本，避免上游行为漂移导致周期性 job 无故变红。

鉴权相关环境变量（均为 CI 专用测试值，不是任何真实环境凭据）：

| 变量 | 作用 |
| --- | --- |
| `NACOS_AUTH_ENABLE=true` | 开启鉴权 |
| `NACOS_AUTH_TOKEN` | token 签名密钥，base64 编码且解码后 ≥32 字节 |
| `NACOS_AUTH_IDENTITY_KEY` / `NACOS_AUTH_IDENTITY_VALUE` | Nacos 2.2+ 服务端身份标识 |
| `JVM_XMS=512m` / `JVM_XMX=512m` | 限制容器内存 |
| `MODE=standalone` | 单机模式 |

就绪等待不是裸 `sleep`：job 用带 300 秒 deadline 的轮询请求
`GET /nacos/v1/console/health/readiness`（该端点在鉴权白名单内），超时会
`docker logs` 输出容器日志后失败；测试失败时也会额外 dump 日志。

### 测试覆盖的协议分支

`tests/smoke/test_nacos_real_smoke.py` 默认 skip（`XHM_REAL_NACOS=1` 才运行）：

1. `_login_nacos` 调用 `POST /nacos/v1/auth/users/login` 拿 accessToken；
2. 测试侧用 `POST /nacos/v1/ns/instance` 注册实例
   （`serviceName=GROUP@@app`，token 按 v1 约定放在表单 `accessToken`）；
3. 项目代码 `_login_nacos` / `_query_app_instances` / `_compare_results`：
   已注册实例状态 1，同应用下不存在的实例状态 0；
4. 错误 token → 查询失败状态 2；错误口令 → 登录失败且不再发起查询；
5. `finally` 中调用 `DELETE /nacos/v1/ns/instance` 注销实例，避免污染容器。

配置注入沿用生产实现：`NACOS_USER` / `NACOS_PASS` 环境变量，加
`_nacos_port` / `_nacos_scheme` / `_get_nacos_group` / `_nacos_namespace`
的 patch，不复制登录/查询协议。

### 本地运行（需要 Docker）

```bash
docker run -d --name xhm-nacos-compat -p 8848:8848 \
  -e MODE=standalone \
  -e NACOS_AUTH_ENABLE=true \
  -e NACOS_AUTH_TOKEN=eGhtLWNpLW5hY29zLWNvbXBhdC10ZXN0LXRva2VuLTAxMjM0NTY3ODk= \
  -e NACOS_AUTH_IDENTITY_KEY=xhm-ci-identity-key \
  -e NACOS_AUTH_IDENTITY_VALUE=xhm-ci-identity-value \
  -e JVM_XMS=512m -e JVM_XMX=512m \
  nacos/nacos-server:v2.3.2

# 带 deadline 等待就绪
until curl -fsS http://127.0.0.1:8848/nacos/v1/console/health/readiness; do sleep 3; done

XHM_REAL_NACOS=1 NACOS_USER=nacos NACOS_PASS=nacos \
  python3 -m unittest tests.smoke.test_nacos_real_smoke -v

docker rm -f xhm-nacos-compat
```

本机没有 Docker 时无法本地验证；以 GitHub Actions 的 job 结果为准。

## 2. 生产只读 smoke 护栏

### 默认拒绝机制

`tests/smoke/prod_smoke_readonly.py` **不内置任何生产主机默认值**。必须同时
满足以下三条才继续，否则打印原因并以退出码 2 退出，且不发起任何连接：

1. `XHM_PROD_SMOKE=1`；
2. 显式提供 `XHM_PROD_HOSTS` 逗号清单（空清单也拒绝）；
3. 命令行 `--confirm-hosts` 与清单完全一致（顺序、条目都一致）。

`XHM_PROD_NACOS_APPS` 可选：提供时执行实例查询，未提供时只登录并明确打印
“跳过实例查询”。Nacos 连接参数沿用项目配置（`NACOS_USER` / `NACOS_PASS`、
`framework.yaml` 的 scheme/port/namespace）。

### 只读范围

- SSH：仅 `true` 与 `uname -a`，单条超时 8 秒；命令是写死的白名单，脚本
  不接受任意远端命令。
- Nacos：登录 + `_query_one_app` 实例查询。
- 不写任何文件、不修改服务、不执行变更命令。
- 日志与错误信息不打印口令、token 或私钥；测试侧只输出成功/失败与实例数量。

### 运行方式（实际执行需主人授权并提供目标）

```bash
XHM_PROD_SMOKE=1 \
XHM_PROD_HOSTS="<host1>,<host2>" \
XHM_PROD_NACOS_APPS="<app1>,<app2>" \
NACOS_USER=nacos NACOS_PASS='******' \
python3 tests/smoke/prod_smoke_readonly.py --confirm-hosts "<host1>,<host2>"
```

退出码：`0` 全部通过；`1` 有检查失败；`2` 护栏拒绝。

### 风险说明

- 该脚本会真实登录生产 Nacos，账号需要有实例列表读权限；
- SSH 使用当前用户的默认 `~/.ssh/config` 与密钥，请确认目标与身份正确；
- 即使只读，登录行为也会进入 Nacos/SSH 审计日志；
- **实际执行需主人授权并提供目标主机**；开发期间不得连接任何生产主机。
- 该脚本不在 CI 中运行，普通单测只覆盖拒绝分支与命令构造
  （`tests/test_prod_smoke_guard.py`，全部 mock，不发起真实连接）。

## 3. 本地校验命令

```bash
python3 -m ruff check .
python3 -m ruff format --check .
TMPDIR="$HOME/tmp" python3 -m unittest discover -s tests
XHM_SMOKE=1 TMPDIR="$HOME/tmp" python3 -m unittest discover -s tests/smoke -t .
python3 -m mypy --strict common modules menus xhm benchmarks ansible --ignore-missing-imports
python3 -m radon cc -s -n D common modules menus xhm
pre-commit run --all-files
```
