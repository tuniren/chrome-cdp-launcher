# Chrome Remote CDP Launcher

该项目用于启动一个独立的 Chrome/Chromium/Edge 实例，并将 Chrome DevTools Protocol（CDP）端点提供给局域网内的 Codex 或其他自动化客户端。支持 Windows、Linux 和 macOS，仅依赖 Python 3.10 及以上版本的标准库。

## 原理

Chrome 的调试服务运行在本机 `127.0.0.1:9222`。Python 启动器在局域网地址上监听 `9223`，将 HTTP 请求和 WebSocket 连接转发到 Chrome，并把 `/json/version`、`/json/list` 返回的回环 WebSocket 地址改写为客户端可访问的地址。

```text
远程 Codex -> LAN_IP:9223 -> Python 代理 -> 127.0.0.1:9222 -> Chrome
```

采用两个端口是必要的：同一台机器的同一地址上，Chrome 与代理不能同时占用一个端口。Chrome 即使收到 `--remote-debugging-address=0.0.0.0`，在某些版本和平台上仍可能只监听回环地址，因此启动器不依赖该参数是否生效，而是固定使用本机 CDP 加显式代理。

## 一键启动

要求：Python 3.10+，以及 Chrome、Chromium 或 Edge。

Windows 可双击 `start.bat`，或在 PowerShell 中执行：

```powershell
.\start.bat
```

Linux/macOS：

```bash
chmod +x start.sh
./start.sh
```

也可以直接运行：

```bash
python chrome_remote.py
```

默认行为：

- 自动查找 Chrome、Chromium 或 Edge；
- 使用独立配置目录 `~/.chrome-codex-profile`，不污染日常浏览器配置；
- Chrome 内部 CDP 地址为 `127.0.0.1:9222`；
- 自动选择局域网 IPv4，代理端口为 `9223`；
- 退出脚本时关闭本次启动的浏览器进程。

启动成功后会输出类似结果：

```text
远程代理: http://192.168.100.10:9223
目标列表: http://192.168.100.10:9223/json/list
Browser WebSocket: ws://192.168.100.10:9223/devtools/browser/...
```

远程机器先访问以下地址验证：

```text
http://192.168.100.10:9223/json/version
http://192.168.100.10:9223/json/list
```

必须使用启动器实际输出的 IP 和端口，不能把内部端口 `9222` 与代理端口 `9223` 混用。

## Codex/CDP 客户端连接

客户端应使用 `/json/version` 中当前的 `webSocketDebuggerUrl`。浏览器每次启动后其中的 ID 都可能变化，不应写死。

例如，先取得地址：

```powershell
(Invoke-RestMethod http://192.168.100.10:9223/json/version).webSocketDebuggerUrl
```

再将结果传给支持 `--ws-endpoint` 的 CDP 客户端。若客户端支持直接配置 HTTP/CDP URL，也可使用 `http://192.168.100.10:9223`。

## 常用参数

```text
--chrome PATH          手动指定浏览器可执行文件
--chrome-port PORT     Chrome 本机端口，默认 9222
--proxy-port PORT      局域网代理端口，默认 9223
--listen-host HOST     代理监听地址，默认 auto
--public-host HOST     写入 WebSocket URL 的客户端可达地址
--profile PATH         独立用户数据目录
--url URL              启动后打开的页面
--leave-browser        退出代理后保留浏览器
--dry-run              只检查并显示配置
```

多网卡、VPN 或容器环境下，自动选择的地址可能不是远程机器可达的地址。此时显式指定：

```powershell
.\start.bat --listen-host 192.168.100.10 --public-host 192.168.100.10
```

要监听全部 IPv4 接口：

```powershell
.\start.bat --listen-host 0.0.0.0 --public-host 192.168.100.10
```

## 防火墙

CDP 等同于对浏览器的完全控制权，不应暴露到公网。建议只在可信局域网使用，并将防火墙来源限制为远程 Codex 主机 IP。

Windows 管理员 PowerShell：

```powershell
New-NetFirewallRule `
  -DisplayName "Chrome CDP Proxy 9223" `
  -Direction Inbound `
  -Action Allow `
  -Protocol TCP `
  -LocalPort 9223 `
  -RemoteAddress 192.168.100.20
```

其中 `192.168.100.20` 应替换为远程客户端 IP。删除规则：

```powershell
Remove-NetFirewallRule -DisplayName "Chrome CDP Proxy 9223"
```

Linux 使用发行版已有的防火墙工具。例如 UFW：

```bash
sudo ufw allow from 192.168.100.20 to any port 9223 proto tcp
```

macOS 首次运行时可能提示允许 Python 接收入站连接。仅应在可信网络环境中允许。

## Windows `portproxy` 备选方案

Python 代理已包含 HTTP、WebSocket 转发和地址改写，通常不需要 `netsh portproxy`。如因运维规范必须使用系统端口转发，可在管理员 PowerShell 中执行：

```powershell
netsh interface portproxy add v4tov4 `
  listenaddress=192.168.100.10 listenport=9223 `
  connectaddress=127.0.0.1 connectport=9222

New-NetFirewallRule `
  -DisplayName "Chrome DevTools 9223" `
  -Direction Inbound `
  -Protocol TCP `
  -LocalPort 9223 `
  -Action Allow `
  -RemoteAddress 192.168.100.20
```

确认和删除规则：

```powershell
netsh interface portproxy show all
netsh interface portproxy delete v4tov4 listenaddress=192.168.100.10 listenport=9223
Remove-NetFirewallRule -DisplayName "Chrome DevTools 9223"
```

注意：不能让 Python 代理与 `portproxy` 同时监听相同的 IP 和端口。`portproxy` 只做 TCP 转发，不会改写 `/json/*` 中的 WebSocket 地址，因此客户端可能仍需手动把返回地址中的 `127.0.0.1:9222` 替换为 `192.168.100.10:9223`。这也是默认推荐 Python 代理的原因。

## 故障排查

### Chrome CDP 未就绪

检查 `9222` 是否已被其他调试实例占用：

```powershell
Get-NetTCPConnection -LocalPort 9222 -ErrorAction SilentlyContinue
```

普通 Chrome 无须全部关闭；独立的 `--user-data-dir` 会创建单独实例。只有已有程序占用所选 CDP 端口时，才需要关闭对应进程或改用 `--chrome-port`。

### 本机可访问，远程不可访问

依次检查：

1. 启动输出中的监听 IP 是否为远程机器可达的网卡地址；
2. 防火墙是否放行代理端口 `9223`；
3. 两台机器之间是否存在路由、VPN、虚拟机 NAT 或企业网络隔离；
4. 从远程机器测试 TCP 端口，而不只是在 Chrome 主机本机测试。

Windows 远程测试：

```powershell
Test-NetConnection 192.168.100.10 -Port 9223
Invoke-RestMethod http://192.168.100.10:9223/json/version
```

### 安全边界

CDP 客户端可以读取页面、执行 JavaScript、访问登录态和控制浏览器。不要使用日常 Chrome profile，不要监听公网地址，不要创建对任意来源永久开放的防火墙规则。该代理不提供认证或 TLS；跨不可信网络时应使用 SSH/VPN 隧道，而不是直接开放端口。

## 测试

```bash
python -m unittest discover -s tests -v
python -m py_compile chrome_remote.py
```
