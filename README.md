# IPTV 定制直播源自动同步项目 (iptv-custom-sync)

一个纯免费、全自动的 GitHub 开源项目：每 6 小时自动拉取公开 IPv4 / IPv6 直播源，**只保留你指定的 28 个央视与卫视频道**，仅在目标频道有变化时才更新并发布为**固定不变的订阅地址**。

小米电视播放器里**只需输入一次地址**，以后无需 U 盘拷贝、无需电脑开机、无需手动更换链接。

---

## 核心特性

- **每 6 小时自动巡检**：通过 GitHub Actions 定时任务（`0 */6 * * *`）自动下载上游源。
- **严格白名单过滤**：只保留你指定的频道，其他频道（如 `CCTV5+`、`CCTV4K`、`河南卫视` 等）全部自动剔除；某个卫视若上游暂缺则自动留空跳过，一旦上游恢复则自动加上。
- **仅目标变更才更新**：基于生成列表内容的 SHA-256 哈希做对比，如果只是你不需要的频道变动，仓库和网页不会产生无效更新。
- **IPv4 / IPv6 分流生成**：自动识别直连 IP 协议类型，严格只生成 `ipv4.m3u` 和 `ipv6.m3u` 两个 M3U 播放列表文件。
- **零服务器、零 U 盘**：完全托管在 GitHub Pages（并可选配 Cloudflare Pages 实现国内电视高速稳定直连）。

---

## 默认保留频道列表（共 28 个）

- **央视频道（9 个）**：`CCTV1`、`CCTV2`、`CCTV3`、`CCTV4`、`CCTV5`、`CCTV6`、`CCTV13`、`CCTV15`、`CCTV17`
- **卫视频道（19 个）**：北京卫视、东方卫视、东南卫视、甘肃卫视、广东卫视、广西卫视、贵州卫视、海南卫视、河北卫视、湖北卫视、湖南卫视、吉林卫视、江西卫视、宁夏卫视、四川卫视、深圳卫视、云南卫视、浙江卫视、黑龙江卫视

---

## 需要准备什么账号与环境？

1. **GitHub 账号（必须，免费）**：用于托管代码、运行每 6 小时的自动同步任务，以及生成固定订阅地址（GitHub Pages）。
2. **Cloudflare 账号（强烈推荐，免费）**：中国大陆家庭宽带直连 GitHub Pages 有时会较慢或偶尔波动；绑定免费的 **Cloudflare Pages** 后，小米电视在国内可以直接高速稳定拉取订阅。
3. **本地电脑环境（可选）**：
   - 如果你直接在 GitHub 网页上传本文件夹内的文件，**本地不需要安装任何环境**。
   - 如果习惯命令行推送，本地安装 `Git` 即可；如需本地运行调试脚本，需 `Python 3.10+`（无需安装任何第三方 pip 包）。
4. **小米电视播放器（装一个即可）**：推荐 **影视仓**、**OK影视**、**TVBox**、**酷9**、**DIYP影音**、**Televizo** 或 **TiviMate**。

---

## 部署步骤（只需配置一次，永久自动运行）

### 第一步：创建 GitHub 仓库并上传项目

1. 登录 [GitHub](https://github.com/)，点击右上角 `+` -> **New repository**。
2. 仓库名填 `iptv-custom-sync`（建议设为 Public 公开仓库，这样 GitHub Actions 和 GitHub Pages 完全免费且不限时长），点击 **Create repository**。
3. 将本项目的所有文件（包括隐藏目录 `.github`）上传到该仓库：
   - **方法 A（命令行）**：在项目根目录执行：
     ```bash
     git init -b main
     git add .
     git commit -m "init: iptv-custom-sync"
     git remote add origin https://github.com/<你的用户名>/iptv-custom-sync.git
     git push -u origin main
     ```
   - **方法 B（网页上传）**：在仓库页点击 `uploading an existing file`，将文件拖入上传（注意 `.github/workflows/update-iptv.yml` 也要包含进去）。

### 第二步：开启 Actions 写入权限与 GitHub Pages

1. 进入仓库的 **Settings** -> **Actions** -> **General**：
   - 在 **Workflow permissions** 下选择 **Read and write permissions**，点击 **Save**。
2. 进入仓库的 **Settings** -> **Pages**：
   - **Build and deployment** -> **Source** 选择 **GitHub Actions**。
3. 进入仓库顶部 **Actions** 标签页，选中左侧 **Update and Deploy IPTV Playlists**，点击右侧 **Run workflow** 手动运行一次。
4. 等待约 30 秒执行完成后，访问你的订阅面板地址：
   - `https://<你的用户名>.github.io/iptv-custom-sync/`

### 第三步：（强烈推荐）接入 Cloudflare Pages 国内加速

如果小米电视直接填 `github.io` 偶尔加载慢，可免费绑定 Cloudflare Pages：

1. 登录 [Cloudflare Dashboard](https://dash.cloudflare.com/)。
2. 左侧菜单进入 **Workers & Pages** -> **Create** -> **Pages** -> **Connect to Git**。
3. 授权并选择你的 `iptv-custom-sync` 仓库，配置构建参数：
   - **Production branch**：`main`
   - **Build command**：留空不填
   - **Build output directory**：`output`
4. 点击 **Save and Deploy**。之后每当 GitHub Actions 自动提交 `output/` 更新时，Cloudflare Pages 会在几秒内自动同步。你将获得一个国内可高速访问的固定域名（如 `https://iptv-custom-sync.pages.dev/`）。

---

## 固定订阅地址说明

部署完成后，以下地址**永久不变**（把 `<域名前缀>` 换成你的 GitHub Pages 或 Cloudflare Pages 地址）：

| 用途 | 订阅地址 |
| :--- | :--- |
| IPv4 直播源 M3U | `<域名前缀>/ipv4.m3u` |
| IPv6 直播源 M3U | `<域名前缀>/ipv6.m3u` |

> **如何选择 IPv4 还是 IPv6？**
> 1. 如果你家的光猫和路由器已经开启 IPv6，优先用 `ipv6.m3u`（IPv6 直播源通常码率更高、更稳定）。
> 2. 如果不确定或家里是纯 IPv4 网络，请用 `ipv4.m3u`。

---

## 小米电视配置方法（告别遥控器打字与 U 盘）

1. 在小米电视上安装上述任意支持网络订阅的播放器（如 **影视仓 / 酷9 / DIYP影音 / TiviMate**）。
2. **手机局域网推送（免遥控器输入长网址）**：
   - 打开小米电视上的播放器设置 -> 直播源配置，通常会显示一个二维码或局域网地址（例如 `http://192.168.x.x:9978`）。
   - 用手机浏览器打开面板页面复制你的固定订阅地址（例如 `https://xxx.pages.dev/ipv4.m3u` 或 `https://xxx.pages.dev/ipv6.m3u`），扫码或打开电视显示的局域网地址粘贴提交即可。
3. 在播放器设置中确认开启 **“启动时自动更新直播源”** 或 **“自动刷新列表”**。从此以后，电视每次打开或每隔数小时都会自动同步最新可用线路，彻底实现零维护。

---

## 如何自定义频道或上游源

你不需要懂代码，直接在 GitHub 网页上点开配置文件编辑并保存即可：

- **增删想看的频道**：编辑 [`config/channels.json`](config/channels.json)，保存后会自动触发同步。
- **增删上游直播源**：编辑 [`config/sources.json`](config/sources.json)，可调整超时时间、单频道最大线路数 `max_streams_per_channel` 或添加新的 M3U/TXT 源。

---

## 许可协议

本项目基于 [MIT License](LICENSE) 开源，仅用于个人学习与公开网络流媒体整理，不存储任何音视频流内容。
