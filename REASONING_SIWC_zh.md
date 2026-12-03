# SIWC 思考程度

在正常 `translate` 命令后添加 `--model gpt-6.2-sol --reasoning-effort low`，即可在当前账号目录列出该模型时选择 Low。显式选择 High 时使用 `--reasoning-effort high`。省略 `--reasoning-effort` 或指定 `default` 时，继续使用服务默认请求，沿用旧任务与候选身份。档位仅作用于本次任务。已有模型偏好仍按原有规则使用。

原生 SEND 显示模型、档位、原件与发送范围。联网续接继承原计划档位，并要求新的原生 SEND。离线续接和本地 check、export 沿用已核验数据。

Low 的真实资格来自一次固定合成句请求。SIWC 路由返回 HTTP 200、`response.completed` 及 `response.reasoning.effort=low`。该回执记录了 90 输入、17 输出 Tokens，含 0 个服务端报告的 reasoning Tokens。这个数值不能衡量模型内部的实际计算量。目录可见性与服务端最终受理均依当前账号而定。 [SIWC 模型与推理](https://developers.openai.com/siwc/token-sharing-open-source/models-and-inference)

通用 API 的模型规范列出 Low、Medium、High、Extra High 和 Max。当前 SIWC CLI 提供 Default、Low、High。Low 和 High 仅登记 gpt-6.2-sol 的官方 SIWC 路由。High 的真实合成句回执为 HTTP 200、response.completed、服务端回传 high，49 输入及 17 输出 Tokens，其中服务端记录 0 个 reasoning Tokens。接口资格本身无法证明任一档位的论文翻译质量更高。服务端拒绝时保留脱敏状态、代码、参数、请求 ID 与已知用量，停止当前推理。服务端省略档位回显时，回执记录为未验证。档位回显冲突时，该请求的候选被拒绝。 [GPT-6.2 Sol](https://developers.openai.com/api/docs/models/gpt-6.2-sol) · [SIWC 预览限制](https://developers.openai.com/siwc/token-sharing-open-source/preview-limitations) · [错误与恢复](https://developers.openai.com/siwc/token-sharing-open-source/errors-and-recovery)
