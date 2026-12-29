/**
 * 侧栏折叠/展开切换回归测试
 * ---------------------------------------------------------------------------
 * 缺陷复现（2026-12-18 用户报告）：最左侧菜单栏点击折叠后，折叠态只渲染
 * 图标导航（<nav>），展开切换按钮只存在于展开态分支 —— 折叠后无任何入口
 * 可以展开侧栏（唯一"恢复"方式是刷新页面）。
 *
 * 本测试锁死契约：
 *   1. 展开态存在折叠切换按钮；
 *   2. 点击后进入折叠态（Menu 消失、图标导航出现）；
 *   3. 折叠态必须存在展开切换按钮（nav 之外的按钮）—— 修复前此处为 0 个，
 *      即用户报告的"无法切换"；
 *   4. 点击展开按钮后回到展开态（Menu 重新出现）。
 */
import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, waitFor, fireEvent } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";

vi.mock("../../api/modules/agents", () => ({
  agentsApi: {
    listAgents: vi.fn(() => Promise.resolve([])),
  },
}));
vi.mock("../../api/modules/permissions", () => ({
  permissionsApi: {
    getAllowedModules: vi.fn(() => Promise.resolve({ modules: ["all"] })),
  },
}));
vi.mock("../../config/menuConfig", async () => {
  const actual = await vi.importActual<any>("../../config/menuConfig");
  return {
    ...actual,
    useMenuItems: () => ({ menuItems: [] }),
  };
});

import Sidebar from "../Sidebar";

/** 侧栏容器（antd Sider 渲染为 <aside>） */
function getAside(): HTMLElement {
  const aside = document.querySelector("aside");
  if (!aside) throw new Error("未找到侧栏 <aside>");
  return aside as HTMLElement;
}

/** antd inline Menu 的容器（ul[role=menu]） */
function hasInlineMenu(): boolean {
  return !!document.querySelector('aside [role="menu"]');
}

/** 侧栏中 nav（折叠态图标导航）之外的按钮 = 折叠/展开切换按钮候选 */
function toggleButtons(): HTMLElement[] {
  return [...getAside().querySelectorAll("button")].filter(
    (b) => !b.closest("nav")
  ) as HTMLElement[];
}

function renderSidebar() {
  return render(
    <MemoryRouter>
      <Sidebar selectedKey="home" />
    </MemoryRouter>
  );
}

describe("Sidebar 折叠/展开切换", () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it("折叠态必须提供展开切换按钮，且点击后恢复展开（用户报告缺陷的回归锁）", async () => {
    renderSidebar();

    // 1) 展开态：存在切换按钮 + inline Menu
    await waitFor(() => expect(hasInlineMenu()).toBe(true));
    const before = toggleButtons();
    expect(before.length).toBe(1);

    // 2) 点击折叠
    fireEvent.click(before[0]);
    await waitFor(() => expect(hasInlineMenu()).toBe(false));
    const nav = getAside().querySelector("nav");
    expect(nav).toBeTruthy();

    // 3) 折叠态：必须仍有展开切换按钮（nav 之外）—— 修复前这里是 0
    const collapsedToggles = toggleButtons();
    expect(collapsedToggles.length).toBe(1);

    // 4) 点击展开：回到展开态
    fireEvent.click(collapsedToggles[0]);
    await waitFor(() => expect(hasInlineMenu()).toBe(true));
  });
});