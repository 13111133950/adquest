# 阶段 7：服务化与 Demo

> **核心动作**：把已经跑通的三个出口（答 / 反问 / 拒答）包成 HTTP —— `POST /api/ask`、
> `POST /api/ask/stream`（SSE，边跑边吐真实步骤）、`GET /api/health`、`GET /api/schema`（语义层明细）、`GET /api/examples`；再配一个零外部依赖的单页，
> 让业务方不看 SQL 也能问数，最后用 Docker 一条命令起。
>
> **核心结论**：服务层只该做搬运。这一层没有「要不要放行」的开关——闸门都在 `ask()` 里，
> 所以界面能有的承诺（数据没到就拒、问不清先问、数只是上限就说）全是**下面已经保证的**，
> 不是页面写上去的文案。服务化真正的产出不是接口，是**联调时暴露的四个缺陷**（见 §五）。

## 一、端点

| 端点 | 谁用 | 返回 |
|-|-|-|
| `POST /api/ask` | 评测脚本 / 批处理 | 一次问完的结构化 `Answer`：决策、SQL、口径、行列、假设、近似提示、`card` 文本 |
| `POST /api/ask/stream` | 页面 | SSE，事件依次是 `window → select → compare? → generate → reply → validate → execute → done → answer`（拦截路径提前结束） |
| `GET /api/health` | 页面顶部 / 容器健康检查 | 快照日、可查表数、指标数、模型、检索模式（`hybrid` / `bm25-only`） |
| `GET /api/schema` | 页面顶部「语义层 20 表」 | 可暴露表（20）的字段 / 粒度 / 关联键，另给 2 张整表不暴露名单（与 `/health` 的 20 对得上） |
| `GET /api/examples` | 页面 | 七个示例问法：三种出口各两个 + 一条跨表关联（事实表 join 维表） |
| `GET /` | 人 | 单页 HTML（约 15 KB，零 CDN） |

`today` 参数默认**拒绝**（400）：允许调用方任意改时钟，等于把「今天到底有没有数据」这条结论
交出去。回放要显式开 `ADQUEST_ALLOW_REPLAY=1`，评测与演示各自决定。

## 二、流式为什么不是假的

`ask()` 新增 `on_event(kind, payload)` 钩子，事件在**真实发生的位置**触发：
闸门命中、模型返回、校验结果、执行前后。用定时器每 200 ms 吐一句「正在思考」也能骗过眼睛，
代价是「慢在哪」这个问题永远查不出来——而这次联调正是靠 `reply` 事件的 1403 ms
与 `validate/execute` 的 100 ms，才确认延迟全在模型侧。

两条边界：

1. **回调自己炸了不能拖垮查询**：`_emit` 吞掉回调异常（观测不是主链路），
   `eval/test_service.py` 有一条断言守着。
2. **没过校验的 SQL 不推给前端**：`validate` 事件只在 `ok=true` 时带 `sql`。
   拦下的 SQL 一旦露出去，演示时最容易被当成「系统给的答案」截屏。

## 三、页面做了什么、没做什么

做：需求输入 + 示例 chip（标注「正常答 / 拒答 / 反问」）→ 进度时间线（每步带毫秒）→
结果卡（答：KPI 大字或表格 + 口径 + 假设 + 近似提示 + SQL 折叠；反问：选项按钮 + 默认口径按钮；
拒答：原因 + 替代问法可点）。深链 `/?q=...` 可直接把一条问法发给别人。

**2026-12-15 试用后改版五项**：① 左上角与 tab 改名「游戏广告百晓生」，页面不再出现 adquest；
② 顶部「语义层 20 表」可点，展开 `GET /api/schema` 的字段 / 粒度 / 关联键（另列 2 张整表不暴露）；
③ 示例加一条真跑通的跨表关联「按行业名称看最近7天消耗，前十」（`mid_game_1d join dim_industry_df`，4 行）；
④ 进度时间线只在跑的时候显示，出答案后收进结果卡右上角「▸ 明细」，点击才展开；
⑤ SQL 展示按结构关键字换行 + 顶层逗号换行 + 关键字/字符串着色，字符串字面量与 `round(...,2)` 内逗号不动
（第一版正则没加 `\b`，把 `mid_buy_convert_1d` 里的 `on` 拆成了两截，已修）。
浏览器 CDP 逐项点过 10 个断言，截图 `build/shot_ui.png`。

没做（都是有意的）：

- **不做多轮会话**。反问卡的「点选项」「就按默认」是把那句话**补进原问句再问一次**，
  后端仍是单轮。做多轮要改 `ask()` 入参与整套评测方式（题库全是单轮），那是产品决策。
  代价写在界面上：点完是一次新的问法，不是「记住了上文」。
- **不在服务层改话术**。拒答说什么由 `refuse.py` 决定，服务层只把 `suggest` 原样给前端。
- **不做鉴权**。这是本地演示件，不是上线件；真上线最少要加限流与 key（见 §六）。

## 四、自测（`eval/test_service.py`，57 条，零模型调用）

| 段 | 断言什么 |
|-|-|
| A 健康 | 快照日是**真查库**得的；可查表 20 / 物理 22 分开报；检索退化成 BM25 时必须给理由；只报 `model_key` 配没配、不回显 key |
| B 五种结局 | `sql` 的行列与数值类型、`clarify` 零模型调用且带默认口径、`refuse` 原因、`invalid` 不报 500、异常兜成 `{error}` 且**不吐 traceback** |
| C SSE | 事件顺序与真实步骤一致、末尾必有 `answer`、反问路径没有 `generate` |
| D 按钮 | 每个选项 `ask_back` 补进去后**该槽位必须消失**；`dead` 选项必须仍被拦住；`accept_ask_back` 补进去必须进到出数路径 |
| E 回放 | 默认 400；开启后能把「今天」复现成拒答；日期格式错 400 |
| F 观测 | `on_event` 抛异常时取数照常完成 |
| G 页面 | 首页 200、无外链 CDN（离线演示要求） |
| H 配置 | `ADQUEST_W_VEC` 真被读：默认 0.3、设 0 就走 BM25、写错不把检索关掉；显式关掉时理由不许甩锅给 ollama |
| I 缺件 | 缺 `schema.json` / 缺 key 时**一律 503**（不是 500），`/health`、`/ask`、SSE 三条路径都要说清缺什么、指向怎么补 |

`test_clarify.py` 同步从 136 加到 **176**（新增「选项可点」护栏 39 条 + 1 条 `measure` 反例），
`test_caveat` 26、`test_refuse` 18、`test_repair` 25、`test_validator` 72+33、`test_real_intake` 28 全绿。

## 五、联调时暴露的七个缺陷（这一阶段的真实产出）

**① 「就按默认」是个按钮，不是一句文案。**
答案卡上写着「回『就按默认』我直接按这个出数」，但 `clarify` 从来没给过「默认要怎么补进问句」。
于是每个 `Hit` 加了 `accept` 字段（`跟上周比呢` → `投放消耗`），服务层据此生成 `accept_ask_back`。
自测要求：`accept` 补进去后该槽位必须真的消失——否则那句话只是安慰。

**② 反问选项点了还在问同一句。**
`_hit_measure` 只看「亏」在不在句子里，于是「哪个包最亏；按 ROI 看」还会被再问一次
「『亏』按 ROI 算吗」。按钮按下去还是同一句反问，业务方会以为系统在打转。
修法：`_hit_measure` 也走 `_strip_declared_names`（说了指标就不问）；
同时给 `Hit` 加 `dead` 标出「点了也没用」的选项（「毛利」本层算不出、「大促那几天」本身还是歧义），
界面把它们渲染成灰色说明而不是按钮。**能否消解由自测逐条验证**，不靠文案自觉。

**③ 对比类问法会被标错一段（本次最值钱的一条）。**
「跟上周比呢」的窗口是上周（`20261130–20261206`），模型把它当「本周」，
于是真正的上周被标成「上上周」——**数没错、口径错位一周**。这种错业务方看不出来，会直接拿去开会。
修法不是加一句「注意别搞错」，而是**由代码把两段日期都给出来**：
`timewin.compare_window()` 算「等长的上一段」，`prompt.build_user` 多给一行
「本期 …；上期 …」，并说明不得拿残周比完整周。
词表收紧到 `环比 / 同比 / 对比 / 跟…比 / 比上周 / 差多少`——单个「比」在中文里太常见
（占比 / 比例 / 买变比），误判会把没人要的日期塞进 prompt。
102 条题库逐条验过：**只有 r53「跟上周比呢」与 r56「怎么跟昨天差这么多」被判为对比问法**，
其余一条没误伤。

**④ 死配置：变量写进镜像，代码里没人读。**
`ADQUEST_W_VEC` 在 `Dockerfile` 的 `ENV` 和 `docker-compose.yml` 里都写着，
`app.py` 里**一次都没读**——真正决定走不走向量的只有启动时那次 ollama 探测。
后果不是「功能坏了」，而是「开关看着拨过了却没接电」：照 compose 注释把 `ADQUEST_W_VEC`
设回 0.3，容器里仍然只会是纯 BM25，而现场没人会去读 `w_vec` 的实际值。
修法：`w_vec_target()` 真读这个变量（默认 0.3、设 0 = 关闭、写错按默认、钳在 0–1），
退化的 `why` 也分开说——**变量显式关掉的，不许甩锅给 ollama 没起**。
自测 H 段 9 条守着这条（含「设 0 后运行时真走 BM25」这类断言，不只测解析函数）。

这类缺陷的共性值得记一笔：**凡是「配置」和「行为」之间隔着一层代码，就必须有一条断言穿过去**。
`docker compose config` 通过、`uv lock --check` 通过，都不会告诉你这个变量是死的。

**⑤ 镜像漏跑 `semantic/loader.py`，容器一进去就 500。**
Dockerfile 里排的是 `gen_data.py` → `load.py`，少了生成 `build/schema.json` 那一步。
本机之所以永远看不见：那个文件早就在磁盘上，`load_schema()` 一次都没抛过。
更麻烦的是它抛的是 `SystemExit`（继承 `BaseException`），而服务层写的是 `except Exception`
——**兜不住**，于是请求穿透成 `Internal Server Error` + 一屏 traceback，页面上什么都读不出来。
两处都修：Dockerfile 补齐三步顺序；`/health`、`/ask`、SSE 三条路径显式接住 `SystemExit`，
一律 **503** 并说清「缺什么、怎么补」（缺件是部署没齐，不是这条问不出来，所以不用 500）。
`/health` 这条还刻意**不用 200 + `ok:false`**：容器的 `HEALTHCHECK` 只看状态码，
返回 200 会让「镜像里没库」显示成 healthy，比报错更难查。

**⑥ 容器默认 UTC，中国的 0–8 点「今天」少一天。**
`timewin.py` 用 `datetime.now()`，镜像里没有 `TZ`，于是拒绝理由写成「今天（20261214）的数据还没到」，
而用户手机上明明是 15 号。行为没错（两个日期都该拒），但**说法错了一天**——这类错最容易被当成系统不靠谱。
修法：compose 里钉 `TZ: Asia/Shanghai`（`python:3.12-slim` 自带 zoneinfo，不用装 tzdata）。

**⑦ compose 没接 `config/.env`，「一键起」实际是两步。**
密钥原本只从宿主 shell 的 `${DASHSCOPE_API_KEY}` 取，而它躺在 `config/.env` 里、且被 `.dockerignore` 挡在镜像外。
直接 `docker compose up` 的结果是：容器健康、页面能开、**一问就缺 key**。
改用 `env_file: config/.env`（`required: false`，没有该文件也能起）。
顺带一个隐坑：`.env` 里若写 `OLLAMA_BASE=127.0.0.1:11434`，进容器后指的是**容器自己**，
按注释把 `w_vec` 开回 0.3 也一定连不上——compose 里显式改成 `host.docker.internal` 并加 `extra_hosts`。

## 六、Docker（已验，2026-12-15）

`Dockerfile` 在构建时自己造数 + 建库 + 生成语义层，三步顺序不能换：

```bash
docker compose up --build          # → http://127.0.0.1:8000
```

| 验证项 | 实测 |
|-|-|
| 构建 | `docker compose up --build -d` **30 s**（基础镜像已缓存时），三步 RUN 全过，镜像 `adquest:0.7.0` |
| 容器状态 | `Up (healthy)`，`HEALTHCHECK` 真打 `/api/health` |
| `/api/health` | `data_as_of 20261212 / tables 20 / tables_total 22 / metrics 31 / model_key true / bm25-only` |
| 答 | 「最近7天消耗是多少」→ **1935737.19**（1418 ms，`dt between '20261206' and '20261212'`） |
| 拒 | 「今天消耗多少」→「今天（20261215）的数据还没到，库里最新只到 20261212」 |
| 反问 | 「跟上周比呢」→ 3 个选项 + 「就按默认」 |
| SSE | 「跟上周比呢；投放消耗」→ `window → select → compare(20261130–20261206 / 20261123–20261129) → generate → reply(2647ms) → validate(ok) → execute → done → answer`，值 **1930717.72 / 1907654.82** |

镜像里**没有 ollama**，所以 `ADQUEST_W_VEC=0`：检索退到纯 BM25，
`/api/health` 与页面都会明说 `bm25-only`（阶段 2 实测混合 vs BM25 是 0.991 vs 0.955 的召回差，
不说明的话「查不到表」会被当成模型不行）。退化的只是**召回方式、不是口径**——
本机 `ADQUEST_W_VEC=0` 的实例与容器给出同一个值 1935737.19。宿主机有 ollama 时改回 0.3 即可
（`OLLAMA_BASE` 已默认指向 `host.docker.internal`）。

> **构建需要能拉到 `python:3.12-slim`**。这台机器的 Docker 没有配 registry mirror，
> 直连 Docker Hub 是超时的（IPv6 那条路不通）；本次用 `docker.1panel.live/library/python:3.12-slim`
> 拉下来再 `docker tag` 成标准名，Dockerfile 本身保持标准写法。别人在内网构建也可能撞同一堵墙。

## 七、接口示例

```bash
curl -s -X POST localhost:8000/api/ask -H 'Content-Type: application/json' \
  -d '{"question":"最近7天消耗是多少"}'
# → {"decision":"sql","sql":"select round(sum(ad_cost), 2) ...","rows":[[1935737.19]], ...}

curl -N -X POST localhost:8000/api/ask/stream -H 'Content-Type: application/json' \
  -d '{"question":"跟上周比呢"}'
# → event: clarify → 槽位 followup，带 3 个选项 + 默认口径
```
