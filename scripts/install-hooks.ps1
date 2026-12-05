#Requires -Version 5.1
<#
.SYNOPSIS
    安装本地 Git pre-push 防直推保护钩子（拦截直推 main / master）。
.DESCRIPTION
    向当前仓库的 .git/hooks/pre-push 写入纯 LF、无 BOM 的 #!/bin/sh 脚本，
    同时拦截当前在 main / master 分支执行 push，以及任何推送目标为
    refs/heads/main 或 refs/heads/master 的操作。
    兼容 Windows PowerShell 5.1 与 PowerShell 7+。
#>

[CmdletBinding()]
param()

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

# 基于脚本所在目录定位当前 Git 仓库与 hooks 目录（支持从任意目录调用）
$repoRoot = (& git -C $PSScriptRoot rev-parse --show-toplevel 2>$null)
if ($LASTEXITCODE -ne 0 -or [string]::IsNullOrWhiteSpace($repoRoot)) {
    Write-Error '当前脚本不在有效的 Git 仓库中，请在项目仓库内运行本脚本。'
    exit 1
}

$hooksDirRaw = (& git -C $PSScriptRoot rev-parse --git-path hooks 2>$null)
if ($LASTEXITCODE -ne 0 -or [string]::IsNullOrWhiteSpace($hooksDirRaw)) {
    Write-Error '无法定位 .git/hooks 目录，请检查 Git 环境是否正常。'
    exit 1
}

$hooksDirTrimmed = $hooksDirRaw.Trim()
if ([System.IO.Path]::IsPathRooted($hooksDirTrimmed)) {
    $hooksDir = [System.IO.Path]::GetFullPath($hooksDirTrimmed)
} else {
    $hooksDir = [System.IO.Path]::GetFullPath((Join-Path -Path $PSScriptRoot -ChildPath $hooksDirTrimmed))
}

if (-not (Test-Path -LiteralPath $hooksDir)) {
    New-Item -ItemType Directory -Path $hooksDir -Force | Out-Null
}

$hookPath = Join-Path -Path $hooksDir -ChildPath 'pre-push'

$hookLines = @(
    '#!/bin/sh'
    '# 防止直接推送到 main / master 主分支的本地保护钩子'
    '# 由 scripts/install-hooks.ps1 自动生成（须保持纯 LF 且无 BOM）'
    ''
    'protected_notice() {'
    "    cat >&2 <<'EOF'"
    ''
    '========================================================================'
    '[已拦截] 禁止直接推送（git push）到受保护主分支 main / master！'
    '------------------------------------------------------------------------'
    '请先切换到独立的功能或修复分支，再推送并到 GitHub 提交 Pull Request：'
    ''
    '    git switch -c feat/你的功能名'
    '    git push -u origin feat/你的功能名'
    ''
    '========================================================================'
    ''
    'EOF'
    '}'
    ''
    '# 1. 拦截：当前所在分支为 main 或 master 时的任何 push 操作'
    'current_branch=$(git symbolic-ref --short HEAD 2>/dev/null || true)'
    'case "$current_branch" in'
    '    main|master)'
    '        echo "[pre-push] 检测到当前所在分支为受保护分支: $current_branch" >&2'
    '        protected_notice'
    '        exit 1'
    '        ;;'
    'esac'
    ''
    '# 2. 拦截：任何推送目标引用为 refs/heads/main 或 refs/heads/master 的操作'
    'while IFS='' '' read -r local_ref local_sha remote_ref remote_sha || [ -n "$remote_ref" ]; do'
    '    [ -z "$remote_ref" ] && continue'
    '    case "$remote_ref" in'
    '        refs/heads/main|refs/heads/master)'
    '            echo "[pre-push] 检测到目标远端分支为受保护分支: $remote_ref（本地引用: $local_ref）" >&2'
    '            protected_notice'
    '            exit 1'
    '            ;;'
    '    esac'
    'done'
    ''
    'exit 0'
    ''
)

# 强制使用纯 LF（\n）与 UTF-8 无 BOM 写入，避免 Git Bash / sh 解析报错
$hookContent = ($hookLines -join "`n") -replace "`r`n", "`n" -replace "`r", "`n"
$utf8NoBom = New-Object System.Text.UTF8Encoding($false)
[System.IO.File]::WriteAllText($hookPath, $hookContent, $utf8NoBom)

# 在 Linux / macOS 的 PowerShell 7 下自动赋予可执行权限
if (Test-Path -Path 'Variable:IsLinux') {
    if ($IsLinux -or $IsMacOS) {
        & chmod +x $hookPath
    }
}

Write-Host "[完成] 已安装防直推保护钩子：$hookPath" -ForegroundColor Green
Write-Host '       已启用规则：禁止在 main/master 分支执行 git push，且禁止推送到 refs/heads/main 或 refs/heads/master。' -ForegroundColor Cyan
