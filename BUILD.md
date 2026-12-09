# 构建与测试

本页说明源码开发和本地验证方式，不表示当前分支已经通过这些命令。运行测试前请使用临时数据库、合成数据和隔离配置，避免读取部署目录、生产 `.env`、真实账号或设备状态。

## 后端

建议使用 64 位 Python 3.10 或更高版本：

```powershell
python -m venv .venv
.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
python -m pip install pytest
python -m pytest -q
```

如需复现某项改动，可按 [FIXES.md](FIXES.md) 选择相关测试文件运行。测试结果应按本机实际运行情况记录；不要把未运行的命令表述为通过。

## 管理后台

需要 Node.js 20.19 或更高版本。依赖由 `admin/ui/package-lock.json` 锁定：

```powershell
cd admin/ui
npm ci
npm run build
npm run typecheck
npm test
```

后端服务使用 `admin/ui/dist` 提供页面；修改前端后需重新构建。`dist` 是生成文件，应由构建结果产生，不要用旧构建覆盖当前源码。

## 桌面与 Android

仓库含桌面和 Android 构建脚本，但本分支说明不覆盖签名、证书、商店发布或安装包验收。构建这些目标需要平台专用工具链；签名密钥和 keystore 必须由构建者本地提供，不得提交到仓库。

## 配置与安全

- 将 `.env`、数据库、账号导出、运行日志、缓存、设备状态、签名材料和构建产物保留在仓库之外。
- 首次运行前为管理员账号和 JWT 配置独立随机值；不要将示例配置直接用于公网服务。
- 需要验证时优先使用临时目录、临时数据库和 mock 上游；不要运行会发起真实注册、签到、奖励或模型请求的流程。
- 仅将实际执行的命令和结果写入本地记录；公开说明不附个人路径、账号、日志片段或测试数据。
