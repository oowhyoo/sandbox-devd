# gemini-auto (`./gauto`)

按需启停的容器化 Gemini 多会话自动确认与假死刷新守护工具。

## 常用命令

```bash
cd ~/projects/gemini-auto

# 1. 构建沙盒镜像（首次执行一次）
./gauto build

# 2. 首次登录 Google 账号（浏览器打开输出的 noVNC 链接完成登录，随后直接执行 ./gauto start 或 ./gauto stop）
./gauto login

# 3. 按需开启后台自动确认（默认最长运行 2 小时，连续 45 分钟无活动自动停机）
./gauto start
./gauto start --ttl 4h --max-tabs 6

# 4. 查看实时接管会话、思考流状态与点击统计
./gauto status
./gauto logs

# 5. 随时手动停止
./gauto stop
```
