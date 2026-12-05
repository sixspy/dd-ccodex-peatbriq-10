# peatbriq · 泥炭压砖燃料台

**所属领域**：其它垂类  
**子方向**：泥炭·压砖结批与热值检定发运

贯通湿基采掘登记 → 晾晒含水采集 → 压砖机次结批 → 热值检定出证 → 垛码入库 → 发运扣垛吨。

## 技术栈

- FastAPI + SQLite（环境变量 `PEATBRIQ_DB`，默认 `data/peatbriq.db`）
- Vue 3 CDN（顶栏导航）+ 静态多页 + 原生 JS 表单，泥炭褐/苔藓绿英雄区
- Docker 单服务，宿主机端口 **13440**

## 演示账号

| 工号 | 口令 | 角色 |
| --- | --- | --- |
| `briquer` | `peat-demo` | 压砖工（可写） |
| `viewer` | `peat-demo` | 只读巡察 |

## 一键起（交付）

```bash
cd projects/30-peatbriq
docker compose up -d --build
```

浏览器打开 http://localhost:13440/login.html

## 本机开发 / 测试

```bash
cd projects/30-peatbriq
pip install -r requirements.txt
uvicorn app:app --reload --port 13440
pytest -q
python scripts/loc_count.py
```

## 业务不变量

1. 采掘塘未核清湿吨 → 禁止挂晾晒架次  
2. 晾晒架未收杆 → 禁止接入压砖机次  
3. 机次未结批 → 禁止出具**正式**热值证（影子证可试算）  
4. 无合格正式热值证 → 禁止垛入库与发运扣吨  
5. 外置氧弹热量计 / 含水快测仪默认为空桩，须联机或手工录入并留痕  
6. **peatbriq-10 错发运纠偏择一**：一笔错发运只能走「整车退回」或「影子扣留」一种落库；
   整车退回指令与发运主账冲销同事务（冲销失败整体回滚、不留半截）；
   影子扣留升正前主账保持「已发运」，确认后原子改写为「扣留终结」；
   两路共用「错发纠偏锁」，禁止一边冲销一边扣留双开，假已退 / 假扣留中 / 假可再发一律拒绝。

## 后端模块（≥5）

`cut_flow` `dry_flow` `press_batch_flow` `calorific_flow` `stack_flow` `ship_flow`  
`complaint_flow`（客诉退货台账 · 择一调度） `hold_flow`（影子扣留圈）  
`calorimeter_stub` `moisture_stub` · `store` `identity` `mutex` `policy` · `peat_rules` `domain_ref`

## 前端视图（≥3）

总览、湿基采掘、晾晒含水、机次结批、热值检定、垛码入库、发运扣垛、**客诉台账**、**影子扣留**、外置空桩（10 页）

## peatbriq-10 验收与争用脚本

```bash
pytest -q tests/pb_f10_mis_ship.py tests/pb_f10_mirage_hold.py tests/pb_f10_race_ship.py
python scripts/race_pb_f10_ship.py        # 多线程多连接复现双开争用，末尾打印 RACE PASS
```

五页主链路：发运页 `ship.html`（起手入口，只跳转客诉页登记）→ 客诉页 `complaint.html`（立案择一、执行退回/入圈、锁痕迹）→ 扣留页 `hold.html`（确认升正）→ 总览页 `index.html`（纠偏看板）→ 登录页 `login.html`。