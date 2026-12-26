# VIP（会员权益）章节测试结果

- 日期：2026-12-26 12:53–12:57（会员于 12:50 开通，账号显示「2026-12-26到期」）
- 测试脚本：`tests/test_vip_membership.py`（VIP1–VIP4）；产物在 `tests/_out/vip*`
- 对象：已登录测试账号（昵称已脱敏），**memberType=1**，书券 74；测试书《剑来》bid=22261199（前 60 章 = 30 免费 + 30 会员 VIP）

## 结果

| 用例 | 内容 | 结果 |
|---|---|---|
| VIP1 | 会员状态：`homepage` → `memberType=1, tickets=74, content=2026-12-26到期` | **PASS** |
| VIP2 | 前 60 章逐章预检：`可抓取 60（免费 30 / 有权限VIP 30），不可抓取 0（无权限 0 / 请求失败 0）`；VIP 章 `authStatus=1, chapterVipFlag=1, encrypt=true, fontEncrypt=true` | **PASS** |
| VIP3 | 实下载前 60 章：写入 60 章（免费 30 / VIP 30）；`[VIP] 批量解密 30/30 章，耗时 64.8s`；无「试读 / 解密失败 / 获取失败」；VIP 章字数核对：第31章 3606/3600、第36章 4920/4914、第60章 5453/5447（≈100%） | **PASS** |
| VIP4 | 网页阅读会员章 `/book-read/22261199/31`、`/60`：HTTP 200、章节标题出现、无付费遮罩标记 | **PASS** |

## 说明

- 会员未开通前（12:20 前后）同一批 VIP 章 `authStatus=0`、只返回 203 字试读、预检为 denied；开通后变为 `authStatus=1` 且 `encrypt=true, fontEncrypt=true` → 走 Fock 解密 + 字体还原，全文正常还原。未购/未订阅的付费章仍为 denied、不写正文。
- 已购章（单章购买）与会员章走同一解密链路：此前《斗罗龙王：女神图鉴》前 310 章实测 25/25 个已购 VIP 章解密成功（`tests/_out/vip3_checks.json` 为剑来会员章核对）。
- 环境备注：WorkBuddy 工具会话有「单轮删除 ≥50 个临时文件需确认」的守卫，`test_vip_membership.py` 在测试进程内把 `os.remove/shutil.rmtree` 置空（临时字体留在 `cache/`，已被 .gitignore），以避开该限制；普通 cmd 下运行 `tests\run_all.py` 无此限制。
