# FAQ

## 安装

**安装依赖时报预发布版本错误？**  
openJiuwen 的传递依赖包含预发布版本，使用 uv 时加 `--prerelease=allow`
（本包源码树内 `[tool.uv]` 已默认放行）。whl 安装见
[whl 安装](../2.安装指导/whl安装.md)。

**如何选择源码 / Docker / whl？**  
见 [快速指引](../2.安装指导/快速指引.md)。简要对照：源码适合改代码；
Docker 自行 `docker build`；whl 从正式发布地址下载 **base + codesearch**
两个包，无需源码树。

**只装了 codesearch、没装 base？**  
`openjiuwen-codesearch` 依赖 `openjiuwen-search-base`。源码需
`pip install -e ../base`；whl 需同时下载安装两个 wheel；Docker 镜像构建已包含。

**能否与其他基于 openJiuwen 的产品装在同一个虚拟环境？**  
若两者锁定的框架版本不同则不能——Python 同一环境中一个发行包只能有一个版本。
请分别使用独立虚拟环境或容器。向量库层面的共存不受影响。

## 索引

**能否直接索引 GitHub / gitcode 上的远程仓库 URL？**  
不能。产品只接受**本地目录路径**（CLI 的 `--repo`、HTTP 的 `repo_path`）。
请先 `git clone` 到本机（或挂载进容器），再对该路径建索引。检索时使用的是
索引阶段的 `--collection` 名称（如 `agent_core`），不是仓库 URL。

**索引一个非 Python 仓库得到 0 个文件？**  
**当前语法切块器仅支持 Python（`.py`）**，这是产品能力范围，不是故障。
多语言可通过实现 `Chunker` 协议扩展，见
[开发指南](../4.开发指南/README.md)的扩展点一节。

**`POST /api/v1/index` 返回 403？**  
未配置 `CODESEARCH_INDEX_ROOTS`，或 `repo_path` 不在白名单内。
未配置时拒绝索引是**安全默认值**（服务不含鉴权、索引读本地盘）。
启动日志也会打印 WARNING。设置示例：

```sh
export CODESEARCH_INDEX_ROOTS="/data/repos"
```

**索引大型仓库时如何控制磁盘占用？**  
先用 `--max-files 200` 做小样索引并测量实际占用，再按比例外推。对空间敏感的
场景可加 `--no-trigram` 跳过三元组字段（该字段约为原文的 7 倍体积，是存储
主要来源），代价是失去精确子串检索能力。

**重复索引同一仓库会重复占用空间吗？**  
不会。索引按文件内容哈希去重，未变更的文件只会追加版本标签，不重复入库。
重复索引时输出中的 `reused` 计数即复用的文件数。

**索引需要 LLM API Key 吗？**  
默认稀疏索引模式不需要——稀疏向量由 Milvus 服务端的 BM25 Function 生成。
仅在启用稠密向量模式时需要 embedding 服务。

## 检索

**检索返回 `index_not_ready`？**  
该集合或该版本尚无索引数据。请先执行 `index`，并确认检索时的 `--revision`
与索引时一致（两者默认均为 `local`）。走 HTTP 使用 Retropus 时，
`/api/v1/index` 与 `/api/v1/search` 都要传 `"engine": "retropus"`
（默认为 `graph`）。

**检索结果的终止方式是什么意思？**

| 取值 | 含义 |
|---|---|
| `submitted` | 智能体主动提交结论（正常路径） |
| `stagnated` | 连续多轮检索无新增发现，提前终止并返回已有结果 |
| `max_turns` | 达到轮次上限，返回已收集的结果 |
| `no_tool_call` / `llm_error` | 模型未继续调用工具或调用异常，返回已收集的结果 |
| `index_not_ready` | 索引未就绪，未进入检索循环 |

**如何调整检索的深度与 token 开销？**  
`SearchAgentConfig` 中的 `max_turns`（轮次上限）、`stagnation_rounds`
（提前终止阈值）、`search_topk`（单次检索条数）、`retrieve_topk`（最终返回数）
共同决定检索深度与 token 消耗，见[开发指南](../4.开发指南/README.md)的配置一节。
每次检索的结果里包含 `total_input_tokens` 与 `total_output_tokens`，
可据此按所用端点的单价折算费用（结果本身不含金额）。

**能否使用本地模型或其他厂商的模型？**  
可以。须配置 `CODESEARCH_LLM_API_KEY` 与 `CODESEARCH_LLM_BASE_URL`（任意 OpenAI 兼容端点）。  
检索使用两个模型：**main**（决策）默认 `openai/gpt-5`，**filter**（逐行提取）默认 `openai/gpt-5-mini`；  
可用 `CODESEARCH_LLM_MODEL` / `CODESEARCH_FILTER_LLM_MODEL` 覆盖，或在代码里构造 `LLMSuite`。  
换 Ollama / 自建网关时请把模型名改成该端点实际支持的名字。详见
[快速上手](../3.快速上手/3.快速上手.md) 与 [安装指导 · 环境变量](../2.安装指导/README.md#环境变量)。

**如何启用 Retropus？相关环境变量有哪些？**  
安装 `pip install 'openjiuwen-codesearch[retropus]'`，并设置
`CodeSearchConfig.agent.engine = "retropus"`，或
`codesearch --engine retropus …` /
`python -m benchmarks.contextbench.runner --engine retropus`，或在 HTTP
`POST /api/v1/index` / `/api/v1/search` 请求体中传 `"engine": "retropus"`
（默认为 `graph`，不会自动启用 Retropus）。`ENGINE=` 不是环境变量。
循环与索引参数见 `CodeSearchConfig.retropus`（`MAX_ROUNDS` /
`MAX_TOOL_CALLS` / `FEAT_*` / `RETROPUS_INDEX_DIR` 等），完整表：
[retropus-agent.md](../../feature/framework/retropus-agent.md)；
模板：[`.env.example`](../../../.env.example)。LLM 凭证仍用
`CODESEARCH_LLM_API_KEY` / `CODESEARCH_LLM_BASE_URL`。Retropus 不使用 Milvus；
若同一 `collection` 已用另一后端索引过，search 会返回 409。

**Retropus 索引能否跨 CLI 进程复用？**  
可以。`codesearch --engine retropus index …` 会把 KG + BM25 写入
`RETROPUS_INDEX_DIR/<collection>/`（默认 `./output/retropus/`），随后
`codesearch --engine retropus search --collection …` 会加载该落盘缓存。
`--reset` 或改动指纹相关配置（如 `CHUNK_SIZE`）会触发重建。
设置 `RETROPUS_INDEX_DIR=""`，或在子命令前传入 `--index-dir ""`，
可将索引仅保留在当前进程的内存中。

**跑 ContextBench 报找不到目录 / clone 很慢？**  
ContextBench **不是** git submodule，产品构建、单测和流水线都不需要它。
评测时再获取：`bash scripts/fetch_contextbench.sh`，或把已有拷贝指到
`CONTEXTBENCH_DIR`（国内可把 `CONTEXTBENCH_URL` 换成可访问的镜像）。
说明见 [`third_party/README.md`](../../../third_party/README.md)。

## 运行

**服务有鉴权吗？生产怎么部署？**  
**服务本身不含鉴权。** `/api/v1/index` 读服务端本地目录，`/api/v1/search`
返回文件内容。必须配置 `CODESEARCH_INDEX_ROOTS`，并将服务放在可信网络内或
置于带访问控制的网关之后。详见
[安装指导 · 安全边界](../2.安装指导/README.md#安全边界必读)。

**报错提示证书或 SSL 相关配置缺失？**  
SDK 默认使用 certifi 提供的 CA 证书包并自动完成相关配置。使用自签证书时，
通过 `LLMConfig.ssl_cert` 指定证书路径。

**工作流报执行超时？**  
框架的工作流默认超时较短，SDK 已按运行注入 `SearchAgentConfig.time_limit_seconds`
（默认 900 秒），检索特别深的场景可调大该值。

**Linux 下 `docker ps` 提示权限不足？**  
将当前用户加入 docker 组后重新登录：`sudo usermod -aG docker $USER`。

**Docker 里直接跟 `index` 参数不生效？**  
镜像默认入口是 `codesearch-server`。CLI 须加 `--entrypoint codesearch`，
见 [Docker 安装](../2.安装指导/Docker安装.md)。
