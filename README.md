# 每日限免

自己用的限免整理站，每天把 iOS / Android / 游戏的限时免费、TestFlight 内测、GitHub 开源项目攒到一个页面里，群里发链接方便点。

在线地址：https://miniios.loc.cc
越狱进展页：https://miniios.loc.cc/jb.html

公众号 MiniiOS，微信群「iOS限免推送」。

## 板块

iOS（本体限免 / 内购限免 / 兑换链接，macOS 应用也放这里，看设备标签）、Android、游戏、TestFlight、GitHub、福利推荐。当天没内容的板块不显示，往期的点页面上方「往期归档」翻。

## 怎么跑的

纯静态页 + 一堆采集脚本，挂在 GitHub Pages 上，没有服务器。

- `data.json` 按天分批，最新一批就是今日刊，往期自动归档
- `*_collect.py` 各渠道采集：oodata、AppHunt、promies、GamerPower、Play、GitHub 热门、TestFlight 等，定时由 GitHub Actions 跑
- `monitor.py` 每小时查一遍状态：本体/内购价格恢复了就划线，TestFlight 名额满没满，Steam/Epic 活动截止
- `collect.py` 手动补录，丢链接进去解析合并
- `jb_collect.py` 采集越狱工具发布和签名状态，生成 `jb.json`

采集都做了限速，别把人家站点薅秃了。

## 本地预览

```bash
python3 -m http.server 8000
# 打开 http://localhost:8000
```

价格、名额以打开页面为准，限免说没就没，看到先领。
