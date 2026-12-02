> 本地环境准备见 [RUNNING.md](RUNNING.md)。当前执行环境不提供 Docker，不要先尝试 `docker compose`。

# 文物运输防震箱租赁召回

展务运输协调员维护防震运输箱租赁履约单元，生成通过内尺寸和档期校验的租箱候选。展务协调员登记展品三边长度和是否可旋转，查找衬垫占位后仍可使用的周转箱。

## 快速运行

在工程根目录执行以下命令。Python 使用 3.11，运行只需要标准库。

```sh
PYTHONPATH=src python3 -m crate_hire demo
PYTHONPATH=src python3 -m crate_hire seed
PYTHONPATH=src python3 -m crate_hire request sample_data/request.json
PYTHONPATH=src python3 -m unittest
```

`demo` 单次输出正常请求、增量变更、异常结果和回滚结果，使用临时目录。演示查询为 `transit box minimum:1.1m`。衬垫厚度缺失时，候选不会被提交为可租。

容器启动后可查看服务状态及当前发布版。

```sh
docker compose up -d --build
curl -sf http://127.0.0.1:18209/healthz
curl -sf http://127.0.0.1:18209/routes
curl -sf http://127.0.0.1:18209/api/crates/availability \
  -H 'Content-Type: application/json' --data-binary @sample_data/request.json
```

`seed`、`request`、`publish`、`rollback`、`health`、`routes`、`serve` 可通过 `python3 -m crate_hire --help` 查看。`--db` 指定持久化位置，默认 `var/catalog.json`。Compose 数据存放在命名卷中，重建服务容器后仍有效。支持具备 pytest 的环境直接执行 `pytest -q`。

## 留箱单（M8）

搜索回执只推荐候选、不占库存；展务确认后用留箱单把"哪只箱、留到几时、租期到何时"落成实际占位。留箱台账独立保存在数据目录的 `hold-orders.json`，目录回滚不影响有效留箱单。

```sh
# 1) 播种目录并按样例请求开留箱单（自动走 M1-M7 搜索，取第一只实际空位）
PYTHONPATH=src python3 -m crate_hire --db /tmp/expo/catalog.json seed --sample sample_data/field_catalog.json
PYTHONPATH=src python3 -m crate_hire --db /tmp/expo/catalog.json hold sample_data/hold_order.json

# 2) 超时后用同一 order_id 重试：hold_until 与首次出单一致（可把 at 后移再试）
PYTHONPATH=src python3 -m crate_hire --db /tmp/expo/catalog.json holds

# 3) 备箱裁定：样例中下一单只剩 spring-crate 合用，系统驳回备箱且不写备箱单
PYTHONPATH=src python3 -m crate_hire --db /tmp/expo/catalog.json backup sample_data/backup_request.json
```

不变量由 `tests/test_hold_order_desk.py` 回归：租期重叠的并发提交不会重复占箱、同单重试期限冻结、回滚后原箱仍被占用、备箱裁定只按实际留位出单。HTTP 侧对应 `POST /api/hold-orders`、`POST /api/hold-backups`、`POST /api/hold-orders/release`、`POST /api/hold-orders/liner-check` 与 `GET /api/hold-orders`（写接口需操作员凭据），契约见 [docs/SPEC.md](docs/SPEC.md)。

## 使用说明

- [接口、数据和发布约定](docs/SPEC.md)
- [业务模块与边界操作](docs/DEPTH.md)
- [实际演练步骤](docs/OPERATIONS.md)
- [维护时的隐私与权限约定](docs/ACCESS.md)
