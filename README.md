# MiraiHub 临时修复分支

这是 MiraiHub 的社区维护 fork，用于在上游完成审查和合并前提供一份可审阅的修复代码。它不是上游官方发布，也不提供经过签名的安装包。

- 上游项目：MiraiHub
- Fork：请从你使用的 fork 页面获取仓库地址。
- 分支：`fork/publication-20261209`

本分支从共同上游基线 `ea99a1e` 建立，包含候选代码中的账号调度与并发处理、星驰账号页计量和操作，以及对应测试。具体改动以该分支 Git 差异为准；与上游更新合并时可能需要解决冲突。请先在 fork 页面检查分支，再从页面提供的仓库地址获取代码。

## 源码运行

需要 64 位 Python 3.10 或更高版本。安装依赖并准备本地配置：

```bash
python -m venv .venv
# Windows PowerShell: .\.venv\Scripts\Activate.ps1
# Linux/macOS: source .venv/bin/activate
python -m pip install -r requirements.txt
```

首次运行前，先阅读 `.env.example`，在仓库外的 `.env` 中设置唯一且足够强的管理员密码、随机 JWT 密钥，以及所需数据库和平台配置。示例值不是可直接用于部署的安全配置。不要把 `.env`、数据库、账号导出、日志、密钥或设备状态提交到 Git。

```bash
python main.py
```

如需构建管理后台，在 `admin/ui` 下安装锁定依赖并构建：

```bash
cd admin/ui
npm ci
npm run build
```

该前端使用 Node.js 20.19 或更高版本。构建后回到项目根目录启动服务；首次使用或公网部署前，请核对监听地址、鉴权、数据库和反向代理配置。

## 验收边界

本分支按源代码形式提供。上游后续提交、特定平台账号、客户端版本和部署环境可能影响行为；请在隔离环境使用合成数据验证。仓库测试说明见 [BUILD.md](BUILD.md)，改动概览见 [FIXES.md](FIXES.md)。此处不宣称测试已全部通过或覆盖所有平台。

## 许可

项目许可见 [LICENSE](LICENSE)。第三方组件依其随附许可文件和上游声明使用。
