# 每日限免

每天整理 iOS / Android / 游戏限免和 TestFlight 内测，点开就能领。
公众号 MiniiOS，微信群「iOS限免推送」同步更新。

在线看：https://miniios-lang.github.io/daily-free/

## 板块

- iOS：本体限免、内购限免、兑换码（macOS 应用也收在这里，看设备标签）
- Android、游戏、TestFlight、GitHub、福利推荐
- 当天没有的板块不显示；往期点页面上方「往期日期」翻看

## 数据怎么更新

- `data.json` 按日期分批，每天一批，最新一批就是今日刊
- `collect.py` 把收集到的链接解析成条目合并进 `data.json`
- `monitor.py` 由 GitHub Actions 每小时跑一轮，检查价格、截止时间等状态有没有变

价格和名额以打开页面为准，限免随时可能结束，看到就先领。

## 本地预览

```bash
python3 -m http.server 8000
# 打开 http://localhost:8000
```
