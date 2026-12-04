# weather-notifier（Python 标准库 + SQLite 版）

基于 **Python 3.9+ 标准库** 构建（**零第三方依赖**，无需 `pip install`），支持：
1. **带账号登录的 Web 设置页**：使用浏览器 `navigator.geolocation` 一键获取 GPS 定位或手动搜城市，支持账号注册/登录（`scrypt` 密码哈希 + 90 天签名 Cookie）、Bark 绑定与测试推送、网页自选监控频率（5 / 10 / 15 / 30 / 60 分钟）并展示预计月消耗，以及 iPhone「快捷指令」个人专属自动更新定位接口（`POST /api/location?token=...`）。
2. **每天 06:00 定时早报**：推送未来 3 天天气预报 + 当前生效气象灾害预警。
3. **全天突发天气监控**：结合和风天气官方实时预警（`weatheralert/v1`）、分钟级降水（`minutely/5m`）和逐小时预报（`weather/24h`），监测**下雨、下雪、雨夹雪、冰雹、冻雨、暴雨/暴雪**等天气突变，自带 SQLite（WAL 模式）状态去重、升级突破冷却提醒与夜间免打扰。
4. **7 种推送渠道开箱即用**：Bark、企业微信机器人、飞书机器人（含加签）、钉钉机器人（含加签）、Server酱、PushPlus、Telegram（支持纯 CLI 模式，无需部署网页也能用）。

---

## 一、部署前需要提前准备的内容

1. **运行环境**：Linux 服务器 / VPS / NAS（已安装 **Python 3.9+**，以及 `cron`）。
2. **和风天气（QWeather）开发者凭据**：
   * 注册 [和风天气开发者控制台](https://dev.qweather.com/)，在项目/应用设置中获取：
     * `QWEATHER_API_HOST`：你的**专属 API Host**（格式如 `xxxxxx.qweatherapi.com`，非旧版公共域名）
     * `QWEATHER_API_KEY`：你的 API Key
   * 免费版每月提供 50,000 次请求，单人每 5 分钟监控约消耗 2.6 万次/月。
3. **消息推送凭据（任选一种或多种）**：
   * 若用 **Web 设置页**：iPhone 安装 **Bark** App，准备好 Bark URL 或 Key；并准备一个**已解析到本机的 HTTPS 域名**（浏览器调用 GPS 定位必须走 HTTPS；可通过 Nginx + Cloudflare 源站证书或 Let's Encrypt 实现）。
   * 若用 **纯 CLI 后台模式（无需域名/Web）**：准备好 Bark / 企业微信 / 飞书 / 钉钉 / Server酱 / PushPlus / Telegram 中任意一种的 Key 或 Webhook。

---

## 二、AI 一键部署提示词（直接复制使用）

将下面这段提示词中的占位符替换成你自己的信息，发给你的 AI 编程助手（确保当前目录已打开 `weather-notifier`）：

```text
请帮我在当前服务器上部署 weather-notifier（目录为当前仓库根目录），我的配置如下：
- 部署模式：【选填：Web设置页 + HTTPS域名 / 仅命令行后台推送】
- 域名（若启用 Web 模式）：weather.你的域名.com（已解析到本机）
- QWEATHER_API_HOST：你的专属Host（如 xxxxxx.qweatherapi.com）
- QWEATHER_API_KEY：你的和风天气Key
- WEB_ACCESS_CODE（Web 模式用作注册邀请口令，可选）：你自定义的口令
- 默认城市与推送通道（纯命令行模式必填，Web 模式可留空）：
  - WEATHER_LOCATION：如 北京 或 101010100
  - 推送参数（如 BARK_URL / WECOM_WEBHOOK / FEISHU_WEBHOOK / DINGTALK_WEBHOOK / SERVERCHAN_KEY / PUSHPLUS_TOKEN / TELEGRAM_BOT_TOKEN+TELEGRAM_CHAT_ID）

请按以下步骤执行并验证（注意不要在输出中打印我的密钥明文）：
1. 检查 python3 版本（>=3.9）、运行 `python3 -m unittest discover -s tests -t . -v` 确认单元测试全部通过。
2. 从 `.env.example` 复制生成 `.env`，写入我提供的环境变量与密钥；如启用 Web 模式且 `WEATHER_LOCATION` 留空，确认配置校验可正常通过。
3. 如启用 Web 模式：
   - 修改 `deploy/weather-web.service` 中的路径（如项目不在 `/root/project/weather-notifier`），将其安装到 `/etc/systemd/system/weather-web.service` 并执行 `systemctl enable --now weather-web`。
   - 检查本机 `nginx` 与证书位置，参考 `deploy/nginx-weather.131133.xyz.conf` 配置我的域名反代到 `127.0.0.1:8765`，执行 `nginx -t && systemctl reload nginx`。
   - 用 `curl` 验证 `http://127.0.0.1:8765/healthz` 和 `https://我的域名/api/meta`。
4. 如为纯命令行模式，先执行 `python3 main.py test` 确认能正常收到测试消息。
5. 运行 `bash install_cron.sh` 写入每日 `06:00` 早报和每 `5` 分钟突变监控到 `crontab`，并用 `crontab -l` 确认已生效。
```

---

## 三、手动部署步骤

### 模式 A：带 Web 登录设置页（推荐有 HTTPS 域名时使用）
```bash
cd /你的路径/weather-notifier
cp .env.example .env
# 编辑 .env 填入 QWEATHER_API_HOST、QWEATHER_API_KEY 和 WEB_ACCESS_CODE（注册邀请口令）

# 1. 配置 systemd 常驻（如路径不是 /root/project/weather-notifier，请先修改 deploy/weather-web.service）
mkdir -p data
cp deploy/weather-web.service /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now weather-web

# 2. 参考 deploy/nginx-weather.131133.xyz.conf 修改域名和 SSL 证书路径后放入 Nginx 配置目录
nginx -t && systemctl reload nginx

# 3. 写入每天 06:00 早报 + 每 5 分钟突变监控（按网页用户自选频率节流）
bash install_cron.sh
```
浏览器打开 `https://你的域名` → 注册账号（输入 `WEB_ACCESS_CODE`）→ 一键获取定位 → 填入 Bark 地址并测试 → 选择监控频率并保存。

### 模式 B：无域名纯后台定时推送（无需启动 Web 服务）
```bash
cd /你的路径/weather-notifier
cp .env.example .env
# 编辑 .env 填入 QWEATHER_API_HOST、QWEATHER_API_KEY、WEATHER_LOCATION 以及任意一种推送渠道

python3 main.py test     # 发送一条实时测试消息
bash install_cron.sh     # 写入 crontab（每天 06:00 早报 + 每 5 分钟突变监控）
```

---

## 四、常用命令与测试
* `python3 main.py serve`：启动 Web 设置页面服务（默认 `127.0.0.1:8765`）
* `python3 main.py daily`：对所有已保存订阅（及 `.env` 默认配置）发送未来 3 天早报
* `python3 main.py watch`：检查天气突变与官方灾害预警
* `python3 main.py test`：测试连通性并发送测试推送
* `python3 -m unittest discover -s tests -t . -v`：运行全部单元测试
