# IP 配置工具（一键切换网关）

Windows 下用于**一键切换网关 / 静态 IP / DHCP** 的托盘小工具，基于 PySide6 编写。
绿色便携：配置存于 exe 同级的 `config.json`，不写注册表业务数据。

![图标预览](assets/icon_preview.png)

## 功能特性

- **一键切换**：托盘右键菜单直接点配置名即可切换，无需打开主窗口。
- **多配置管理**：可保存多套「网卡 + IP + 子网掩码 + 网关 + DNS」配置，支持新建 / 删除 / 保存。
- **自动获取（DHCP）**：内置一键 DHCP，无需填写任何字段；支持「启动时自动切换 DHCP」。
- **当前状态识别**：启动与定时轮询时读取网卡真实状态，自动高亮当前生效的配置；若为外部修改，则显示真实值并归入「当前系统（未保存）」。
- **回读校验**：切换后重新读取网卡真实状态比对，避免 netsh 返回码为 0 但实际未生效的「假成功」。
- **后台线程执行**：读取与写入均在后台线程完成，切换过程中界面与托盘不卡顿。
- **单实例守卫**：重复启动时不会产生多实例覆盖配置，而是唤醒已有窗口。
- **开机自启**：使用计划任务以最高权限登录自启（绕过 UAC 限制），可在托盘菜单开关。
- **右下角自绘提示窗**：不依赖系统 Toast 通知，系统通知被关闭时依然可用。
- **管理员权限清单**：exe 内嵌 `requireAdministrator`，避免「权限不足」导致切换失败。

## 界面与交互

- 左键点击托盘图标：打开配置界面。
- 右键托盘图标：配置列表（含「⚡ 自动获取（DHCP）」）、开机自启、启动时自动切换 DHCP、打开配置目录、退出。
- 主窗口：选择 / 新建 / 删除配置，填写网卡、IP、掩码、网关、DNS，点击「保存配置」或「应用配置」。
- IP 填写 `DHCP` 即表示自动获取地址。

## 配置文件

程序读取 exe 同级目录的 `config.json`（UTF-8），首次运行若无配置会自动提示新建。
格式示例见 [`config.example.json`](config.example.json)：

```json
{
    "内网": {
        "adapter": "以太网",
        "ip": "192.168.50.100",
        "subnet": "255.255.255.0",
        "gateway": "192.168.50.1",
        "dns": "192.168.50.1"
    },
    "DHCP": {
        "adapter": "以太网",
        "ip": "DHCP",
        "subnet": "",
        "gateway": "",
        "dns": ""
    }
}
```

> 说明：仓库中的 `config.example.json` 为脱敏示例，不包含任何真实网络信息。

## 运行环境

- Windows 10 / 11（x64）
- 修改网络配置需要管理员权限
- 源码运行需要 Python 3.10+ 与依赖（见 `requirements.txt`）

## 从源码运行

```powershell
pip install -r requirements.txt
python ip.py
```

> 源码模式不会以管理员身份运行；若需验证切换功能，请在管理员终端中执行。

## 构建

使用仓库根目录的 `ip.spec` 打包（已包含图标、资源与 `uac_admin=True`）：

```powershell
# 方式一：PowerShell 脚本
.\build.ps1

# 方式二：手动执行
pyinstaller ip.spec --noconfirm --clean
```

产物位于 `dist/ip.exe`，为单文件绿色版，可直接运行。

> 注意：必须保留 `--uac-admin`（`ip.spec` 中的 `uac_admin=True`），
> 否则 exe 以普通权限运行，切换网络会提示「权限不足」。
> 验证方法：运行一次后查看同级 `_boot.log`，其中 `admin=True` 表示提权成功。

## 生成图标

```powershell
python make_icon.py
```

会重新生成 `icon.ico` 与 `icon_preview.png`（纯 QPainter 绘制，无需 Pillow）。

## 项目结构

```
.
├── ip.py                 # 主程序（界面 / 托盘 / 配置 / 切换逻辑）
├── ip.spec               # PyInstaller 打包配置
├── make_icon.py          # 图标生成脚本
├── build.ps1             # 一键构建脚本
├── icon.ico              # 程序图标
├── config.example.json   # 脱敏配置示例
├── requirements.txt      # 依赖
└── assets/icon_preview.png
```

## 许可证

MIT License
