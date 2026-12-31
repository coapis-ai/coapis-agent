# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/),
and this project adheres to [Semantic Versioning](https://semver.org/).

## [v2.0.2] - 2026-12-31

> Patch release on top of v2.0.1. Themes: **cron resilience, console push hardening, channel-plugin contract layer (Phase A), docs refresh**.

### Fixed

- **Cron schedulers survive restarts** — per-workspace cron schedulers are prewarmed at boot for workspaces with enabled jobs (they used to start lazily on the first API/chat touch, so a restart silently killed every schedule; missed fires are not backfilled). Escape hatch: `COAPIS_CRON_PREWARM=0`.
- **Durable console push outbox** — the 60s in-memory push window is replaced by a durable outbox file; messages stay pending until consumed (GC'd after 7 days) and survive restarts.
- **Paced push delivery + session ownership gate** — poll delivery drains with a cap (default 4 per poll, `COAPIS_CONSOLE_PUSH_DELIVER_LIMIT`) instead of silently dropping messages beyond the frontend display cap; the client-supplied `session_id` is validated against the caller (own console handle / own chat / admin) and fails closed with logging.

### Added

- **Channel-plugin contract layer (Phase A)** — closed-object `channel.json` descriptor validation, driver-SDK delivery semantics (three-state `DeliveryState`, definitive-vs-unknown `ChannelDeliveryError`, versioned `ReplyTarget`, `ChannelPluginAdapter` over `BaseChannel`), catalog discovery covering all 16 built-in channels plus custom channels, and a descriptor-driven identity-conflict pre-check wired into workspace startup (advisory). Pilot descriptors: wecom / dingtalk / feishu / console; 66 new tests.
- **Cron job detail drawer** — read-only drawer wiring the existing detail/state and history endpoints; edit/delete unblocked for enabled jobs; typed `CronJobStateView` + `getCronJobHistory` API; zh/en/ja/ru keys; 14 regression tests.

### Docs

- README: clickable language toggle, dynamic version badge; API release reference corrected to v2.0.0.
- Help docs: corrected repository and container names, neutralized backup section.

## [v2.0.1] - 2026-12-31

> Patch release on top of v2.0.0. Themes: **2026-12-30 security-audit remediation (P0-P2), native approval flow, game-location CSP follow-up**.

### Security

- **Audit remediation (P0-P2)** — file/shell tools re-check scope after path resolution (closes symlink and relative-path bypasses); cross-workspace escalation guard plus cwd scope defense-in-depth; `$VAR`/`${VAR}` expanded before shell extraction and executable payloads scanned for embedded absolute paths; the `/api` prefix normalized so user-isolation and admin-role gates fire on real routes; per-user credential epoch — a password change now invalidates previously issued tokens.
- **Guard hardening** — content-security input gates require `security:read` / `security:write` permission bits on all seven routes; `/approval/list` restricted to admin; the native three-gate honors the `access_control.enabled` master toggle; skill-scanner settings read/write the config the runtime actually loads; reads on sensitive paths (`.env`, ssh keys, `/etc/shadow`) now require approval, and ownerless system-dir writes / cross-workspace actions fail closed instead of open.
- **Native approval flow (W2.4)** — high-risk commands (confirm L3/L4) route to the approval dialog (WeCom card / console ApprovalCard / `/approve` / `/deny`) instead of a hard block; timeout and `/stop` auto-deny and persist to the ledger; pump failure falls back closed.
- **nginx / compose hardening** — query strings redacted from access logs (SSE/preview URLs carried `?token=`), a conservative CSP added, `no-new-privileges` + `cap_drop ALL` with capability trim; new `docs/SECURITY.md`.

### Fixed

- **Skills** — `ensure_skills_initialized` no longer resurrects a deleted workspace (zombie `skill.json` / lock residue behind GC of ephemeral run spaces).
- **Game-location CSP** — relaxed `Content-Security-Policy` for the Cocos (`/rabbit/cocos/`) and CrazyElem (`/crazyelem/`) locations so their engines initialize; the strict `script-src 'self'` shipped in v2.0.0 caused white/black screens.

### Changed

- **UI** — ResponseStepsFold auto-collapses when the closing text lands or the run reaches a terminal state; history loads collapsed without flicker; manual toggles are respected.

### CI

- Backend CI installs the `documents` extra so the doc-reader / converter test suite runs (matches the full-image stack).

## [v2.0.0] - 2026-12-30

> Shipped as v2.0.0 on 2026-12-30. Themes: **external CoApis API v1, progress-card contract, upload interaction contract locks, unified extension install center (dep_hub)**.

### Added

- **CoApis API v1 (W1–W3)** — OpenAI-compatible `POST /api/coapisapi/v1/chat/completions` (streaming SSE / non-streaming), task interruption via `chat/stop`, usage query, file upload; `X-API-Key` auth plus dual-identity modes (mode A: bring-your-own key / mode B: external user binding); allowlists, quotas, rate limits, cached-token metering; admin key-management page (`/api/admin/open-keys`). Deep review fixed five confirmed defects.
- Manual scene ordering (`sort_order`) plus scene ID renaming with reference cascades (batch 2).
- Files delivered via body citations are automatically recorded in the resource ledger (`finalize_file_citations`).
- Experience governance batches 1+2, intent-anchor batch 1, trigger debuggability.

### Changed

- agentscope 2.x native path (B5b, additive): new `CoApisAgentNative` skeleton, reversible unloading of native Msg blocks, thinking spend extracted into native `ThinkingBudgetMiddleware`, business assembly extracted into `CoApisBusinessMixin` (react_agent slimmed).
- Sidebar collapse toggle extracted into a component; contract tests completed.

### Fixed

- **Progress-card P0 contract** — delivery freshness, goal-deviation archiving, citation gate, empty fallback outcome; end-of-turn plan retirement (written to history, no longer masquerading as the current plan); progress cards de-log-styled (coarse delivery prompts + backfilled semantic names + zombie plan cleanup); stalled plans converge to approval instead of a dead end, plus an evidence bar for empty talk on done steps.
- **First-pick image upload contract lock** — the first image selection succeeds without re-prompting (locked by contract test); removed the redundant programmatic click on the upload menu row.
- Media and attachments — 404 on historical image direct links (`toDisplayUrl` /api/ branch off-by-one); inbound media parts normalized and sanitized; guard-hint history serialization filtered at a single point.
- Sessions and memory — background compression only rewrites the session when memory actually changed (fixes history being overwritten and lost); reasoning completion guard now emits the completed event (fixes thinking cards never collapsing); ledger search carries date labels, HINT temporary messages are not persisted, attachment Q&A writes to the ledger in real time; resource ledger vocabulary unified (ref→path) fixing double-display broken links, plus upload attachment round numbering and interruption-marker wiring.
- Security — tool_guard runtime config self-heals from staleness; chained commands graded per segment, navigation commands transparent, L0 allowlist expanded, base-output hygiene v2.
- Loop hard-stop now uses the dual condition "repeated ∧ no progress" (fingerprint includes ThinkingBlock).
- Migration 0034 — missing columns on forked tables added, subquery-derived-table alias compatible with enterprise PG; coapis-api PG type-landmine fix (SQLite float writes colliding with timestamptz/uuid columns).
- nginx — SPA fallback HTML now carries no-cache headers, curing the stale-bundle recurrence root.
- Session list now locates the current session for positioning and filters heartbeat sessions.

## [v1.3.0] - 2026-11-25 → [v1.3.13] - 2026-12-11

> Covers 76 commits from v1.2.56 → v1.3.13. Themes: **agentscope 2.x compatibility layer, scene playbook-ification, media pipeline, dependency governance**.

### Added

- **agentscope 2.x compatibility layer (as2 series)** — vendored the v1 ReAct kernel and got imports working on 2.0.12; B3 compatibility layer converged (1.x/2.x dual rulers all green); pipeline streaming interface, `ToolUseBlock` field-mapping adaptation, MCP shim and event-stream import chain wired; 2.0.12 tool-execution chain and dirty-history-block reads converged.
- **47 six-section scene playbooks** built in, overriding the system prompt by version stamp at startup; scenes can bind knowledge bases / MCP / models; read-only health dashboard merged into "Settings → Scene management".
- Platform base rules injected at runtime (referenced, not copied).
- `resource_search(kb)` reserves a semantic-retrieval injection point.

### Fixed

- **Media pipeline** — `file://` images converted to data: URIs (fixes ValidationError crash on any message with an image); base64 persistence appends suffix by magic bytes (fixes image tools rejecting files); inbound attachment bare paths sanitized at a single point (fixes whole-session blowup from attachments without a `file://` header); Chinese-filename preview 500 (Content-Disposition encoded per RFC 5987); conversion foolproofing (binary sources intercepted upfront).
- **web_search** — free backend restored (direct Bing + mirror fallback), hardened in a second round.
- **Security** — shell side-effect detection pushed down to content level (out-of-bounds writes no longer pass in bulk); skill scanner completes file-type attribution; PyPDF2 replaced with pypdf (CVE-2023-36464) plus a CI dependency-audit gate.
- **Progress cards** — completion now goes through the proper notebook channel (fixes steps that can't be checked off / progress bar stuck on old state); fallback step names carry the user's question phrase; auto-backfilled step names are LLM-generated semantically, falling back to templates on failure.
- **Dependency governance** — fixed dead dependency declarations and landed a version baseline manifest; filled in implicit dependencies and locked "what is promised must install" as a guard test; stripped the recurring BOM from requirements.txt.
- Migration 0031 reads existing columns per dialect before adding (PG no longer fails startup on PRAGMA).
- Usage accounting now records user identity and streaming completion; illegal input on console/chat converged from HTTP 500 to 400.

## [v1.2.1] - 2026-10-22 → [v1.2.56] - 2026-11-23

> Covers 145 commits. Themes: **execution plan board, resource and knowledge sedimentation, decision-model slotting, governance and audit convergence**.

### Added

- **Execution plan board** — multiple plans persist, step results visible, no cross-session bleed; plan completion state survives restarts; multi-step tasks genuinely grow a plan.
- **Resource management (v20/v25)** — category registry plus ledger category column plus rescan wiring; this-round resources merged (ledger ∪ collectors under one ruler); resource-bar toggle converged into a chip.
- **Community-edition knowledge sedimentation v3** — real-source SQLite ledger plus file projection plus shared promotion.
- **Decision-model slotting (v15/v16)** — the decision model becomes the sixth slot, model list owned by users; plan-review role `plan_review` landed and wired into the main chain; judgment hub v15 converged.

### Fixed

- Governance and audit — tool interceptions no longer lie about success in history replay; audit-log endpoints moved from raw SQL to repository seams (both-edition 500s fixed); approver self-approval graded by ruling; scene-preference endpoint validates its own token.
- Context and memory — window converged on measured evidence (declared values no longer decide whether a request is sent); agent and dream share the same memory backend (reconnecting the long-term memory chain); nightly sweep covers sub-agent tool_results cache directories.
- Community / enterprise boundary — community edition blocks enterprise message-stats polling; version endpoint returns edition; repository-choice criterion changed to "version + repository capability" (curing treating a SQLite repo as a PG repo).
- Left-column history sessions no longer vanish wholesale (openability decision moved before pagination); session usage view no longer queries columns that don't exist in the DB.

## [v1.2.0] - 2026-10-22

> Covers 55 commits from v1.1.0 → v1.2.0. Themes: **make agents run stably in real workspaces, find their own outputs, and stop suffocating on their own overhead**.

### Added · Session resources and "My Space"

- **Session reference and output direct links (B0–B5)** — files read/written by the agent in chat are directly clickable and previewable in the session resource bar; collection goes through a single post_acting point, presentation in three layers (output card / collapsible resource bar / session drawer).
- **Preview privilege-escalation P0 convergence** — the preview endpoint previously could read any file (measured 200 on `etc/passwd`); now rejected per workspace boundary (403).
- **My Space directories planned by the system** — `files/{YYYY-MM}/{date}_{task-name}/`, the write path has a single insertion point; directories are no longer invented ad hoc by the model and are not backfilled across months.
- **Ledger follows files** — title fallback (empty titles 94 → 0), ledger migrates with moved files (session references moved along), soft-delete after missing for two-plus inspection cycles (no more dead links); iron rule unchanged: no path deletes filesystem files.
- Resource cascade and media-type recognition in the chat input area; navigation containers no longer treated as "files" in cascade selection.
- Removed the Seafile backend; My Space unified on the local file service plus search.
- Image thumbnail duplication and 404 fixes (unified `toDisplayUrl` semantics plus filename dedup); user-message media blocks persisted.

### Added · Context budget and compression (the robustness main battlefield)

- **Window truth source consumed** — context window takes the model's self-reported value; every model request has a timeout; `max_input_length` demoted to explicit override/fallback.
- **Compression changed to sharded map-reduce with whole-block drops forbidden**; chunk summaries actually produce summaries (tools stripped, JSON contract hardcoded in prompt, calibrated on the real tokenizer); hard-trimmed archived lines queue for summaries; summaries no longer overwritten.
- **422 deadlock eliminated** — three real defects in the budget gate fixed (previously large sessions reliably hit 422); overflow rounds also queue background compression; sessions no longer permanently stuck.
- Context optimization P1–P3: summary budget, `doc_digest` async, smart tool-output compression.
- **Long-document pagination base enforced** — large files no longer blow context by whole reads; `write_file` deduplicates prefixes and auto-creates parent directories.
- Fixed overhead cut to 12% of the window: skill index compression, `browser_use` schema slimming, memory-side chain fixes.

### Added · Skill trigger-chain root fix

- Root fix for the always-empty skill index (wired to `discover`, aligned with the loadable skill set, Chinese matching, regex channel).
- Index rows changed from "descriptions" to matchable "trigger sentences"; frontmatter supports YAML block scalars (`description: >` / `|`).
- Added a `trigger_keywords` channel for skills without self-declared triggers; dev pool coverage 19/19; index keywords 176 → 215.

### Added · Tools, guardrails, and sandbox

- **Tool guardrail unified engine convergence** — rule truth source unified into a single YAML; scope sees quoted paths; inline interpreters no longer allow `/root` (cross-directory L2 hole).
- Guardrails no longer block "generate a PDF in chat"; the `doc_reader` decorator mis-attached to an internal function had registered the tool as a parameterless shell — the registration list is now authoritative.
- `browser_use` completed signatures and module-level executor, killing three guaranteed-crash paths; MCP keeps the tool cache on disconnect and actively refreshes after reconnect.
- Sandbox `RLIMIT_AS` no longer kills node; toolchain self-check attached.

### Added · Interaction and runtime

- Approvals no longer emit dead cards — timeouts persist, server-side countdown, dead approvals visible.
- Switching back to a running session fully restores state; hollow items landed (home/message-center mounting, scheduler single-point election, audit mirror hook).
- Low-frequency top-bar items moved into the user dropdown; display settings merged into the personal-settings drawer.
- External-system login converged to a single truth source; agent naming dual-track root fix (single authoritative ID, no ambiguity).
- Blocks "knowledge-base reference material" from being recited wholesale into answers; experience extraction moved off the streaming critical path with size caps and failure backoff.

### Changed · Model management

- Clicking "Add model" no longer auto-fetches the provider's full model list (guaranteed stall on large providers); the manual "auto-fetch models" button remains for explicit user action.

### Configuration and upgrade notes

- Version source unchanged: `COAPIS_VERSION` environment variable (dev 1.2.0).
- New My Space directories apply to **new writes only**; existing files are not migrated.

### Testing

- Full suite 1,079 passed; dev-environment E2E verified: planned directory writes, direct-link preview, ledger follow and soft-delete, full skill-trigger coverage.

---

## [v1.1.0] - 2026-10-16

> Covers 65 commits from v1.0.6 → v1.1.0 (v1.0.7 ~ v1.0.9 were small production-line versions without separate entries; merged here).

### Added · Memory system

- **Four-stage dream pipeline for memory consolidation** — signal extraction → two-level dream → long-term ledger → timeline, with a companion ledger API.
- **Ledger upgrade** — `file_records` extended with `title/status/updated_at/description`; inspection backfills pre-ledger files; provenance auditable.
- **Memory-ledger bridging** — timeline summaries injected into the system prompt; `memory_search` dual-track (files ∪ ledger).
- **Workspace-scoped interface completion plus hash weak-semantics similarity** — memory isolated per workspace; retrieval tolerates phrasing differences.
- **Scene shared-memory read/write and cross-user co-evolution**.
- Memory/timeline APIs filter by username, aligned with the memory subsystem.

### Added · Context and tool budget

- **ToolManager: tool groups plus on-demand meta-tool equipping** — tools no longer all resident; the model self-equips; measured first-round tool schema **44,677 → 14,336 chars (-67.9%)**.
- **Single-source context budget** — window size from the model's self-reported value (Ollama measured 102,400; the config had fabricated 131,072), converted at the measured 1.1 chars/token; every LLM call point wired to the budget gate; **second compressor deleted (839 lines)**; upstream is the sole compressor.
- **Governance foundation** — single-source ledger of model limits plus six-tier degradation ladder plus six model-compat cleaning functions plus shadow-observation switch.

### Added · Permissions and security

- **Permission gate fail-closed migration plus fast-path tightening plus dead-module cleanup** — fixed 52 gate failures and 175 fast-path privilege escalations.
- **MCP outbound identity isolated per request** — tokens no longer cross users (12 concurrent runs, zero cross-talk); `gateway/call` permission key corrected from `mcp:write` to `mcp:read` so ordinary users can call tools.
- **Account-split root fix** plus full-chain access logs plus 401 race protection (tokenless requests no longer clear a freshly set token).
- Removed dormant SEM session-execution graded intervention (-1,578 lines).

### Added · Sessions and resources

- **Resource contract R1/R2** — manifest face plus inspection plus session-delete flow; resource-contract consumption face (files/ledger unified adapter).
- **Generic cascade resource menu** plus directory-reference semantics root fix plus reference-bar convergence plus cascade submenu as an independent layer.
- **My Space filters split into three orthogonal controls: source / group / view** (five-dimension copy).
- **Session file ownership/sharing** plus model-resolution self-healing.
- Chat titles show the session name (no longer always "New chat"); fixed the `/api/chats` 30-per-second polling death loop on the chat page.

### Added · Model management

- User global model preference wired plus model chips split by type plus **model-switch hot-reload fix** (switches take effect immediately).
- Scene skill-trigger authoritization; removed zombie ModelPickerModal and useModelChoice compat layer.

### Added · Evaluation and governance

- **M0 agent capability evaluation system** — 40-question baseline (first-pass rate 27.5% / mean 0.531).
- **ComplexityClassifier plan-authorization grading** — rule grading plus lite judge; 20-question calibration at 80%.

### Changed · Configuration semantics (upgrade notes)

- `max_input_length` demoted from "window truth" to **explicit override/fallback**; `max_sequence_length` demoted to fallback.
- `formatted_chars_per_token` 4.7 → **1.1** (measured calibration); tool-result trim threshold 50,000 → **12,000** chars.
- New switch `tool_groups_enabled` (default on; disabling returns to full injection); `shadow_mode_enabled` default off.
- Version source: `COAPIS_VERSION` environment variable (dev 1.1.0).

### Fixed · Database and deployment

- Enterprise startup auto-runs `alembic upgrade head` plus fixed fresh-DB migration drift plus migration 0007 PG compatibility.
- `foundation.db` missing `__init__` made the DB channel permanently dead; deprecated the `token_usage_details.json` migration.
- Unified bcrypt hashing; `jwt_secret` supports the `COAPIS_JWT_SECRET` environment variable (env wins over auth.json).
- Root-fixed triple execution and delivery breakage in scheduled tasks; proactive push supports `console:{username}` fallback delivery.

### Engineering

- **Dependency checkup** — `requirements.txt` mirrors `pyproject` declarations (adding startup-level deps like sqlalchemy/alembic) plus CI made real.
- **Test-tree merge** — two test trees merged into one `server/tests`; fixed pytest invalid config keys and bare-run crashes.
- Stripped C2A code into a separate project `coapis-c2a`; this repo keeps only the integration seam.

---

## [v0.13.0] - 2026-08-06

### Fixed

- **Onboarding API** — Fixed `complete_onboarding` endpoint using module-level `WORKSPACES_DIR` import (`from ...constant`) to resolve `No module named 'coapis.app.constant'` error caused by stale `.pyc` cache. Profile identity now correctly writes to `PROFILE.md`.
- **Bootstrap identity extraction** — Added `_save_identity_from_conversation` to `BootstrapHook` so user identity (name, style, role) from bootstrap conversation is automatically saved to `PROFILE.md` when onboarding completes.
- **Scene management API** — Verified all `@require_permission` decorated endpoints (`create_scene`, `update_scene`, `delete_scene`) have `request: Request` as first parameter, preventing `AttributeError` on Pydantic model.

### Infrastructure

- **Mycom deployment** — Switched to `docker compose build` + `--force-recreate` workflow for reliable image replacement. Dockerfile.patch now includes auth.py and bootstrap.py fixes.
- **Node.js 20.x LTS** — Container image includes Node.js for stdio-class MCP servers (e.g., Gitee MCP via npx).

## [v0.12.2] - 2026-08-04

### Fixed

- **Skill upload context reload** — Skill uploads now synchronously reload the agent's skills context instead of using a background async task, ensuring newly uploaded skills are immediately available in LLM conversations without silent failures or cache issues.

## [v0.12.0] - 2026-07-31

### Fixed

- **Tool-call crash** — Corrected `PolicyContext` import path in `react_agent._acting` (`from .policy_engine` → `from .tools.policy_engine`). The broken import caused `ModuleNotFoundError` on every tool call, which was surfaced as `MODEL_EXECUTION_FAILED` and aborted the chat stream.
- **Skills default enabled** — Newly created/imported skills now default to `enabled=True` across all entry points (upload, import, frontend save, skills manager), so agents can discover them immediately without manual activation.

### Infrastructure

- **Full image release** — `coapis-agent:0.12.0` is now built from the full Dockerfile instead of a patch layer. The `Dockerfile.patch` workflow is retired; future releases use clean tagged images.

## [v0.11.3] - 2026-07-30

### Features

- **QwenPaw Runtime Hook System** — 8-phase topological hook framework (CONTINUE/SHORT_CIRCUIT/SKIP_AGENT) for dispatch/build/execute/post-process stages; enables audit logging, governance, and custom injects without modifying core agent logic.
- **AgentMode Declarative Profiles** — Packs commands, tools, hooks, and prompt contributors into scene-specific modes activated by `is_active(ctx)`; supports per-user personalization.
- **ToolDescriptor Governance** — Adds `requires_modes/requires_skills/requires_features/requires_sandbox/governance` metadata plus two-layer policy engine (builtin_rules + user_rules).
- **Audit Logging (SQLite)** — Structured 5W audit trail (who/what/when/outcome/why) with auto-cleanup and indexed queries.

### Refactor

- **Permission module alignment** — Backend `require_permission` keys now match 27 runtime modules exactly.
- **scene_filter dead code removal** — 26 files, -238/+28 lines.

### Infrastructure

- **Node.js 20.x LTS in Docker** — Enables `npx`/`node`-based stdio MCP servers (e.g. Gitee MCP).

### Bug Fixes

- **MCP persistence** — Removed `mcp` from `_AGENT_GLOBAL_INHERITED_FIELDS` so configs save correctly.
- **MCP tools list API** — Fixed wrong import path, missing `username` in `get_workspace`, wrong attribute name (`mcp_manager` → `_mcp_manager`).
- **Sidebar submenu collapse** — Removed CSS `!important` rule that blocked Ant Design's `display: none`.
- **Scene creation 500** — Fixed `@require_permission` receiving Pydantic model instead of `Request`; corrected `create_scene` signature.
- **Tag selector API** — Consolidated parallel API calls into single `/api/admin/tags?enabled=true` query with `useMemo` tree computation.
- **cron_scheduler import path** — Fixed 2-dot relative import on line 159 that caused `ModuleNotFoundError` on `action=add`.
- **daily_memory syntax error** — Replaced invalid Chinese curly quotes `""` with `「」` to fix `SyntaxError` that broke all 30 builtin tools registration.
- **SSO default password** — Set to `123456`, changeable by users.

### Features

- **PlanNotebook enabled by default** — LLM decides autonomously whether to plan.
- **Security policy relaxation** — Workspace-level demotion for `python/python3`, fixed inline interpreter regex; package managers and git/wget/curl relaxed to audit mode.

## [v0.11.2] - 2026-07-30

### Infrastructure

- **Shared Runtime Pool** — All runtime-installed Python/Node packages share a single directory (`shared_runtime/`), persisted in `WORKING_DIR` and shared across all users and containers. Packages installed via `pip install --user` or `npm install -g` now go to the shared pool and survive container restarts and rebuilds.
- **MCP client environment merge** — `StdIOStatefulClient` and `StatefulMCPClient` configurations now merge the container's base environment with the MCP-specific env, so PATH, NODE_PATH, and other variables are inherited correctly.

### Features

- **install_dependency tool** — A new builtin tool that lets LLM agents install Python (`pip`) or Node (`npm`) packages into the shared runtime pool. Supports optional version pinning and global npm installs. Full audit logging.

### Version

- **Version bump** — `__version__` bumped to `0.11.2`

### Bug Fixes

- **cron_scheduler import path** — Line 159 still used 2 dots (`..app`), causing `ModuleNotFoundError` on `action=add`
- **MCP not persisted** — `mcp` was mistakenly in `_AGENT_GLOBAL_INHERITED_FIELDS`, removed so configs save correctly
- **MCP tools list API** — Fixed wrong import path, missing `username` in `get_workspace`, and wrong attribute name (`mcp_manager` → `_mcp_manager`)
- **Sidebar submenu won't collapse** — Removed CSS `!important` rule that overrode Ant Design's `display: none`
- **Scene creation 500 error** — Fixed `@require_permission` decorator receiving Pydantic model instead of `Request` object; corrected `create_scene` signature to `request: Request` + `Body(...)` for scene body parameter
- **Tag selector optimization** — Consolidated two parallel API calls into single `/api/admin/tags?enabled=true` query; added `useMemo` for tree data computation; reorganized dimension tags as tree parents with category children

### Infrastructure

- **Node.js 20.x LTS in Docker** — Enables `npx`/`node`-based stdio MCP servers (e.g. Gitee MCP)

### Refactor

- **Removed scene_filter dead code** — 26 files, -238/+28 lines
- **Aligned 27 permission modules** — Backend keys matched with runtime config

### Features

- **PlanNotebook enabled by default** — LLM decides autonomously whether to plan
- **SSO default password** — `123456`, changeable by users
- **UserRepository abstraction** — Interface for enterprise PostgreSQL implementation

## [v0.11.0] - 2026-07-24

### Tool system unification
- **Removed redundant tools** — dropped 8 low-value tools (agent_optimizer, ast_search, delegate_external_agent, knowledge_rag, materialize_skill, security_scan, structured_logger, workflow_engine)
- **Removed legacy builtin.py** — unified on the tools/*.py registry
- **Tool grouping** — added six groups basic/web/media/agent/data/other, replacing the old scene classification
- **Tool management refactor** — moved from per-user tool_state.json to global config.json control

### Command grading optimization
- **Added demotion rules** — added `scope: workspace` demotion rules for 17 commands (jq, yq, bash, curl, wget, git, python, pip, npm, rsync, etc.)
- **Fixed compound-command parsing** — correct splitting on `&&`, `||`, `|`, `;` separators
- **Fixed demotion-rule matching** — fixed uninitialized `_context` attribute and `_request_context` field-name issues
- **Exception-rule optimization** — fixed curl/wget POST detection pattern; added system-directory output interception

### Core fixes
- **Progress summary message** — fixed OpenAI API error caused by role=system (changed to role=user)
- **AttributeError fix** — fixed string operations on None returned by `get_text_content()`
- **Approval session alignment** — fixed console approval ApprovalCard not showing
- **react-syntax-highlighter** — unified version to 15.6.6, resolving CodeHighlighter load failure

### Cleanup
- **Removed backup directories** — removed `_archive/` and `_backup/` (46 files)
- **Removed temp scripts** — removed analyze_homogeneity.py, assign_scenes.py, fix_*.py and other temp fix scripts
- **Removed temp docs** — removed PATH_ANALYSIS_REPORT.md and other temp analysis docs

## [v0.9.3] - 2026-07-05

### Open-source readiness
- **Full security audit** — scanned for sensitive info, hardcoded paths, intranet IPs; fixed sensitive-info leaks in 18 files
- **Historical cleanup** — removed all `_bak`/`.bak` backups (10), `security/security/` nesting (23), `_backup_20260627/`
- **Path standardization** — replaced hardcoded internal paths `/apps/ai/coapis` in 16+ files with env-var chained reads, default `~/.coapis`
- **Brand unification** — cleaned all `EaterClaw`/`eater-claw` legacy brand residue (supervisord, Dockerfile, permissions.json, vectors.jsonl, etc.)
- **Tool config architecture optimization** — restored the `_merge_default_tools` validator so newly added tools auto-inject into saved configs; excluded `builtin_tools` on serialization
- **Config template audit** — cleaned redundant fields in 14 agent.json (`tools`, empty `owner`, None priority, duplicate `running`, stale `plan`)
- **.gitignore update** — removed old brand references; added temp/backup/local-config exclusions
- **Docs update** — README.md version synced to 0.9.3; SECURITY.md version-support table updated

### Fixes
- `core.py` — replaced `eaterclaw` path references with `AGENTS_DIR`/`WORKSPACES_DIR` constants
- `builtin.py` — replaced 3 `eaterclaw` brand references with `coapis`
- `constant.py` — default `WORKING_DIR` changed from `/apps/ai/coapis` to `~/.coapis`, overridable via `COAPIS_WORKING_DIR`
- `system/defaults.py` — removed hardcoded path defaults from `DEFAULT_ENV_VARS`
- `migrate_cmd.py`, `migrate_memory.py`, `system/migrate.py` — migration tools use env vars for default paths

## [v0.8.60] - 2026-07-01

### Added
- **Brand upgrade** — project officially renamed from EaterClaw to CoApis (Honeycomb)
- **Config management** — new `ToolsConfig` global tool config unifying builtin-tool enable state
- **Multi-agent collaboration** — new `multi_agent_manager.py` supporting inter-agent communication and collaboration
- **Memory system upgrade** — new `reme_light_memory_manager.py` supporting lightweight memory management and compression

## [v0.8.0] - 2026-06-20

### Added
- **Enterprise features** — license management, permission matrix, audit logs
- **Security framework** — new `security/` module with sandbox executor, audit chain, skill scanner
- **Data migration** — versioned data-migration system: incremental by version, idempotent, re-entrant
- **CLI tools** — new `coapis` CLI with serve, migrate, doctor commands

## [v0.7.18] - 2026-06-12

### Added tools
- **Structured logging** — structured_logger: JSON format plus level filtering plus field search plus auto rotation/compression
- **Distributed tracing** — trace_ops: create/end traces plus span durations plus waterfall plus profiling
- **Health checks** — health_check: HTTP/TCP/custom-script probes plus history plus auto-triggered auto_heal

## [v0.7.17] - 2026-06-12

### Added tools
- **SQLite database ops** — db_ops: CRUD plus indexes plus migrations plus stats, multi-database
- **Cache management** — cache_ops: TTL expiry plus LRU eviction plus batch ops plus namespaces
- **Message queues** — queue_ops: produce/consume/delayed/dead-letter queues plus priority plus retries

## [v0.7.16] - 2026-06-12

### Added tools
- **Multi-channel notifications** — notify_ops: console/webhook/email plus template variables plus history plus audit_log linkage
- **Cross-user shared state** — shared_state: key-value store plus optimistic/pessimistic locks plus TTL plus change tracking
- **Task delegation** — task_delegation: task CRUD plus assignment plus priority plus dependency graph plus state flow

## [v0.7.15] - 2026-06-11

### Added tools
- **Quick mock API** — api_mock: JSON-defined mock endpoints with dynamic responses, latency simulation, FastAPI script generation
- **Schema validation** — schema_validate: JSON Schema data validation plus OpenAPI definition checks plus route-integrity detection
- **CHANGELOG generation** — changelog_gen: git-log auto-classification (Features/Bug Fixes/Performance...) plus tag comparison

## [v0.7.14] - 2026-06-11

### Added tools
- **Knowledge base** — knowledge_base: document ingestion (chunking, vectorization, indexing) from files/URLs/direct input, stored with embedding_ops
- **RAG semantic search** — rag_search: semantic retrieval from the knowledge base injected into context, working with knowledge_base and context_manager
- **Multi-format document parsing** — doc_reader: PDF/DOCX/PPTX/XLSX/image OCR → structured text, auto format detection plus direct ingestion

## [v0.7.13] - 2026-06-11

### Added tools
- **LLM call wrapper** — llm_ops: summarize/translate/classify/extract/rewrite/analyze plus token cost tracking, budget-linked to resource_guard
- **Prompt template management** — prompt_builder: template CRUD plus variable rendering plus versioning plus A/B testing
- **Vector storage** — embedding_ops: text embedding plus storage plus semantic search plus namespaces, underpinning knowledge_base/rag_search

## [v0.7.12] - 2026-06-11

### Added tools
- **Secret leak detection** — secret_scan: 40+ regex patterns plus entropy detection plus 20+ key formats (AWS/GitHub/Slack/OpenAI/Stripe, etc.)
- **Dependency vulnerability scan** — dependency_audit: npm/pip/go scans plus error_recovery fix suggestions plus memory_manager history
- **Operation audit log** — audit_log: SHA-256 chained-hash tamper-evidence plus tool_stats linkage

## [v0.7.11] - 2026-06-11

### Added tools
- **Performance monitoring** — perf_monitor: CPU/memory/disk/process monitoring plus threshold alerts, tool_stats linkage for latency/error anomalies
- **Auto-heal** — auto_heal: detects disk-full/OOM/zombie processes; combines error_recovery plus checkpoint_tool plus memory_manager for pre-fix snapshots and experience records
- **Resource guard** — resource_guard: agent self resource-budget management (token quota / call rate / memory cap) with context_manager persistence plus tool_stats; over-limit auto-intercept

## [v0.7.10] - 2026-06-11

### Added tools
- **Archive ops** — archive_ops: zip/tar/tar.gz/tar.bz2/tar.xx compress/decompress, list contents, flatten extraction
- **Crypto ops** — crypto_ops: MD5/SHA hashing, file multi-algo hashing, HMAC sign/verify, base64 codec
- **Env manager** — env_manager: read/set/list environment variables plus .env file management, sensitive vars auto-hidden
- **Clipboard** — clipboard_ops: read/write system clipboard (Linux xclip/xsel plus macOS pbcopy/pbpaste)

## [v0.7.9] - 2026-06-11

### Added tools
- **Git ops** — git_ops: wraps status/diff/log/commit/branch/merge/stash/add/push/pull/fetch (11 operations), replacing manual git shell commands
- **Cron scheduler** — cron_scheduler: system-crontab-based scheduled tasks with list/add/remove/enable/disable/show
- **Text processor** — text_processor: encoding/decoding (base64/url/html/hex) plus text stats plus regex replace/extract plus case conversion

## [v0.7.8] - 2026-06-11

### Added tools
- **Code runner** — code_runner: safe Python/Node snippet execution, subprocess isolation plus timeout plus output capture
- **Code formatter** — code_formatter: black for Python, prettier for JS/TS/JSON/CSS/HTML, file write-back
- **Code docgen** — code_docgen: ast-based Python source parsing, extracts signatures/params/types/docstrings, outputs markdown/json

## [v0.7.7] - 2026-06-11

### Added tools
- **Data processor** — data_processor: CSV/JSON read/filter/transform/stats, 7 filter operators (eq/neq/gt/lt/gte/lte/contains), auto numeric-column min/max/mean/sum
- **Test runner** — test_runner: wraps pytest/unittest/npm/maven/go, auto-detects framework, parses output summaries
- **Deploy helper** — deploy_helper: Docker build/run/stop/status plus docker-compose up/down/ps/logs, v2 auto-detection

## [v0.7.6] - 2026-06-11

### Added tools
- **Context manager** — context_manager: tracks current task/open files/todos/key decisions for multi-turn coherence
- **Error recovery** — error_recovery: 17 common error-pattern library (Python/Network/Docker/Git/Node), auto-analysis plus fix suggestions
- **Batch ops** — batch_ops: safe batch file operations (find/replace/move/copy/stats) replacing sed/awk/shell, dry_run preview

## [v0.7.5] - 2026-06-11

### Added tools
- **HTTP client** — http_client: GET/POST/PUT/DELETE/PATCH plus timeout retry, JSON parsing, safety guards (blocks intranet endpoints)
- **Tool usage tracking** — tool_stats: call counts/success rate/latency, JSON storage, record_tool_call() API for framework integration

### Prompt optimization
- **Tool-chain usage guide** — trilingual AGENTS.md gained a "tool-chain usage guide" section teaching agents to combine tools for complex tasks (four flows: code change / troubleshooting / external integration / learning accumulation)

## [v0.7.4] - 2026-06-11

### Added tools
- **Session notes** — notes: lightweight session-level notes with add/list/search/delete/clear plus tag filtering, complementary to memory_manager
- **Code review** — code_review: Python/JS/TS lightweight static analysis, 4 rule classes totaling 13 rules (security/complexity/best practices/code smells), quality scoring

### Optimization
- **Tool tag completion** — all 30 builtin tools gained tags for discoverability

## [v0.7.3] - 2026-06-11

### Added tools
- **File diff** — file_diff: unified and side_by_side diff modes, complementing edit_file's replace-only limitation
- **Project analyzer** — project_analyzer: scans directory structure, language distribution (35+), project-type detection (Python/Node/Go/Rust/Docker/FastAPI/React, etc.)

### Prompt optimization
- **Code-change conventions** — trilingual AGENTS.md gained a "code-change conventions" section guiding safe edits via edit_file plus checkpoint_tool plus file_diff

## [v0.7.2] - 2026-06-11

### Added tools
- **Checkpoint tool** — checkpoint_tool: wraps git commit/checkout/diff/log for snapshots, restore, diff comparison, history
- **Image generation** — image_gen: FAL API (AI text-to-image) plus local placeholder SVG dual backend, prompt/size/style params
- **Session search** — session_search: searches JSONL history, workspace chat logs, memory markdown

## [v0.7.1] - 2026-06-11

### Added tools
- **Built-in web search** — web_search tool with Tavily (AI search) plus DDGS (free) dual-backend auto-fallback, 10-minute in-memory cache
- **AST code search** — ast_search tool wrapping ast-grep CLI, syntax-level search across 18 languages (Python/JS/Go/Rust, etc.), complementing grep_search
- **Structured memory management** — memory_manager tool with JSON index in memory/, add/search/remove/list plus fuzzy search

## [v0.7.0] - 2026-06-11

### Added tools
- **TODO tool** — session-level task-list management with add/update/remove/complete/list, stored in `files/.todo.json`, for tracking 3+ step tasks

### Security enhancements
- **Sensitive filename interception** — file_guardian added 28 sensitive filename patterns (.env, config.yaml, docker-compose.yml, id_rsa, *.pem, *.db, etc.), auto-blocking reads/writes
- **Dangerous command rules expanded** — YAML rules 20 → 24: SQL injection (DROP TABLE/DATABASE), rm -rf forced deletion, env-var dump, chmod recursive dangerous perms

### Prompt optimization
- **Proactive clarification guide** — trilingual AGENTS.md (zh/en/ru) gained a "proactive clarification" section: ask the user in five scenarios (unclear goal, multiple paths, missing key params, irreversible ops, ambiguous/contradictory statements)

## [v0.6.2] - 2026-06-11

### Bug fixes
- **Send-button state fix** — stop button shows correctly during streaming; loading state resets promptly after SSE completion, fixing the stuck stop button
- **Stop-button style optimization** — stop button turns red during streaming for clearer send/stop distinction
- **Backup-page tolerant loading** — backup list degrades gracefully when the agents API fails, without blocking the list

## [v0.5.2] - 2026-06-11

### Security hardening
- **CronManager owner_user_id constraint** — target_user_id validated on load and execution for all scheduled tasks; mismatches auto-corrected plus logged, preventing privilege escalation
- **Executor execution-layer assertion** — CronExecutor double-checks target_user_id == owner_user_id at execution; mismatch aborts

### Heartbeat session path fix
- **Heartbeat storage routing** — with user_id writes to `workspaces/{user}/chat/` (standard path); without user_id writes to `tmp/heartbeat/{agent_id}/`; no longer writes to `agents/{agent_id}/sessions/`
- **Heartbeat cleanup simplified** — `_cleanup_heartbeat_sessions` only cleans `tmp/heartbeat/`; standard path owned by ChatManager

### Tests
- Added 11 unit tests: owner validation (2), executor assertion (2), heartbeat path routing (3), registry passing (1), cleanup logic (3)

## [v0.5.1] - 2026-06-10

### Memory system refactor
- **Simplified user-level directory structure** — removed `workspaces/{user}/evolution/`; user dirs keep only `MEMORY.md` plus `memory/` plus `agents/`
- **Centralized evolution data** — user-level evolution data unified under `system/evolution/`, no per-user duplication
- **Separate temp-data directory** — new root `tmp/` for conversation traces, experience buffers, etc., separated from `system/` config
- **BackendReview path fix** — review files migrated from `user/evolution/reviews/` to `system/reviews/`, globally shared

### Bug fixes
- **EvolutionEngine path error** — added `workspace_dir` parameter replacing implicit `data_dir.parent` inference, fixing agent memory-file mislocation
- **User-level evolution path** — user agents in `workspace.py` (old/new) no longer wrongly write evolution data into the user directory

### Operations enhancements
- **CleanupManager** — auto-cleanup manager for system process data with rule-based delete/archive (defaults: traces 1d, experience 7d, reviews 30d, audit 90d)
- **DiskMonitor** — disk-space monitor with per-directory usage and low-space alerts
- **Migration script** — new `migrate_memory.py` with `--dry-run` preview, auto-backup, one-click migration
- **MemoryManager simplified** — manages only `USER.md` and `MEMORY.md`; removed duplicate AGENTS.md/SOUL.md read/write logic

### Tests
- Added 15 unit tests plus 3 integration tests covering path constants, MemoryManager, EvolutionEngine, CleanupManager, DiskMonitor, migration script

## [v0.5.0] - 2026-06-09

### Skill evolution system
- **Trigger causal-chain tracking** — full causal record from user question to skill selection to execution outcome
- **Five-dimension efficacy evaluation** — quantified trigger rate, success rate, user satisfaction per skill
- **Versioning and rollback** — every skill change auto-archived; one-click rollback to any historical version
- **Self-evolution mechanism** — skills auto-optimize triggers and content from usage data; all improvement drafts require human approval
- **Promotion and retirement** — high-performing skills auto-promote; long-term low performers marked retired
- **Cross-agent propagation** — skill improvements validated on one agent can be safely rolled out to others
- **Three-tier skill system** — global → user → agent-level skills, layered override, flexible customization

### Permission system
- **Fine-grained permission control** — backend unified control; frontend read/write modes adapt
- **Magic-command grading** — high-risk commands (model switch, cross-session stop, daemon management) graded by role
- **Frontend read-only mode** — admin write operations hidden for ordinary users; UI adapts automatically

### Multi-user and security
- **Chat history cache fix** — three-layer defense ensures every history view fetches fresh data
- **ACP cross-agent communication** — unified config routing supporting inter-agent collaboration
- **User data isolation hardening** — nine-layer protection ensuring zero cross-user data leakage

## [v0.3.7] - 2026-06-09

### Added
- Skill list grouped by category with source markers (global/user/agent)
- Global skills can be disabled at agent level
- Skill category management UI

## [v0.3.6] - 2026-06-09

### Added
- On-demand skill loading optimization reducing prompt bloat
- Tool usage statistics instrumentation
- Idempotent tool-call caching
- Layered skill description loading (summary → details on demand)
- Plugin-style tool registration mechanism

## [v0.3.5] - 2026-06-09

### Added
- Permission architecture rework: backend unified control of menu and feature access
- Frontend removed hardcoded permission checks in favor of server-driven access control

## [v0.3.0] - 2026-06-08

### Added
- Multi-module storage rework: messages stored isolated per agent
- JSONL rotation policy (10MB threshold, historical backups kept)
- Heartbeat session expiry cleanup and execution-result persistence
- Unified Cron scheduled-task API

## [v0.2.2] - 2026-06-08

### Added
- Admin/user permission isolation with privilege-escalation test verification

## [v0.1.0] - 2026-05-06

### Initial Release
- Multi-user server-side AI agent platform
- One-click Docker deployment
- Chat, file management, evolution dashboard
- Enterprise features: multi-tenant isolation, audit logs, user management
- Layered memory and intelligent evolution system
- 37+ builtin skills with on-demand loading