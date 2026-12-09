
---

## 证据要求（hub-team preset 追加，全队纪律）

- 每项任务勾选完成时，必须有落盘证据：测试报告路径、生成文件路径或
  提交号，记入执行日志 / validation-log。
- 无证据的勾选视为未完成；状态同步（hub-flow sync-status）会按证据
  复核完成度，不许用勾选数冒充证据。
- 失败时先分型（代码 bug / 规范缺陷）再动手，分型单走 hub-flow triage。
