# 每日限免

给微信群做的限免页，省得每天在群里刷屏发链接。

https://miniios.loc.cc

iOS / Android / 游戏限免、TestFlight 内测、GitHub 开源，每天自动更新。往期的点「往期归档」。

公众号 MiniiOS，群是「iOS限免推送」。

## 结构

没啥复杂的，静态页 + Python 脚本，GitHub Pages 托管，Actions 定时跑采集。

- data.json 存每天的数据
- 各种 *_collect.py 抓各个渠道
- monitor.py 每小时检查价格和名额，恢复原价的自动划线
- jb.html 是越狱进展，数据在 jb.json

本地看：`python3 -m http.server 8000`

限免过期不候，看到先领，价格以商店页面为准。
