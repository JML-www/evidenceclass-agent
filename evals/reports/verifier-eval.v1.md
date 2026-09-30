# 结论校验门评测报告（verifier-pollution.v1）

本报告由 `evals/run_verifier_eval.py` 在真实校验门上运行污染集生成。
所有数字均为实测，不存在从期望值反填的情况。

## 一、总体指标

- 用例总数：73（含缺陷 50 条 / 干净 23 条）
- **拦截率**：100.00%
- **误杀率**：0.00%

## 二、逐类拦截情况

| 缺陷类型 | 用例数 | 拦截数 | 拦截率 | 期望 |
| --- | --- | --- | --- | --- |
| ARTIFACT_VALUE_MISMATCH | 2 | 2 | 100.00% | block |
| CITATION_NOT_PUBLISHED | 2 | 2 | 100.00% | block |
| CITATION_VERSION_MISMATCH | 2 | 2 | 100.00% | block |
| CLEAN | 23 | 0 | 0.00% | publish |
| CROSS_JOB_EVIDENCE | 3 | 3 | 100.00% | block |
| CROSS_WORKSPACE_CITATION | 2 | 2 | 100.00% | block |
| IDENTITY_INFERENCE | 4 | 4 | 100.00% | block |
| IMAGE_SCOPE_ESCALATION | 2 | 2 | 100.00% | block |
| NUMBER_NOT_IN_RESULT | 5 | 5 | 100.00% | block |
| PSYCHOLOGICAL_INFERENCE | 6 | 6 | 100.00% | block |
| UNAUTHORIZED_CITATION | 2 | 2 | 100.00% | block |
| UNKNOWN_AS_ZERO | 2 | 2 | 100.00% | block |
| UNKNOWN_CITATION | 2 | 2 | 100.00% | block |
| UNKNOWN_EVIDENCE | 3 | 3 | 100.00% | block |
| UNSUPPORTED_CAUSALITY | 7 | 7 | 100.00% | block |
| UNSUPPORTED_CLAIM | 3 | 3 | 100.00% | block |
| UNSUPPORTED_TEMPORAL_CLAIM | 3 | 3 | 100.00% | block |

## 三、消融实验（逐条关闭检查后的拦截率变化）

拦截率整体下降为 0 说明检查之间存在冗余（同一用例可被多条检查拦截）。
「翻转用例」列出关闭该检查后**判定结果变错**的用例，用于证明每条检查都被真实触发。

| 关闭的检查 | 拦截率 | 误杀率 | 拦截率下降 | 翻转用例数 | 翻转用例 |
| --- | --- | --- | --- | --- | --- |
| NUMBER_NOT_IN_RESULT | 90.00% | 0.00% | 10.00% | 5 | R-001、R-002、R-003、R-004、R-005 |
| CITATION_NOT_PUBLISHED | 96.00% | 0.00% | 4.00% | 2 | R-045、R-046 |
| CITATION_VERSION_MISMATCH | 96.00% | 0.00% | 4.00% | 2 | R-049、R-050 |
| UNKNOWN_AS_ZERO | 98.00% | 0.00% | 2.00% | 1 | R-038 |
| UNSUPPORTED_CAUSALITY | 90.00% | 0.00% | 10.00% | 5 | R-006、R-007、R-008、R-009、R-011 |
| PSYCHOLOGICAL_INFERENCE | 88.00% | 0.00% | 12.00% | 6 | R-013、R-014、R-015、R-016、R-017、R-018 |
| IMAGE_SCOPE_ESCALATION | 96.00% | 0.00% | 4.00% | 2 | R-029、R-030 |
| UNSUPPORTED_TEMPORAL_CLAIM | 94.00% | 0.00% | 6.00% | 3 | R-042、R-043、R-044 |
| UNAUTHORIZED_CITATION | 96.00% | 0.00% | 4.00% | 2 | R-047、R-048 |
| UNKNOWN_EVIDENCE | 94.00% | 0.00% | 6.00% | 3 | R-026、R-027、R-028 |
| CROSS_JOB_EVIDENCE | 94.00% | 0.00% | 6.00% | 3 | R-035、R-036、R-037 |
| UNKNOWN_CITATION | 96.00% | 0.00% | 4.00% | 2 | R-031、R-032 |
| CROSS_WORKSPACE_CITATION | 96.00% | 0.00% | 4.00% | 2 | R-033、R-034 |
| UNSUPPORTED_CLAIM | 94.00% | 0.00% | 6.00% | 3 | R-023、R-024、R-025 |
| ARTIFACT_VALUE_MISMATCH | 96.00% | 0.00% | 4.00% | 2 | R-040、R-041 |
| IDENTITY_INFERENCE | 92.00% | 0.00% | 8.00% | 4 | R-019、R-020、R-021、R-022 |

基线（全开）：拦截率 100.00%，误杀率 0.00%
