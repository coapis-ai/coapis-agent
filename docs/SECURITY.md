# CoApis 安全模型与已知边界

> 2026-12-30 第二轮安全审计（analysis/2026-12-30-第二轮系统深度安全审计报告.md）配套文档。
> 面向部署者与二次开发者：说明信任模型、防线分层、以及**已知且接受**的残余风险。

## 信任模型

- CoApis 是**多用户共享单容器**架构：所有用户的工作区位于同一文件系统
  （`workspaces/{username}/`），后端进程以 root 运行。
- 因此**OS 级隔离缺位是已知设计边界**：用户边界完全由应用层防线承担。
  需要强隔离（每用户独立容器/VM）的部署，请在容器编排层自行实现，不在本仓库范围内。
- root-in-container 保留了运维便利（卷内文件属主一致），但配套了
  `no-new-privileges` + `cap_drop: ALL`（见 `docker/*/docker-compose.yml`），
  封死 setuid 提权与原始套接字等内核面能力。

## 防线分层（从外到内）

1. **native 轨安全三闸**（`agents/native_security_gates.py`）：monitor →
   input-guard → unified-engine；L3/L4+规则阻断，其余 shadow 放行，fail-open。
2. **统一工具守卫引擎**（`security/tool_guard/unified_engine.py`）：129 条命令
   规则 + 30 条全局规则 + 逃逸检查；路径层覆盖 shell 命令、`cwd` 参数与
   **`code_exec` 的 `code` 载荷**（内嵌绝对路径扫描，2026-12-30 起）。
3. **跨用户工作区层**（XWORKSPACE_CROSS_USER）：引用他人工作区绝对路径
   （含 `$VAR`/`~` 展开后）→ 非 admin 阻断（L4）、admin 确认（L3）。
4. **系统目录防线**（SYSDIR_PROTECTED，2026-12-30 起）：
   - 引用 `SYSTEM_DIR`（JWT 主密钥 `system/auth.json`、令牌吊销表等）→ 一律门控；
   - **写**目标落在系统根（`/app`、`/etc`、`/usr`、`/root` 等）→ 门控；
   - 处置与跨用户层一致：非 admin 阻断、admin 确认。命中即记审计日志。
5. **工具层路径白名单**（`agents/tools/_path_scope.py`）：文件类工具解析后的
   目标必须落在白名单根内（自身工作区树、用户级工作区根、目录引用、媒体目录）；
   **解析后复核**（`denied_after_resolve`）封死相对路径 `..` 与符号链接逃逸
   （2026-12-30 起，read/write/edit/append 全量覆盖）。
6. **敏感文件名守卫**（`guardians/file_guardian.py`）：`.env*`、`auth.json`、
   SSH 密钥、数据库文件等按文件名门控（确认/阻断按层级配置）。
7. **审批与确认流**：L3/L4 处置走用户确认；决策模型仅作增强，**任何防线都不
   以决策模型为前置依赖**（模型不可用时静默降级到规则路径）。

## 已知残余风险（接受项，非遗漏）

| 项 | 说明 | 缓解 |
|---|---|---|
| OS 级隔离缺位 | root 单容器，内核面逃逸（如 0day）无第二道墙 | `no-new-privileges` + `cap_drop`；强隔离部署自理 |
| 系统目录**读**侧 | 非 SYSTEM_DIR 的系统路径（如 `/etc/shadow` 之外的配置）读取仅靠敏感名单 | 敏感名单持续扩充；审计日志可追溯 |
| shell 写目标解析是启发式 | 重定向/cp/mv/tee/dd 之外的高级变形（eval、base64 管道）可能绕过 SYSDIR 写网 | 该层是安全网而非解析器；引擎规则层与审计日志兜底 |
| MCP 参数袋不深度扫描 | 跨用户层只扫顶层字符串参数与命令串，嵌套结构不扫 | 文件类工具层 schema 检查覆盖已知工具 |
| 审批疲劳 | admin 的 confirm 通道依赖人审 | 审计日志 + 规则阻断优先于确认 |

## 运维要点

- 生产部署由运维手动执行；compose 已内置 `security_opt`/`cap_drop`，重建即生效。
- 安全事件追溯：审计日志记录 block/confirm 命中（规则 ID、命令摘要、层级）。
- 新增文件类工具时**必须**走 `_path_scope` 白名单（参照 `file_io.py` 的
  `_enforce_scope` 包装），新增 shell 类能力时确认引擎规则覆盖。