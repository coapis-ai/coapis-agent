/**
 * toDisplayUrl 的 /api/ 前缀分支 · 回归测试
 * ---------------------------------------------------------------------------
 * 背景（2026-12-14 真实浏览器复现）：消息块持久化的 image_url 是发送时拼好的
 * preview 直链形态 `/api/files/preview/<绝对路径>?token=<发送时token>`。重载
 * 历史时 toDisplayUrl 再进 `/api/` 分支，旧实现 `url.slice(3)` 只削掉 `/ap`
 * 留下 `i`，拼出 `/api/i/files/preview/...` → 控制台 404、气泡破图。
 *
 * 钉住三件事：
 *  1. preview 直链形态重载后仍指向 `/api/files/preview/<绝对路径>`，绝不出现
 *     `/api/i/` 双前缀；
 *  2. 旧 token 不残留（24h 过期），有当前 token 时用当前 token 重建；
 *  3. 非 preview 的 /api 形态（如 myfiles 下载）保留原 query、只修前缀。
 */

import { describe, expect, it, beforeEach } from "vitest";
import { toDisplayUrl } from "../utils";
import { setAuthToken } from "../../../api/config";

const ABS =
  "/apps/ai/coapis/workspaces/admin/downloads/file_ca46ae24.png";

describe("toDisplayUrl /api/ 前缀分支", () => {
  beforeEach(() => {
    sessionStorage.clear();
    localStorage.clear();
  });

  it("持久化的 preview 直链重载后不产生 /api/i/ 双前缀", () => {
    const stored = `/api/files/preview${ABS}?token=OLD.TOKEN`;
    const out = toDisplayUrl(stored);
    expect(out).not.toContain("/api/i/");
    expect(out.startsWith("/api/files/preview" + ABS)).toBe(true);
  });

  it("重载时丢弃旧 token、改用当前 token 重建", () => {
    const stored = `/api/files/preview${ABS}?token=OLD.TOKEN`;
    setAuthToken("NEW.TOKEN", false);
    const out = toDisplayUrl(stored);
    expect(out).not.toContain("OLD.TOKEN");
    expect(out).toContain("token=" + encodeURIComponent("NEW.TOKEN"));
  });

  it("无 token 环境（未登录）也不残留旧 token", () => {
    const out = toDisplayUrl(`/api/files/preview${ABS}?token=OLD.TOKEN`);
    expect(out).not.toContain("token=");
  });

  it("非 preview 的 /api 形态保留原 query 只修前缀", () => {
    const out = toDisplayUrl("/api/myfiles/download?path=x%2Fy.md&category=files");
    expect(out).toBe("/api/myfiles/download?path=x%2Fy.md&category=files");
  });

  it("file:// 绝对路径与裸绝对路径仍走 preview 直链", () => {
    const a = toDisplayUrl(`file://${ABS}`);
    const b = toDisplayUrl(ABS);
    expect(a.startsWith("/api/files/preview" + ABS)).toBe(true);
    expect(b.startsWith("/api/files/preview" + ABS)).toBe(true);
  });

  it("data: URI 原样返回，不落我的空间分支（2026-12-27 404 修复）", () => {
    const dataUri = "data:image/png;base64,iVBORw0KGgo=";
    expect(toDisplayUrl(dataUri)).toBe(dataUri);
    expect(toDisplayUrl(dataUri)).not.toContain("myfiles/download");
  });
});