# 和风天气定时早报与天气突变通知 (`weather-notifier`)

纯 Python 3 标准库实现（**零第三方依赖**，无需 `pip install`），支持：
1. **Web 设置页面（HTTPS 定位 + Bark 绑定）**：打开浏览器一键获取手机/浏览器当前定位或手动搜城市，填上 Bark Key 即可测试并保存，支持多人/多设备分别订阅。
2. **每天 06:00 定时早报**：推送未来 3 天天气预报 + 当前生效气象灾害预警。
3. **全天天气突变监控**：结合和风天气**官方天气预警（`weatheralert/v1`）**、**分钟级降水（`minutely/5m`）**和**未来数小时逐小时预报（`weather/24h`）**，在即将出现**下雨、下雪、雨夹雪、冰雹、冻雨、暴雨/暴雪**等天气时立即通知，自带状态去重、冷却防骚扰与夜间免打扰。
4. **iPhone 快捷指令位置更新接口**：`POST /api/location`，出差换城市时可自动更新定位。

---

## 快速上线（配合 `https://weather.131133.xyz` + Cloudflare 小黄云）

### 第 1 步：配置 `.env`
```bash
cd /root/project/weather-notifier
cp .env.example .env
```
编辑 `.env` 填入：
* `QWEATHER_API_HOST`：和风天气控制台分配的专属 API Host（如 `xxxxxx.qweatherapi.com`）
* `QWEATHER_API_KEY`：和风天气 API Key
* `WEB_ACCESS_CODE`：建议设置一个访问口令（公网访问 `weather.131133.xyz` 时用于保护接口不被陌生人刷额度）

### 第 2 步：启动 Web 设置页服务（systemd 常驻）
```bash
cp deploy/weather-web.service /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now weather-web
systemctl status weather-web
```
或临时调试前台运行：`python3 main.py serve`（默认监听 `127.0.0.1:8765`）。

### 第 3 步：配置 Nginx 反向代理（对接 Cloudflare 小黄云）
将 `deploy/nginx-weather.131133.xyz.conf` 放到 Nginx 配置目录（如 `/etc/nginx/conf.d/` 或 `/etc/nginx/sites-enabled/`），检查你的 Cloudflare **SSL/TLS 模式**：
* 若是 **Flexible（灵活）**：保留 80 端口反代即可。
* 若是 **Full / Full (Strict)**：在 Cloudflare 生成源服务器证书，取消 `nginx-weather.131133.xyz.conf` 中 443 块注释并填入证书路径。

重载 Nginx：
```bash
nginx -t && systemctl reload nginx
```
然后手机浏览器打开 `https://weather.131133.xyz` → 点击 **获取当前定位** → 填入 Bark Key/URL → 点击 **发送测试推送** → 点击 **保存设置**。

### 第 4 步：开启每天 06:00 早报 + 每 5 分钟突变监控
```bash
bash install_cron.sh
```

---

## 命令说明
* `python3 main.py serve`：启动 Web 设置页面服务（默认 `127.0.0.1:8765`）
* `python3 main.py daily`：对所有已保存订阅（及 `.env` 默认配置）发送未来 3 天早报
* `python3 main.py watch`：监控所有已保存位置的气象突变与官方灾害预警
* `python3 main.py test`：测试现有配置并发送测试通知

---

## 单元测试
```bash
python3 -m unittest discover -s tests -t . -v
```
