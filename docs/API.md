# HTTP 接口

| 方法 | 路径 | 响应 |
| --- | --- | --- |
| GET | /health | 数据库就绪状态与 WAL 模式 |
| GET | /v1/actions | 可执行的业务动作名 |
| POST | /v1/actions/{action} | 执行 JSON 对象并返回 result 及 replayed |
| GET | /v1/audit?limit=25 | 最近已提交动作，limit 可取 1–100 |
| GET | /v1/recheck-orders?plan_id=&station=&limit=100 | 复点单快查（物化表+快照缓存，供五人并发；limit 1–500） |
| POST | /v1/recheck-orders | 同上的资源式别名，JSON 体为 `list-recheck-orders` 入参 |

POST 请求使用 application/json 和固定 Content-Length，最多 256 KiB。错误返回
`{"error":{"code":"…","message":"…"}}`。400 表示请求格式错误，404 表示路由或动作
不存在，409 表示状态冲突，422 表示业务参数非法，503 表示暂时不可用。

只有明确声明可重放的动作才使用 Idempotency-Key。业务读取始终重新读取状态或权限。
审计接口只返回动作、时间和输入摘要。

`/v1/recheck-orders` 的 GET 为只读热路径，不写审计；响应为
`{"generation_id","plan_id","orders":[…],"count":n,"total":m}`，订单含
`order_id/station/start_at/end_at/seconds/reel_ids/status`。失准按站汇总、
录像留卷逐档优化、晚到校准与复点单生成等写操作走 `POST /v1/actions/{action}`，
新增动作：`plan-video-reel-retention`、`get-video-reel-plan`、
`list-video-reel-plans`、`submit-late-calibration-records`、
`generate-recheck-orders`、`list-recheck-orders`、`get-recheck-generation`；
业务语义、逐档算例与 130ms SLA 实测见[复盘留卷与复点单](REVIEW_RETENTION.md)。
