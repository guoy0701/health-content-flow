# health-content-flow

给健康科普、健康宣教团队用的**内容生产工作流骨架**：按健康日历排选题，**只依据选定的权威资料**起草图文、口播稿和分镜，自动查引用和敏感词，走初审、复审（医学）、终审三道关，全程有防篡改审计记录，导出的发布包按《人工智能生成合成内容标识办法》和 GB 45438-2025 加好**显式标识和隐式元数据标识**。

- **只用 Python 3.9+ 标准库**，不用装依赖。
- **默认不调任何外部接口**：起草是摘取式的，直接用知识库原文并标出处。配了大模型（任何 OpenAI 兼容接口）才改写成通俗说法，改写结果过不了引用体检就退回原文。
- 视频生成、数字人口播**只做接口适配层**：内置 `MockProvider` 出渲染计划和带标识的标题卡 SVG；接可灵、即梦、腾讯智影这类商用服务时实现 `VideoProvider.render()`，账号和费用由使用方自理。
- 30 项自动测试；`sample/` 里的知识库、机构、人员都是**虚构的示例**，不是医学建议；健康日历是常见日期，以卫生健康部门当年公布为准；敏感词表只是起步清单，**不是任何监管部门的官方清单**。

## 解决什么问题

| 健康科普里常见的坑 | 这里的做法 |
|---|---|
| AI 编数字、编药名 | 每句事实必须带资料编号；句子里的数字在所引资料原文里找不到，体检直接不通过；引用了没选定或已失效的资料也不通过 |
| 写了“根治”“有效率”“无副作用” | 敏感词分 `block`（拦截）和 `warn`（提示），带原因和改写建议，词表是 CSV 可以自己加 |
| 审核走过场、事后补签 | 三道审核顺序固定、按角色授权；作者不能复审终审自己的稿；同一个人不能审两道；体检没过不能签 |
| 审完又偷偷改稿 | 签字时记下内容哈希，正文、口播稿、分镜任何一处改动，已有签字全部作废、退回待初审 |
| 审核记录被人改 | 审计日志每条带上一条的哈希，改任何一条 `audit` 都能指出断在哪一行 |
| AI 内容没加标识 | 正文首尾显式标识；口播稿首尾念标识；字幕第一条带标识；视频首个镜头标识≥2 秒、字高≥画面短边 5%，其余镜头带角标；HTML 写 `<meta name="AIGC">`，另出 `aigc_metadata.json`（附录 E 的 7 个字段，首次写入时传播方字段与生成方一致），可选用 `ReservedCode1` 存 HMAC 摘要防篡改 |
| 多个单位共用一套系统 | 按机构代码分工作区，数据、审计链互不可见，成员只能操作本机构任务 |

## 快速开始

```bash
python hcflow.py plan --from 2027-01-01 --days 120              # 健康日历 → 开稿日
python hcflow.py draft J1 --topic 世界肾脏日 --author zhang       # 限定引用起草（按标签匹配资料）
python hcflow.py draft J2 --topic 低盐饮食 --refs KB-03 --author zhao   # 指定资料
python hcflow.py check J1                                        # 引用、敏感词、AI 标识体检
python hcflow.py review J1 --as zhang --stage 1 --approve
python hcflow.py review J1 --as li --stage 2 --approve --note "医学事实核对无误"
python hcflow.py review J1 --as wang --stage 3 --approve
python hcflow.py export J1 --out out/J1 --secret 你的密钥           # 发布包
python hcflow.py audit                                           # 审计链校验
python hcflow.py stats sample/metrics.csv                        # 各渠道阅读和互动率
```

`article.md` 可以直接手改，改完重新 `check`；之前的审核签字会自动作废。

接大模型（可选）：

```bash
export HC_LLM_BASE=https://api.deepseek.com/v1  HC_LLM_KEY=...  HC_LLM_MODEL=deepseek-chat
python hcflow.py draft J3 --topic 世界肾脏日 --author zhang --llm
```

## 发布包里有什么

```
out/J1/
  article.md / article.html   正文（首尾显式标识，HTML 带 AIGC 元数据）
  voiceover.txt               口播稿（首尾念标识）
  storyboard.csv              分镜：时间、口播、字幕、画面建议、标识要求
  subtitles.srt               字幕（第一条带标识）
  video/render_plan.json      交给视频服务的渲染计划
  video/shot_XX.svg           每个镜头的标题卡（带标识，先给甲方审结构）
  aigc_metadata.json          GB 45438-2025 附录 E 隐式标识
  review_record.json          三审签字（人、时间、意见、内容哈希）
  manifest.json               每个文件的 SHA-256
```

## 文件格式

- `kb.csv`：`id, title, publisher, url, date, tags, status, excerpt`。只有 `status=approved` 的条目能被引用；`tags` 用 `|` 分隔。
- `sensitive.csv`：`word, level(block|warn), reason, suggest`。
- `calendar.csv`：`name, month, day, rule, lead_days, theme`。`rule` 写 `nth:2:thu`（第 2 个周四）或 `last:sun`（最后一个周日），固定日期留空。
- `tenant.json`：机构代码、成员和角色（`editor` / `medical` / `chief`）、显式标识文字、免责声明。

## 没做的（接真实项目时要补）

- 网页工作台和登录：现在是命令行加文件，接口都是函数，可以直接包一层 Web。
- 公众号发布：需要已认证公众号和发布接口权限，这里只导出发布包。
- 视频服务对接、数字人形象授权、多镜头合成。
- 标识规则以《人工智能生成合成内容标识办法》（2025-09-01 施行）和 GB 45438-2025 原文为准，代码里的阈值是常量，可以按原文调整。

## 许可证

MIT

## 作者

格里灰丝 · [myagilab.com](https://myagilab.com)：做 AI 落地和业务自动化。有问题欢迎提 Issue。
