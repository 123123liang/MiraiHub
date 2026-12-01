# 接入 QuWork（DSH 二开客户端 · 双后端 · 每日签到）

> 实测日期 2026-11-30，环境 `D:\QuWork`（Electron 44.7.0，客户端 1.7.5）。
> 结论：**准入通过**，三协议原生透传；签到走另一套后端，需要账号令牌。

---

## 0. 为什么这个平台该接（对照 §0 判据）

| 判据 | 实测 |
|---|---|
| 有模型直连接口吗 | **有**。`POST https://llm.quwork.cn/v1/chat/completions`，`stream:true` 是真 SSE |
| 有独立模型目录吗 | **有**。`GET /v1/models`，返回 61 个模型（`owned_by` / `ability_tags` 齐全） |
| 需要容器 / 沙箱 / ACP 运行时吗 | **不需要**。纯 HTTP，Bearer `sk-…` |
| 客户端 tools 能真正执行吗 | **能**。上游就是 OpenAI/Anthropic 标准协议，`tools` 原样过去 |

实测一轮（deepseek-flash，8 token）：TTFB ≈ 950ms，usage 完整，
`reasoning_content` 与 Anthropic `thinking` 块都在。**不是负资产。**

---

## 1. 这个平台的真相：两条完全不同的后端

```
QuWork 客户端（D:\QuWork，DSH 二开）
  │
  ├── 模型调用 ──▶ https://llm.quwork.cn       （new-api 聚合网关，Bearer sk-…）
  │                  /v1/chat/completions  OpenAI
  │                  /v1/messages          Anthropic（原生）
  │                  /v1/responses         Responses（原生）
  │                  /v1/models
  │                  /v1/dashboard/billing/{subscription,usage}
  │
  └── 账号体系 ──▶ https://llm.rrzu.com        （人人租智能平台，Bearer access_token）
                     /api/user/client/login
                     /api/user/self
                     /api/user/refresh
                     /api/user/daily-reward/status
                     /api/user/daily-reward/claim
                     /api/user/benefit/monthly-gifts
```

**两套令牌不通用**：拿 `sk-…` 打 `/api/user/*` 得到
`401 无权进行此操作，未登录且未提供有效的认证信息`；
拿 `access_token` 打 `/v1/*` 得到 `401 Invalid token`。

> ⚠️ `llm.quwork.cn/api/status` 里 `checkin_enabled:false` 是 **new-api 自带的**
> 签到开关（另一套 `POST /api/user/checkin`）。QuWork 产品的「每日签到 +100」
> 走的是 `llm.rrzu.com` 的 `daily-reward`，**别看到 false 就以为没有签到**。

---

## 2. 端点来源（怎么找出来的，下次照这个顺序）

1. **客户端配置就是明文**：`%USERPROFILE%\.qurwork-desktop-dsh\.dsh\`
   - `.credentials.yaml` → `refs.QURIVS_LLM_API_KEY = sk-…`
   - `settings.yaml(.imported)` → `baseURL`、`X-QurWork-Env`、`X-QurWork-Version`、模型能力表
2. **账号后端不在客户端里，在远程配置里**：
   `app.asar` 里 `AuthApiClient` 的 host 由
   `https://img1.rrzuji.cn/qurvis-package/latest/quwork-desktop-api-endpoint-config.json`
   下发 → `apiBaseUrl.prod = https://llm.rrzu.com`
3. **签到端点直接读客户端源码命名**：`DAILY_REWARD_STATUS_PATH` /
   `DAILY_REWARD_CLAIM_PATH`，以及 zod schema 里的字段定义（见 §4）。

---

## 3. 凭证：一个号两套

```json
// accounts.auth_json（platform='quwork'）
{
  "token": "sk-…",              // 必填：模型调用
  "access_token": "…",          // 选填：签到 / 积分
  "access_expires_at": 0,
  "uid": "qw-<sha256(key)[:12]>",
  "phone": "",
  "points": 0,
  "base_url": "https://llm.quwork.cn/v1",
  "env": "prod",
  "version": "1.7.5"
}
```

- 只有 `sk-…` → 转发完全可用，签到返回 `supported=true / ok=false / reason=no_access_token`
- 只有 `access_token` → 签到可用，转发不可用（`/v1/*` 会 401）

`uid` 用 **key 的哈希**，所以同一个 key 反复导入/换机导入都会落到同一行账号。

---

## 4. 每日签到（上游契约，逐字段来自 zod schema）

```
GET  /api/user/daily-reward/status
  -> { can_claim: bool, claimed: bool, points: int,
       consecutive_days: int, next_refresh_at: int,
       wechat_required?: bool }

POST /api/user/daily-reward/claim
  -> { granted: bool, points: int, consecutive_days: int }
```

四个分支必须都处理对，否则每天都会误报：

| 分支 | 处理 |
|---|---|
| `claimed=true && can_claim=false` | **成功**（今日已签到，幂等） |
| `granted=false` | **成功**（服务端用后即焚，重复领取） |
| `wechat_required=true` | 失败但可读：「先去客户端绑微信」，**不重试** |
| 没有 `access_token` | `supported=true / ok=false / need_token=true`，提示绑令牌 |

> 账号后端**业务失败也回 HTTP 200**（`{"success":false,"message":"…"}`），
> 只看状态码会把「今天已签到」记成成功、把「已领过」记成失败。

定时任务：`quwork_checkin`（每天 1440 分钟，`ensure_platform_schedules` 自动补种）。
另外两条：`quwork_keepalive`（360 分钟，续账号令牌）、`quwork_refresh_quota`（60 分钟，刷美元余额）。

### 怎么拿到 `access_token`

两条路，都在 `/api/quwork/*` 下：

1. **手机号登录**（客户端同一条链）：
   `POST /api/quwork/login/code {"phone":"…"}` → `POST /api/quwork/login {"phone","code"}`，
   成功后令牌写进账号，响应里还带「每日登录赠礼」积分。
2. **粘贴令牌**：`POST /api/quwork/accounts/{id}/access-token {"access_token":"…"}`，
   先打 `/api/user/self` 验证，**验不过不入库**。

---

## 5. 额度口径：美元 / 分，两处单位不同

```
GET /v1/dashboard/billing/subscription
  hard_limit_usd: 1067.58        ← 美元（浮点）
GET /v1/dashboard/billing/usage
  total_usage: 3242              ← **0.01 美元**（整数分）= $32.42
```

账号表 `balance_remain/balance_total` 是**整数列**，所以统一存**美分**：

```
balance_remain = round(remain_usd * 100)
```

`/v1/balance` 同时给 `balance`（美元浮点）与 `balance_cents`（整数）。
把 3242 当美元算会得到「剩了负一千多」的账单 —— 这是最容易记错的一处。

---

## 6. 踩过的坑

### 6.1 `Python-urllib` 的 UA 被 WAF 回 405（最关键的一条）

同一 token、同一 URL：

```
curl（默认 UA）               -> 200
curl -A Python-urllib/3.10    -> 405（正文为空）
```

看起来像「接口换方法了」，实际是网关层 UA 规则。`core/endpoints.user_agent()`
统一发 `QuWork/1.7.5 (Windows NT 10.0; Win64; x64) wb2api`，
**所有**请求（含 `sendVerifyCode` 的表单提交）都要带。

### 6.2 数据目录名不是产品名

产品叫 `QuWork`，数据目录是 `%USERPROFILE%\.qurwork-desktop-dsh`
（`qur` 不是 `qu`），`%APPDATA%` 里只有 `@deepseek-ai\dsh-desktop`（DSH 的壳）。
按产品名找永远找不到 —— 写进 `core/paths.py` 的 `DATA_NAMES`。

### 6.3 三协议**不要**过 protocol_bridge

上游原生支持 Anthropic 与 Responses。走翻译会丢 `thinking` 块、
`encrypted_content`、`cache_*_input_tokens`。所以 `gateway.py` 里
`messages`/`responses` 直接原样透传，只有 `count_tokens` 本地估算。

### 6.4 流式必须逐行透传，不能重新拼帧

三种协议的 SSE 帧形态不同（Anthropic 有 `event:` 行，Responses 的事件名在
JSON 里）。`client.open_stream()` 逐行读：`event:`/注释/空行原样放过，
只对 `data:` 行做两件安全的事 —— 抄 `usage` 给记账、把 `model` 换回用户
请求的名字（客户端按它显示落点）。

### 6.5 客户端注入很简单（这个平台少见）

客户端启动读 `<data>/.dsh/.credentials.yaml` 的 `refs`，所以
`POST /api/quwork/accounts/{id}/inject` 只改两个键，写入前备份
`.wb2api.bak`（只备份一次）。不需要改二进制。

---

## 7. 验证（全部实测通过）

```bash
# 结构 8 项 + 运行 3 项
python admin/platform/skill/scripts/verify_platform.py --platform quwork \
    --base http://127.0.0.1:8790 --user <admin> --password <pw>

# 契约全量
python tests/test_gateway_contract.py          # PASS=186 FAIL=0
python admin/platform/skill/scripts/check_hotpath.py   # 29/29
```

实测结果（临时实例 8791，真 key）：

| 检查 | 结果 |
|---|---|
| `/v1/models` | 200，61 个模型（`owned_by` / `ability_tags` / 端点类型） |
| `/v1/chat/completions` 非流式 | 200，`model` 回显 `deepseek-flash-quwork` |
| `/v1/chat/completions` 流式 | 200 `text/event-stream`，13 帧，`ttfb≈1s` |
| `/v1/messages` | 200，原生 Anthropic（`thinking` 块） |
| `/v1/responses` | 200，原生 Responses |
| `/v1/balance` | 200，`$1034.22 / $1067.11`（分：`103422 / 106711`） |
| `usage_logs` | `platform=quwork`，ttfb/延迟/思考档位都落库 |
| 定时任务补种 | `每日签到 · QuWork` / `续签保活 · QuWork` / `刷新额度 · QuWork` |
| 签到（无令牌） | `supported=true ok=false reason=no_access_token`（不是 500/空） |

> 签到「真的领到 100 积分」这一步需要账号令牌；本机客户端只填了 `sk-…`，
> 所以自动化只验证到「无令牌时给可读原因」。绑令牌后走
> `POST /api/quwork/checkin` 即可，逻辑分支已在 §4 覆盖。
