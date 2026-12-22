# easy-datacheck

[English](README.md) | 简体中文

离线分析本地数据的 Agent Skill：数据画像、规则校验、PII 检测、只读 SQL 查询、流式抽样、数据集对比（含 PSI 分布漂移）、多行错误堆栈聚类。要求 Python >= 3.9，运行和测试都只使用 Python 标准库，无第三方依赖。

Agent 使用说明见 [SKILL.md](SKILL.md)，完整参数与结果语义见 [COMMANDS.md](references/COMMANDS.md)，错误码与退出码见 [ERRORS.md](references/ERRORS.md)。本技能属于 [easy-skills 生态](https://github.com/xinghe-labs/easy-skills-hub)。

## 直接使用

克隆或复制此目录，也可直接用命令安装：

```powershell
npx skills add xinghe-labs/easy-datacheck
```

这个安装命令需要 Node.js 22.20+ 和 npm（含 `npx`）。运行 Skill 只需要 Python 3.9+，不依赖 Node.js。

### 手动下载（可选）

需要离线安装时，可用 GitHub CLI 从 [Releases](https://github.com/xinghe-labs/easy-datacheck/releases/latest) 下载：

```bash
gh release download --repo xinghe-labs/easy-datacheck --pattern "easy_datacheck-*.tar.gz" --pattern "easy_datacheck-*.whl" --pattern "SHA256SUMS.txt"
```

只保留所需文件对应的 `--pattern`；要固定版本，在 `download` 后加发布标签。

- 源码包 `easy_datacheck-<版本>.tar.gz` 用于安装 Skill。解压后将目录改名为 `easy-datacheck`，放入智能体的技能目录，保留 `SKILL.md`、`scripts/`、`references/` 的相对位置。
- wheel 只安装命令行工具，不安装 Skill；`SHA256SUMS.txt` 用于校验这两个包。GitHub 自动生成的两份 `Source code` 快照不需要下载。

## 运行

在仓库目录执行以下命令；不需要 pip 安装或构建：

```powershell
python -B scripts/easy-datacheck.py doctor --json
python -B scripts/easy-datacheck.py profile "销售.csv" --top-k 5 --json
python -B scripts/easy-datacheck.py profile "订单.xlsx" --sheet 订单 --strict-privacy --json
python -B scripts/easy-datacheck.py check "订单.csv" --rule "not_null:id" --rule "type:金额:number" --json
python -B scripts/easy-datacheck.py check "订单.xlsx" --sheet 订单 --rules rules.json --json
python -B scripts/easy-datacheck.py pii "客户.csv" --fail-on-pii --json
python -B scripts/easy-datacheck.py query "销售.csv" --group-by 地区 --agg count,sum:金额 --json
python -B scripts/easy-datacheck.py query "订单.csv" --delimiter ";" --select "id,!secret,addr_*" --json
python -B scripts/easy-datacheck.py query "订单.csv" --also "客户.jsonl" --sql "SELECT o.id, c.name FROM data o JOIN data_2 c ON c.id=o.customer_id" --json
python -B scripts/easy-datacheck.py query app.db --sql "SELECT * FROM requests LIMIT 10" --json
python -B scripts/easy-datacheck.py diff old.csv new.csv --key id --trim --ignore-case --float-tol 0.01 --json
python -B scripts/easy-datacheck.py diff old.csv new.csv --ignore-columns "updated_at,*_ts" --drift --fail-on-drift moderate --json
python -B scripts/easy-datacheck.py sample "销售.csv" --mode random --n 20 --seed 42 --json
python -B scripts/easy-datacheck.py sample "销售.csv" --mode stratified --col 地区 --n 20 --json
python -B scripts/easy-datacheck.py logs app.log.gz --level ERROR,FATAL --top 10 --json
python -B scripts/easy-datacheck.py logs - --format log --trace req-123 --top 10 --json
python -B scripts/easy-datacheck.py logs --help
```

Linux/macOS 可将 `python` 换成 `python3`。脚本可从任意工作目录运行，数据路径相对于当前工作目录解析。

也可选装全局 `easy-datacheck` 命令（运行时仍无第三方依赖，上述直接调用方式不受影响）：

```bash
python -m pip install .
easy-datacheck doctor --json
# 或安装到隔离环境：
pipx install .
```

从源码安装可能会下载构建工具。离线安装时，在下载目录运行 `python -m pip install --no-index --no-deps "easy_datacheck-<版本>-py3-none-any.whl"`，将 `<版本>` 替换为实际文件名中的版本号。全局命令建议装在隔离环境中（`pipx install .`，或 `python -m venv .venv` 后执行 `.venv/bin/python -m pip install .`）；系统级 Python 安装可能被系统策略阻止。

## 选择命令

| 命令 | 用途 |
| --- | --- |
| `profile <path>` | 推断列类型、缺失率、去重/唯一性、标准差与 p25/p75/p99、零值/负值计数、`outliers` IQR 异常计数、字符串长度、低频/高频值、值形态、建议角色和异常标记（含 `mostly_numeric`）；查看 SQLite 表/视图、主键、索引；查看日志行数和时间范围；`--strict-privacy` 隐藏值、数值范围和异常计数但保留计数（日志画像中分组样本与签名替换为 `[STRICT_PRIVACY]`） |
| `check <path>` | 按 `--rules`（JSON 文件，最大 1 MiB，读取前先检查大小）或可重复的 `--rule` 规则校验数据（`not_null`、`unique`、`max_null_rate`、`type`、`min`、`max`、`regex`、`allowed`、`required_columns`、`min_rows`、`max_rows`）；`--propose` 可从画像推断起始规则（`unique` 仅限键名形态的列，数值边界保持精确，`allowed` 的值超过 `--cell-chars` 时省略并给出警告，扫描被截断时不给边界规则）；通过退出 `0`，规则失败退出 `1`，错误退出 `2`（规则引用不存在的列属于 `invalid_rule`，并会列出可用列） |
| `pii <path>` | 检测符合 Luhn 的卡号、IBAN（MOD-97）、CN 身份证（MOD 11-2）、邮箱、电话、SSN 与 IPv4（表格单元格或日志行）；示例脱敏、标记 PII 命名字段（含 `user_email`、`address_line_1` 等带前后缀的列名）；`--max-examples 0-5`、`--strict-privacy`、`--fail-on-pii`（命中即退出 `1`） |
| `query <path>` | 执行只读 SELECT/WITH/EXPLAIN，或用筛选（`=`、`!=`、`>`、`>=`、`<`、`<=`、`~`、`!~`）、分组和聚合（`count`、`sum/avg/min/max/count:col`、`count_distinct:col`）参数查询；`--select` 支持 `!排除` 与 `*`/`?` 通配；`--also` 将额外数据挂载为 `data_2`、`data_3` 以跨文件 JOIN（需配合 `--sql`；次级 SQLite 源必须只含一张表/视图）；`--delimiter` 覆盖 CSV/TSV 分隔符；`--table` 仅适用于 SQLite 输入（文件输入的表名固定为 `data`）；可选 `--engine auto|sqlite|duckdb` |
| `diff <left> <right>` | 对比两份本地数据集的行列增减、类型变化、空值率漂移与按 `--key` 的行级变更预览（每行最多 20 个变更列，超出时 `changed_columns_truncated`）；`--trim`、`--ignore-case`、`--float-tol` 放宽值比较；`--delimiter-left`/`--delimiter-right` 指定分隔符；`--ignore-columns`（名称或 `fnmatch` 通配）从行级比较与漂移中排除列；`--drift` 计算 PSI/类别漂移（任一侧少于 100 个值时标记 `insufficient_sample`，不升级严重度），`--fail-on-drift`（any/moderate/major）在达到或超过阈值时退出 `1`；按 `--key` 的行数据超过 64 MiB 时溢写到临时 SQLite 文件而不是失败（`key_store: memory|disk`） |
| `sample <path>` | 首部、尾部、随机蓄水池抽样，或按列等额分层抽样 |
| `logs <path>` | 合并 Python、Node、Java、Go 多行堆栈并聚类，支持 Go slash/CLF 时间戳与单行 JSON 日志；`Error: ...` 堆栈行并入已打开的 ERROR/FATAL 事件；超长行只计数而不生成事件（超长行本身是新事件头时保留上一事件不变，是续行时把被打断的事件标记为 `sample_truncated`）；`logs -` 读取受限 stdin，访问日志状态码映射为严重级别，`first_error`/Java `root_cause` 概括失败点，`--trace` 输出跨级别时间线，`--also` 可合并轮转分片；默认脱敏 |
| `doctor` | 检查运行环境 |

支持 CSV、TSV、JSONL/NDJSON、JSON 数组/对象、SQLite/DB、LOG/TXT、XLSX、Parquet，以及对应的 gzip 文件（`.parquet.gz` 会解压为受限的临时快照；Parquet 需可选 `duckdb` 包，`profile`/`sample`/`diff`/`check`/`query` 均可用）。`--delimiter` 可用单个字符、`tab` 或 `\t` 覆盖 CSV/TSV 分隔符（`diff` 用 `--delimiter-left`/`--delimiter-right`）。XLSX 使用仅标准库的 ZIP/XML 读取器，单个解压 XML 条目上限 64 MiB；用 `--sheet` 选择工作表（`diff` 用 `--sheet-left`/`--sheet-right`）；表格错误单元格（`#DIV/0!`、`#N/A`）按空值读取并计入 `error_cells`。文本先检查前 64 KiB，识别 UTF-8、UTF-8 BOM、UTF-16 BOM 或 GB18030（兼容 GBK）；后续解码失败会明确报错。嵌套 JSON 值作为 JSON 文本处理，标量数组/JSONL 元素放在 `value` 列。

## CI 门禁

给 `check`、`pii` 或 `diff` 加上 `--require-complete`，避免扫描不完整时返回成功。扫描截断、坏行、输入单元格被裁剪、XLSX 错误单元格也会判不通过；按键对比还检查缺失键和重复键，启用漂移分析时还会检查样本不足或使用了近似计算。通过 `coverage_complete` 和 `coverage_issues` 区分覆盖不足与规则失败或命中。

```powershell
python -B scripts/easy-datacheck.py check "订单.xlsx" --rule "not_null:id" --rule "unique_raw:id" --require-complete --json
python -B scripts/easy-datacheck.py pii "客户.csv" --fail-on-pii --require-complete --json
python -B scripts/easy-datacheck.py diff "上期.csv" "本期.csv" --key id --strict-privacy --require-complete --json
```

按键对比保留键的原始类型和文本（如 `001` 与 `1` 不同），缺失键或重复键不参与行级匹配。高基数类别用两侧共享的哈希桶比较，并明确标记近似。PII 能识别 `客户姓名`、`家庭住址` 等常见中文列名，但零命中不等于数据已匿名化。退出码细节见 [自动化完整结果](references/ERRORS.md#complete-results-for-automation)与[错误码表](references/ERRORS.md)。

`unique_raw` 与按键对比使用同一套原值语义，旧的 `unique` 仍按归一化后的值判重。分享差异报告时，用 `diff --strict-privacy` 保留结构和统计，隐藏键、行与类别原值；它不能和 `--float-tol` 同用。

## 结果边界与安全

输出始终为 UTF-8 JSON，`--json` 显式声明此约定。成功退出码为 0；失败返回 `ok:false` 和错误代码，退出码为 2，诊断写入 stderr。`check` 例外：至少一条规则失败时退出码为 `1`，stdout 仍为 `ok:true`、`passed:false` 并按规则返回证据，stderr 保持为空。规则引用了输入中不存在的列属于 `invalid_rule`（退出 2、`ok:false`），不算规则失败；错误信息会列出可用列（超过 20 个时截断标注）。若 `--max-scan-rows` 在 JSONL/JSON 的某个键出现之前就截断了扫描，该规则不判 `invalid_rule`，而是通过 `unverified_columns` 与 `warnings` 说明，并按数据失败退出 `1`。`pii --fail-on-pii` 与 `diff --fail-on-drift` 同理：命中 PII 或漂移时退出 `1`，stdout 仍为 `ok:true`，stderr 为空。所有数据源保持只读。SQLite 文件使用 `mode=ro` 连接，并开启 `query_only`；额外的语句授权检查拒绝写入、附加数据库和 PRAGMA。DuckDB 引擎只接受只读 SELECT/WITH/EXPLAIN，拒绝 `EXPLAIN ANALYZE`、替换扫描与文件/扩展/嵌套 SQL 表函数（含带引号的函数名），禁用扩展自动安装，并在建好视图后仅允许 DuckDB 访问输入文件本身。`--table` 仅适用于 SQLite 输入，`--sheet` 仅适用于 XLSX 输入，其他组合返回 `invalid_arguments`。意外异常仍返回结构化的 `internal_error` JSON。

默认输出上限为 20,000 字符、单个字符串 200 字符、查询结果 50 行。`--max-chars` 限制包含换行在内的完整响应，裁剪后仍为合法 JSON。请检查 `truncated`、`output_truncated`、`row_count_is_exact` 等标志，不能把已扫描行数当成完整文件总数。

画像默认扫描 100,000 行，去重计数最多保留 2,048 个值；超过 4,096 个数值时，中位数和 p95 使用固定大小随机样本估算，结果会标注。文件查询默认最多导入 100,000 行（可调整至 1,000,000 行），估算内存上限为 64 MiB；超限直接失败，避免返回不完整聚合。`query --also` 的所有数据源共享同一行数/内存预算，依次载入 `data`、`data_2`… 并返回 `tables_loaded`，且必须配合 `--sql`；次级 SQLite 源必须只含一张表/视图。大数据精确查询应使用已有 SQLite 数据库。DuckDB 模式为每个数据源注册视图，遇到 XLSX 等不支持的格式返回 `unsupported_operation`（可改用 `--engine sqlite`）。SQLite 表扫描（`profile --table`、`check`、`pii`、`diff`、`sample`）没有查询计时器；`query` 与 SQLite 结构统计仍保留 5 秒期限。

`sample --n` 表示总抽样行数，分层模式按层等额分配，不代表总体比例；随机模式使用指定种子。除首部模式外，抽样需遍历数据源。日志默认最多扫描 1,000,000 行，`logs --also` 的所有分片共享同一行数上限。DuckDB 引擎约 5 秒后中断查询，CSV/TSV 输入要求 UTF-8，`.gz` SQLite/Parquet 通过临时解压快照读取。完整限制与近似统计说明见命令参考。

`check` 最多扫描 `--max-scan-rows`（默认 100,000），若扫描上限之外还有有效行则 `truncated:true`；此时规则结论仅描述已扫描范围。`unique` 用 SHA-256 摘要并受 32 MiB 预算限制，超限返回 `resource_limit`。每条失败规则最多保留 `--max-examples`（0–5，默认 3）个示例。`--max-examples 0` 或 `--strict-privacy` 会返回 `examples: []` 和 `examples_suppressed:true`；敏感命名字段仍保持 `[REDACTED]`。

日志和错误输出默认隐藏匹配到的密码、令牌、API key、URL 凭据等。`logs --no-redact` 会显示原始日志样本，只有在用户明确授权时使用。脱敏基于规则，分享结果前仍应检查。数据不上传；压缩 SQLite 会生成临时本地副本，退出后清理。

## 离线验证

```powershell
python -B -m unittest discover -s tests -v
```

参见 [Agent 场景评测](references/EVALUATION.md)（含[已记录结果](references/EVALUATION_RESULTS.md)）复测自然语言任务，或运行[性能基准](references/BENCHMARKS.md)记录耗时和进程峰值内存。

如果下面的可选工作区验证脚本存在：

```powershell
node ../scripts/verify-ecosystem.mjs --skill .
```

CI 配置覆盖 Windows、macOS、Ubuntu 以及 Python 3.9/3.11。标准库测试无需网络、账号或数据库服务；打包验证与可选 DuckDB 集成测试独立运行。源码包可作为独立技能目录使用，wheel 提供同一命令入口。参见[发布验证](references/RELEASE.md)。许可证：[MIT](LICENSE)。
