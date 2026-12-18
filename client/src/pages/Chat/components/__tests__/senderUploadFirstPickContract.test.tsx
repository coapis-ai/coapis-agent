// -*- coding: utf-8 -*-
/**
 * Sender 上传「第一次选择」契约锁（2026-12-18 拍板，#1 复发类收尾）。
 *
 * 症状史：第一次选图不成功 → 需再选一次。库侧管线（useAttachments）
 * 在 chat@1.1.71 已无自动重触发点（全 lib 仅 UploadPopover 菜单点击 /
 * ImageCard 换图两处合法 click），app 侧 trigger 身份已用 ref 桥接稳定。
 * 本测试把「第一次选择 → customRequest 恰好一次 → 成功即 done」锁成
 * 组件级契约，防止库升级或接线改动把该行为改回去。
 *
 * 复发机制的另一半（SPA 回退 HTML 被浏览器启发式缓存 → 旧 bundle）
 * 已在 nginx conf 修掉（location / 补 no-cache），不在本测试范围。
 */
import { renderHook, act, waitFor } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

// 注意：vitest.config 把 "@agentscope-ai/chat" 配成前缀 alias（只写了 module
// 字段的包需要），深路径 import 会被前缀替换劫持解析失败 → 测试侧走相对路径。
import useAttachments from "../../../../../node_modules/@agentscope-ai/chat/lib/AgentScopeRuntimeWebUI/core/Chat/Input/useAttachments.js";

const mkImage = (name = "red.png") =>
  new File([new Uint8Array([137, 80, 78, 71])], name, { type: "image/png" });

describe("Sender 上传第一次选择契约", () => {
  it("第一次选择图片：customRequest 恰好调用一次，onSuccess 后条目 status=done", async () => {
    const customRequest = vi.fn();
    const { result } = renderHook(() => useAttachments({ customRequest } as any));

    act(() => {
      result.current.handlePasteFile(mkImage());
    });

    // 第一次选择就必须进上传管线：恰好一次，不丢不重
    expect(customRequest).toHaveBeenCalledTimes(1);
    const opts = customRequest.mock.calls[0][0];
    expect(opts.file.name).toBe("red.png");

    act(() => {
      opts.onSuccess({ url: "/api/files/red.png" });
    });

    await waitFor(() => {
      const done = result.current.fileList.filter((f: any) => f.status === "done");
      expect(done).toHaveLength(1);
    });
    expect(result.current.fileList[0].status).toBe("done");
    // 成功条目必须带响应，供 app 侧登记引用/展示
    expect(result.current.fileList[0].response).toEqual({ url: "/api/files/red.png" });
  });

  it("上传中条目先入列表（status=uploading），失败条目 status=error 不被静默吞掉", async () => {
    let captured: any = null;
    const customRequest = vi.fn((opts: any) => {
      captured = opts;
    });
    const { result } = renderHook(() => useAttachments({ customRequest } as any));

    act(() => {
      result.current.handlePasteFile(mkImage());
    });
    expect(result.current.fileList[0].status).toBe("uploading");

    act(() => {
      captured.onError(new Error("boom"));
    });
    await waitFor(() => {
      expect(result.current.fileList[0].status).toBe("error");
    });
  });

  it("disabled 闸门：Sender 发送中第一次选择静默不进管线（库既有契约，留档防误改）", () => {
    const customRequest = vi.fn();
    const { result } = renderHook(() =>
      // disabled 走第二参数 options（库契约），不是 attachments 字段
      useAttachments({ customRequest } as any, { disabled: true }),
    );
    act(() => {
      result.current.handlePasteFile(mkImage());
    });
    expect(customRequest).not.toHaveBeenCalled();
    expect(result.current.fileList).toHaveLength(0);
  });
});