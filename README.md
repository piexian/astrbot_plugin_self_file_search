<p align="center"><img src="https://cdn.jsdelivr.net/gh/piexian/astrbot_plugin_self_file_search@360518e5526f6104f2caadd8173574e97b8429a2/logo.svg" width="128" alt="白名单搜索"></p>

# 白名单搜索

为 AstrBot 提供受白名单约束的只读文件与代码工具：文本级搜索/读取 + LSP 语义级符号/引用/定义。


## 环境要求

| 依赖 | 版本要求 |
|------|----------|
| Python | >= 3.10 |
| AstrBot | >= 4.10.4（template_list 条目配置） |
| LSP 服务器（可选） | 从系统 PATH 自动探测，如 `roslyn-language-server` / `csharp-ls` / `gopls` |

## 功能

- 6 个 LLM Tool：文本级 `self_search` / `self_read` / `self_glob` + 语义级 `self_symbols` / `self_refs` / `self_def`
- 数据源条目化配置（启用 / 名称 / 路径 / 描述），支持多源与版本戳
- 一键并入 AstrBot 自身白名单目录（工作区 / 全局技能 / 插件 skills / 临时目录）
- LSP 服务器通用加载：PATH 探测或命令覆盖，按文件发现最近项目根目录
- 服务器进程惰性启动、失败熔断、空闲自动关闭，支持 Windows 进程树清理
- 输出限长 + 分页，防止撑爆上下文
- `self_search` 可选 SQLite FTS5 trigram 索引（`search_mode=fts5`），files 按 bm25 相关性排序；索引不可用时可见降级回精确扫描

## 安装

**方式一**：在 AstrBot 插件市场搜索「白名单搜索」，点击安装。

**方式二**：插件界面右下角点击加号 → 从链接安装，输入：
```
https://github.com/piexian/astrbot_plugin_self_file_search
```

## 工具列表

### 文本级

| 工具 | 功能 |
|------|------|
| `self_search` | 搜索命中行（`content`）、文件名（`files`）或每个文件的命中数（`count`），支持正则、大小写、通配符过滤和分页。输出空间不足时优先缩减上下文。重读失败或文件变化时保留命中并标注结果不全。`files` 只记录首页实际返回的文件访问。 |
| `self_read` | 按行号读文件。`start_line` 从 1 开始，`end_line` 包含在内，负数从末尾倒数。非法范围返回错误和总行数，终点越过末尾时只返回有效部分。`path` 和 `files`（1–8 项）互斥。批量共享 `max_chars` 正文预算，单项可另设上限；结果列出失败项、未返回项和续读位置。 |
| `self_glob` | 按文件名或相对路径通配符列文件，支持逗号分隔的多个模式 |

### LSP 语义级（需要环境里有对应语言服务器）

如果要用 BasedPyright 查询 Python 符号，请在 AstrBot 运行环境中安装 BasedPyright，并在 `lsp_servers` 中添加 `py|basedpyright-langserver --stdio`。

C# 默认优先 `roslyn-language-server --stdio --autoLoadProjects`，未安装时回退 `csharp-ls`。两者都需要数据源内至少一个 `.sln`、`.csproj` 或 `.fsproj` 文件。插件不自动安装服务器；服务器可能按自身机制生成索引或缓存。

Roslyn `self_symbols` 对发起时未就绪的首次空结果等待就绪后重查一次，初始化与查询共用 90 秒预算；超时后保留初始化供后续调用复用，活动查询不参与空闲回收。

| 工具 | 功能 |
|------|------|
| `self_symbols` | 工作区符号搜索（类/方法/字段）；可选 `path` 用于选择最近项目并先打开文件建立上下文 |
| `self_refs` | 符号的全部引用（跨文件语义解析，包含声明；仅覆盖已加载项目），按 `path`/`line` 定位；建议显式传 `symbol` |
| `self_def` | 跳到符号定义处（可跨文件）；建议显式传 `symbol` |

## 参数约定

工具说明和参数 schema 会直接提供以下用法约束，不依赖额外人格提示：

- 文本条件默认按字面量匹配；含未转义 `|`、`.*`、字符类或正则转义的 pattern 需要 `is_regex=true`；零命中时工具仅对可安全拆出的字面量候选预检，复杂正则不执行预检并返回 `[搜索纠错]`，按其中的参数修改重试。
- `search_mode` 默认 `exact`（全量扫描）；`fts5` 只接受 3 字符以上的字面量、不区分大小写，`is_regex=true` 返回错误，`case_sensitive=true`、索引不可用或 pattern 过短时以 `[fts5 降级]` 回退 exact。
- `self_search` 的生效 `max_matches` 为请求值（默认 40）、管理员 `max_matches_cap`（默认 100）与硬上限 200 的最小值；`offset`/`max_matches` 按命中行（`content`）或文件（`files`/`count`）计，上下文在选定本页命中后合并，不消耗偏移。
- 翻页时请沿用结果中的 `offset` 或 `start_line`。每次调用都会重新读取文件；如果文件内容或访问频率排序发生变化，后续页面也会变化。
- 搜索和读取的总输出上限为 16000 字符，包含标题、版本戳和提示。版本戳取自数据源根目录的 `version.json`（优先 `versionText`，其次 `version`），最多 80 个字符，格式无效时省略。
- 超过 300 字符的行会标注行内截断。搜索和纠错预览保留命中附近的内容，读取和符号位置预览注明原行长度。要查看行尾，请用 `self_search` 搜索行内片段。
- `file_glob` 不含目录时匹配文件名，含目录时匹配数据源相对路径，逗号分隔多个模式；不知道路径时先用 `self_glob`，空结果先检查过滤范围。

通用示例：

- `self_search(pattern="foo|bar", is_regex=true, source="project", file_glob="src/*.py,tests/*.py")`
- `self_read(source="project", path="src/service.py", start_line=20, end_line=40)`

## 使用

### LLM 对话中使用

当用户在群里问代码问题时，AI 会自动调用对应工具。例如：

- 「搜下 ThrowMethod 在哪」→ `self_symbols`，返回 `ThrowMethod.cs:1: [enum] ThrowMethod`
- 「这个枚举哪里用到了」→ `self_refs`，跨文件列出 `AI_PlayMusic.cs:572` 等引用
- 「把 ThrowMethod.cs 给我看下」→ `self_read`


### 安全设计

- **白名单包含校验**：所有路径 `realpath` 后必须落在数据源根目录以内，拒绝绝对路径与 `..`
- **只读数据源**：全部工具不写入数据源；`search_mode=fts5` 的索引（含文件文本副本）只写在插件数据目录的 `search.sqlite3`
- **资源封顶**：单文件 8 MB、扫描 2 万文件 / 20 秒 / 命中 5000 行、输出 16K 字符，超限截断并提示
- **LSP 二次校验**：语言服务器返回的位置再过一次根目录包含检查
- **注册门控**：全部数据源停用（含 AstrBot 白名单开关）时不注册任何工具
- **schema 可移植子集**：工具参数 schema 只用各 LLM provider 都接受的交集（标量 type、无 `$ref`/`anyOf`/`format`），避免一条被拒导致整个请求 400

## 配置

在 AstrBot 管理面板的插件配置中可设置：

| 配置项 | 类型 | 默认值 | 说明 |
|--------|------|--------|------|
| `sources` | template_list | `[]` | 数据源白名单条目：启用 / 名称 / 绝对路径 / 描述 |
| `include_astrbot` | bool | `true` | 并入 AstrBot 白名单目录（`workspace` / `skills` / 各插件 skills / `tmp`），自建同名条目优先 |
| `max_matches_cap` | int | `100` | 搜索每页条目上限，非正整数配置按默认值处理 |
| `max_read_chars` | int | `32000` | 单次读取的正文预算上限，与请求 `max_chars`（默认 8000）取较小值，非法配置按默认值处理 |
| `lsp_enabled` | bool | `true` | 启用 LSP 语义工具 |
| `lsp_idle_minutes` | int | `10` | LSP 服务器空闲多久自动关闭 |
| `lsp_servers` | list | `[]` | 覆盖探测表，每项 `扩展名\|命令行`（如 `cs\|csharp-ls`） |
| `lsp_initialization` | list | `[]` | 初始化参数，每项 `服务器或扩展名\|JSON 对象`，同时用于响应 `workspace/configuration` |
| `frecency_enabled` | bool | `true` | `self_search` 的 files 模式按访问频率排序（数据存 AstrBot 插件 KV，不写本地文件） |

## 类型检查

在独立的 Python 3.12 虚拟环境中，从仓库根目录运行以下命令。AstrBot 4.30.5 仅用于解析类型。BasedPyright 使用 `basic` 模式，按 Python 3.10 检查插件源码和 `tests/`。

```bash
python -m pip install basedpyright==1.39.9 pydantic==2.14.4 mcp==1.30.0
python -m pip install --no-deps astrbot==4.30.5
basedpyright
```

## 项目结构

```
astrbot_plugin_self_file_search/
├── main.py                          # 插件入口：6 个 FunctionTool 与注册门控
├── lsp.py                           # 通用 LSP 后端：探测表 / 进程管理 / JSON-RPC
├── search_index.py                  # SQLite FTS5 trigram 索引：文件元数据 / 增量同步 / bm25 查询
├── metadata.yaml                    # 插件元数据
├── _conf_schema.json                # 插件配置 Schema
├── tests/                           # 标准库 unittest 回归测试
├── CHANGELOG.md
└── README.md
```


## 相关链接

- [AstrBot 文档](https://docs.astrbot.app/)
- [插件开发文档](https://docs.astrbot.app/dev/star/plugin-new.html)
- [fastctx](https://github.com/yc-duan/fastctx) —— 接口设计借鉴来源
- [fff](https://github.com/dmtrKovalenko/fff) —— 排序、排除语法、按查询长度缩放的弱匹配阈值思路。
- [Issues](https://github.com/piexian/astrbot_plugin_self_file_search/issues)

<div align="center">

**如果这个插件对你有帮助，请给个 ⭐ Star 支持一下！**

</div>
