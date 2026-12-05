# 协作开发指南（CONTRIBUTING）

本仓库采用**双人分支协作 + Pull Request 审阅**流程：严禁直接向 `main` 分支推送代码，所有改动均通过独立分支提交并在 GitHub 经 Review 后以 **Squash and merge** 合入。

---

## 双人协作四步法

### 第 1 步：克隆仓库与本地初始化（每台新电脑执行一次）

```powershell
# 1. 克隆远程仓库并进入项目目录
git clone https://github.com/Leehao0o0-g/shopify-project.git
cd shopify-project

# 2. 创建项目级 .venv 并同步全部依赖（严禁使用全局 pip install）
uv sync

# 3. 复制环境变量模板并填入本机 Shopify 店铺凭证（.env 已被严格忽略，切勿提交）
Copy-Item .env.example .env

# 4. 安装本地防误推保护钩子（自动拦截直推 main / master）
powershell -ExecutionPolicy Bypass -File .\scripts\install-hooks.ps1
```

> 本地开发与运行规范详见 [AGENTS.md](./AGENTS.md)。

---

### 第 2 步：从最新 `main` 切出 `feat/` 或 `fix/` 分支

每次开启新需求或修复 Bug 前，先确保本地 `main` 已与远端保持最新，再切出独立分支：

```powershell
# 同步最新主干
git switch main
git pull --ff-only origin main

# 按类型创建独立开发分支（功能开发用 feat/，问题修复用 fix/）
git switch -c feat/你的功能名
# 或：git switch -c fix/问题描述
```

完成代码与 SQL 视图修改后，务必在本地跑通全量离线单元测试：

```powershell
uv run pytest -v
```

---

### 第 3 步：在 Antigravity 右侧 Review / VCS 面板查 Diff 并 Commit & Push

1. 打开 Antigravity 右侧的 **Review / VCS（Source Control）面板**。
2. 逐文件审阅变更 Diff，重点确认：
   - 无 `.env`、真实令牌、`data/*.duckdb*`、`data/.token_cache.json`、`imports/*.csv` 等敏感或运行时文件混入暂存区；
   - 无本机个人绝对路径硬编码；
   - `uv run pytest -v` 全部通过。
3. 填写清晰的提交说明（推荐使用规范前缀：`feat:`、`fix:`、`docs:`、`refactor:`、`chore:`）。
4. 点击 **Commit** 提交到本地分支，再点击 **Push** 将 `feat/...` 或 `fix/...` 分支推送到远端 `origin`（如需命令行推送可执行 `git push -u origin HEAD`）。

---

### 第 4 步：GitHub 提 PR、Review、Squash and merge 与双方同步 `main`

1. 打开 GitHub 仓库页面（`https://github.com/Leehao0o0-g/shopify-project`），点击 **Compare & pull request** 创建 PR。
2. 简要填写本次改动内容与测试通过结果，指定另一位成员为 **Reviewer**。
3. Reviewer 完成代码审查并确认无误后点击 **Approve**，随后选择 **Squash and merge** 合入 `main`，并按提示删除远端已合并的临时分支。
4. **PR 合并后，双方均需立即同步本地 `main`**（减少后续开发冲突）：

```powershell
git switch main
git pull --ff-only origin main
git branch -d feat/你的功能名
```

---

## 安全与防泄密底线

- **禁止提交**：`.env`、`.env.*`（仅保留 `.env.example`）、`data/.token_cache.json`、`*.duckdb*`、`*.sqlite*`、`imports/*.csv`（仅保留 `imports/templates/*.csv`）、`data/exports/`、日志与二进制构建产物。
- **禁止绕过保护**：请勿使用 `git push --no-verify` 绕过本地防直推钩子。
- **禁止硬编码本机路径**：代码、文档与配置示例一律使用相对路径或通用占位符。
