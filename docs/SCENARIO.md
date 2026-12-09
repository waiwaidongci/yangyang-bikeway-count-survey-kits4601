# 自行车道人工普查点计数器配套盒的操作演示

在工程根目录对新库运行 `python3 -m service --db state/demo.sqlite3 demo`。输出逐步列出结构化响应。使用 `python3 -m service actions` 获取其余操作，`recall-bikeway-count-kits` 是一个可单独调用的业务入口。按下表准备前置状态后，再执行该动作。

| 步骤 | 动作 | 核对字段或状态 |
| --- | --- | --- |
| 1 | `stage-counter-boxes` | `accepted` |
| 2 | `publish-survey-box-catalog` | `version` |
| 3 | `measure-survey-channel-usage` | `revision`、`incident_count` |
| 4 | `recall-bikeway-count-kits` | `status`、`revision` |
| 5 | `measure-survey-channel-usage` | `revision`、`opened` |
| 6 | `diagnose-incidents` | `incident_count` |
| 7 | `release-survey-kit` | HTTP 409 |
| 8 | `recall-bikeway-count-kits` | `status`、`options` |
| 9 | `measure-survey-channel-usage` | `revision`、`closed` |
| 10 | `compare-invariant-residuals` | `changed_rule_count` |
| 11 | `recall-bikeway-count-kits` | `status`、`revision` |
| 12 | `release-survey-kit` | `status`、`revision` |
| 13 | `inspect-release` | `current_validity` |
