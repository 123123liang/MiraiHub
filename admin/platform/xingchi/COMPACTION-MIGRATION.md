# PR153：可选、无损历史处理的配置契约

本补充保留 PR153 的预算折叠默认关闭入口。它只处理发送前完整的原生历史，不迁入本地完整候选的账号、鉴权、lease、SSE、Chat 转换或 UI。默认关闭现在明确等于不做预算折叠，仍执行安全规范化与最终发送守卫，不会调用旧 services.history.pack 或 tighten。

这是一次有意的兼容性迁移：旧 PR153 在 TURNS 未设/非正时使用旧 pack，该路径可能截断老记录。现在合法且不超过100轮的历史原样发送；超过硬限或不能无损规范化的历史明确422，未向上游发送，不以删历史换成功。

| 设置 | 这条可选网关入口的行为 |
| --- | --- |
| MODE/MODE_FILE 未显式选模式，TURNS 未设、0、负数或无效 | off：不做预算折叠；仍做结构/依赖/引用/硬限守卫 |
| 只设正整数 TURNS | 显式 opt-in fold；TURNS 是软目标，最大100 |
| MODE=fold | 显式 opt-in；TURNS 未设/非正时目标90 |
| MODE=flatten_all | 显式 opt-in 可安全转换的完整转录；仍禁止丢记录或不透明数据猜测 |
| MODE=off 或 shadow | 不做预算折叠或拒绝后折叠重试；即使 TURNS>0 也不启用预算折叠 |
| MODE_FILE 是有效 off/fold/flatten_all/shadow 文本 | 该模式覆盖 MODE 环境变量与默认 opt-in 选择 |
| MODE_FILE 是 JSON 对象 | 有效 mode、整数 turns（1..100）、非负整数 tail_users 各自覆盖对应环境字段；bool不作为整数 |
| JSON 只有 turns、没有有效 mode | 只设目标，不单独启用折叠；仍需显式 MODE 或正的环境 TURNS 来 opt-in |
| 文件缺失、非法、过大或字段无效 | 对应字段逐项回落环境值，再回落该入口的安全默认值 |

compaction.env_mode 的纯 codec 默认仍是 fold；网关通过显式 default 参数选择 off（正 TURNS opt-in时改为fold）。这与本地统一候选默认 fold/90 有明确差异。从本地候选迁移并希望保留原行为，应显式配置 MODE=fold 并检查 MODE_FILE 是否覆盖它。本 PR 不自动写部署配置。

XINGCHI_HISTORY_PACK / XINGCHI_HISTORY_BUDGET 不再控制这条网关路径。旧 history 模块保留给原有其它调用者，本 PR 不重写它，也不开放有损 fallback。

## 始终生效的发送前安全边界

- 保守加权硬限为100：user消息、agent_message、原生调用各占一轮，reasoning/assistant正文/回执/生成载体不冒充额外调用预算。字符串 input 等价规范成一条 user 消息。
- 已知工具组必须严格配对；item_reference 只能解析为唯一的原生非空字符串 id，call_id、重复id或转录内对象不能冒充原生引用目标。
- 文本安全的 pending/重复/孤立工具组可完整转录并保留诚实未知执行状态；不能证明无损时明确拒绝，不伪造输出或执行成功。
- 原生 compaction control 只豁免软目标，不豁免硬限和依赖检查。previous_response_id/conversation/conversation_id 不代表完整本地历史，本入口明确拒绝，不猜服务端状态。
- 每次初始发送和预算收窄重试都再过守卫。保留原有最多两次、同账号、开流前的收窄结构；只对带数值轮数证据的400处理，并要求实际预算严格减少。关闭模式不因上游拒绝偷偷启用折叠。

## 无损及有限媒体范围

折叠保留原始对象、位置和完整 JSONL；默认25阶跃、近期65个原生工具调用、首用户和近期用户、引用/配对闭包。引用文本可与邻近可归档工具组安全拆开；容量搜索受显式字符预算限制，预算不足时不截断或缩字。

普通折叠失败且原输入超过硬限时，有限 rich fallback 可将经过 profile 允许的 inline PNG/JPEG/保守静态 GIF 投射为原生用户媒体载体。必须严格 recover 等于原历史、近期至少65个工具调用仍原生、重算预算且 native validate 通过。URL/file-id/PDF/WebP/动画GIF不被自动归档；不能处理时保持原生或明确拒绝。纯 codec 的显式测试 capabilities 不是网关允许范围，也不是上游接受能力证明。

原 X-Xingchi-Compaction: after/before 回执保留；正 TURNS 或显式启用 MODE 时可用。默认关闭无须增加响应头。

## 本 PR 刻意保留的独立后续项

原 SSE/非流式终态处理、Chat ingress/egress、账号选择与语义成功粘性、原子lease、对外鉴权/Key范围、观测新字段和UI均不在此切片。Chat 的既有转换数组也经过本发送守卫，但不能据此宣称原 Chat 请求的媒体/custom/角色已完整保真。SSE/Chat 需要各自的状态契约与独立回归，不能用历史折叠测试代替。

没有真实模型、真实浏览器、生产稳定性或多worker验收；本补充不承诺原 stream/400 事故已定位或未来零失败。
