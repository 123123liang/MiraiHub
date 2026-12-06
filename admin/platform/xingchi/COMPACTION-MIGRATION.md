# 星驰无损历史折叠的配置契约

未配置或仅配置空白 TURNS 时，网关默认启用无损预算折叠，软目标仍为90，硬限仍为100。本说明只描述发送前完整原生历史的处理契约；折叠不调用旧 services.history.pack 或 tighten，关闭模式仍执行安全规范化与最终发送守卫。

默认启用不覆盖已有显式关闭设置：非正或无效的环境 TURNS 继续选择关闭回退，有效 MODE/MODE_FILE 仍优先。fold 模式按预算无损归档历史；off/shadow 模式让合法且不超过100轮的历史原样发送。超过硬限且不能安全折叠，或不能无损规范化时，明确返回422，不以删历史换成功。

| 设置 | 这条可选网关入口的行为 |
| --- | --- |
| MODE/MODE_FILE 未显式选模式，TURNS 未设或空白 | fold：默认软目标90；仍做结构/依赖/引用/硬限守卫 |
| MODE/MODE_FILE 未显式选模式，环境 TURNS 为0、负数或无效整数 | off：保留显式旧配置的关闭行为 |
| 只设正整数 TURNS | fold；TURNS 是软目标，最大100 |
| MODE=fold | 显式启用；TURNS 未设、非正或无效时目标90 |
| MODE=flatten_all | 显式 opt-in 可安全转换的完整转录；仍禁止丢记录或不透明数据猜测 |
| MODE=off 或 shadow | 不做预算折叠或拒绝后折叠重试；即使 TURNS>0 也不启用预算折叠 |
| MODE_FILE 是有效 off/fold/flatten_all/shadow 文本 | 该模式覆盖 MODE 环境变量与缺省模式选择 |
| MODE_FILE 是 JSON 对象 | 有效 mode、整数 turns（1..100）、非负整数 tail_users 各自覆盖对应环境字段；bool不作为整数 |
| JSON 只有 turns、没有有效 mode | 只覆盖目标；未显式关闭时按默认 fold 使用该目标，显式 MODE=off/shadow 或非正/无效环境 TURNS 的关闭回退仍保留 |
| 文件缺失、非法、过大或字段无效 | 对应字段逐项回落环境值，再回落该入口的安全默认值 |

compaction.env_mode 的纯 codec 与无配置网关均默认 fold/90。需要关闭预算折叠时，应显式配置 MODE=off 或 shadow，并检查 MODE_FILE 是否覆盖它；已有显式非正或无效整数环境 TURNS 仍保持关闭回退。文件缺失、空白或无效不会撤销有效的环境关闭设置。本修改不自动写部署配置。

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

原 X-Xingchi-Compaction: after/before 回执保留；默认 fold 和显式启用折叠时均可用。无正 TURNS 的 off/shadow 模式不增加该响应头。

## 账号并发默认值

每账号动态软并发起点的无配置默认值为10路，与折叠软目标90轮分别配置。XINGCHI_BASE_INFLIGHT 与已保存的 xingchi:concurrency.base_inflight 继续按原优先级生效，环境变量优先；单号 max_in_flight 覆盖、统一并发配置与绝对硬上限继续限制实际准入。此默认值变更不写入既有设置或账号记录。

## 本 PR 刻意保留的独立后续项

原 SSE/非流式终态处理、Chat ingress/egress、账号选择与语义成功粘性、原子lease、对外鉴权/Key范围、观测新字段和UI均不在此切片。Chat 的既有转换数组也经过本发送守卫，但不能据此宣称原 Chat 请求的媒体/custom/角色已完整保真。SSE/Chat 需要各自的状态契约与独立回归，不能用历史折叠测试代替。

没有真实模型、真实浏览器、生产稳定性或多worker验收；本补充不承诺原 stream/400 事故已定位或未来零失败。
