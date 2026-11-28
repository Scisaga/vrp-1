# 智能体本地部署指引

将下方提示词交给能在本机获取源码并运行命令的智能体。

## 通用部署提示词

```text
请在本机部署 https://github.com/Scisaga/vrp-1
按 README 执行首跑，下载缺失地图包并完成沿路规划，返回结果和工作台链接。
```

## 构建和启动

已有本地 `vrp-server` 时先检查 `/healthz`，可用则沿用其地址和数据目录。已有兼容的二进制时可直接启动。需要构建时，在仓库根目录使用支持 Rust Edition 2024 的工具链和系统编译工具运行以下命令。

```powershell
cargo build --locked --release -p vrp-server
```

在仓库根目录用 PowerShell 启动服务并检查健康状态。

```powershell
$vrpExecutable = (Resolve-Path -LiteralPath '.\target\release\vrp-server.exe').Path
$vrpArguments = @('--bind','127.0.0.1:8080',
                  '--data-dir','var/workbuddy-local','--geo-prefetch','true','--basemap-auto','true')
Start-Process -FilePath $vrpExecutable -ArgumentList $vrpArguments -WorkingDirectory (Get-Location).Path -WindowStyle Hidden
Invoke-RestMethod -Uri http://127.0.0.1:8080/healthz
```

如果服务仍在启动，稍后再请求 `/healthz`。Linux 上可用 `./target/release/vrp-server` 及相同的启动参数。重启时指向原数据目录。[服务参数](server.md)

## 用一个本地样例验收

服务就绪后，从仓库根目录用 Python 3 运行首跑命令。默认创建或复用 12 单样例。

```powershell
python scripts/workbuddy_demo.py quickstart
```

使用指定场景时追加 `--scenario-id <场景ID>`。场景尚未入库时，先导入原生 `.json` 或 `.pb`。使用其他服务地址时传入 `--base-url <服务地址>`。命令复用已有地图包或下载缺包，生成道路矩阵、求解并等待道路折线和离线底图。[路网和折线](geo-tasks.md) · [离线底图](offline-basemaps.md)

等待命令成功退出，确认 `roadPackageIds` 和 `basemapPackageId` 有值，且 `roadLegs` 大于 0。返回已安排数 `assigned`、未分配数 `unassigned`、实际道路段数 `roadLegs`、总段数 `totalLegs` 和工作台链接 `viewUrl`。

命令默认等待 600 秒。超时后按原任务号继续查询，任务失败时报告任务号和原因。

## 可选 MCP 接入

启动时加 `--mcp-origin http://127.0.0.1:8080`，再将 `http://127.0.0.1:8080/mcp` 配置为智能体的 Streamable HTTP 端点。[客户端配置、鉴权和工具用法](workbuddy-mcp.md)
