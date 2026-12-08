# easy-datakit

[English](README.md) | 简体中文

离线分析本地数据的 Agent Skill：数据画像、只读 SQL 查询、流式抽样、多行错误堆栈聚类。要求 Python >= 3.9，运行和测试都只使用 Python 标准库，无第三方依赖。

属于 [easy Agent Skills 生态](https://github.com/xinghe-labs/easy-skills-hub)。Agent 使用说明见 [SKILL.md](SKILL.md)，完整参数与结果语义见 [COMMANDS.md](references/COMMANDS.md)。

## 直接使用

克隆或复制此目录，也可通过生态命令安装：

```powershell
npx skills add xinghe-labs/easy-datakit
```

在仓库目录执行以下命令；不需要 pip 安装或构建：

```powershell
python -B scripts/easy-datakit.py doctor --json
python -B scripts/easy-datakit.py profile "销售.csv" --top-k 5 --json
python -B scripts/easy-datakit.py query "销售.csv" --group-by 地区 --agg count,sum:金额 --json
python -B scripts/easy-datakit.py query app.db --sql "SELECT * FROM requests LIMIT 10" --json
python -B scripts/easy-datakit.py sample "销售.csv" --mode random --n 20 --seed 42 --json
python -B scripts/easy-datakit.py sample "销售.csv" --mode stratified --col 地区 --n 20 --json
python -B scripts/easy-datakit.py logs app.log.gz --level ERROR,FATAL --top 10 --json
python -B scripts/easy-datakit.py logs --help
```

Linux/macOS 可将 `python` 换成 `python3`。脚本可从任意工作目录运行，数据路径相对于当前工作目录解析。

也可选装全局 `easy-datakit` 命令（运行时仍无第三方依赖，上述直接调用方式不受影响）：

```bash
pip install --no-build-isolation -e .
easy-datakit doctor --json
# 或安装到隔离环境：
pipx install .
```

## 选择命令

| 命令 | 用途 |
| --- | --- |
| `profile <path>` | 推断列类型、缺失率、去重计数、数值统计和高频值；查看 SQLite 表/视图、主键、索引；查看日志行数和时间范围 |
| `query <path>` | 执行只读 SELECT/WITH/EXPLAIN，或用筛选、分组和聚合参数查询 |
| `sample <path>` | 首部、尾部、随机蓄水池抽样，或按列等额分层抽样 |
| `logs <path>` | 合并 Python、Node、Java、Go 多行堆栈，按归一化签名聚类；默认脱敏 |
| `doctor` | 检查运行环境 |

支持 CSV、TSV、JSONL/NDJSON、JSON 数组/对象、SQLite/DB、LOG/TXT，以及对应的 gzip 文件。文本先检查前 64 KiB，识别 UTF-8、UTF-8 BOM 或 GB18030（兼容 GBK）；后续解码失败会明确报错。嵌套 JSON 值作为 JSON 文本处理，标量数组/JSONL 元素放在 `value` 列。

## 结果边界与安全

输出始终为 UTF-8 JSON，`--json` 显式声明此约定。成功退出码为 0；失败返回 `ok:false` 和错误代码，退出码为 2，诊断写入 stderr。所有数据源保持只读。SQLite 文件使用 `mode=ro` 连接，并开启 `query_only`；额外的语句授权检查拒绝写入、附加数据库和 PRAGMA。

默认输出上限为 20,000 字符、单个字符串 200 字符、查询结果 50 行。`--max-chars` 限制包含换行在内的完整响应，裁剪后仍为合法 JSON。请检查 `truncated`、`output_truncated`、`row_count_is_exact` 等标志，不能把已扫描行数当成完整文件总数。

画像默认扫描 100,000 行，去重计数最多保留 2,048 个值；超过 4,096 个数值时，中位数和 p95 使用固定大小随机样本估算，结果会标注。文件查询默认最多导入 100,000 行（可调整至 1,000,000 行），估算内存上限为 64 MiB；超限直接失败，避免返回不完整聚合。大数据精确查询应使用已有 SQLite 数据库。

`sample --n` 表示总抽样行数，分层模式按层等额分配，不代表总体比例；随机模式使用指定种子。除首部模式外，抽样需遍历数据源。日志默认最多扫描 1,000,000 行。完整限制与近似统计说明见命令参考。

日志和错误输出默认隐藏匹配到的密码、令牌、API key、URL 凭据等。`logs --no-redact` 会显示原始日志样本，只有在用户明确授权时使用。脱敏基于规则，分享结果前仍应检查。数据不上传；压缩 SQLite 会生成临时本地副本，退出后清理。

## 离线验证

```powershell
python -B -m unittest discover -s tests -v
```

如果当前仓库位于 easy 生态目录下，且相邻验证脚本存在：

```powershell
node ../scripts/verify-ecosystem.mjs --skill .
```

CI 覆盖 Windows、macOS、Ubuntu 以及 Python 3.9/3.11。测试无需网络、账号或数据库服务。本项目按独立技能目录分发，可选的 pip/pipx 入口仅作便捷封装。许可证：[MIT](LICENSE)。
