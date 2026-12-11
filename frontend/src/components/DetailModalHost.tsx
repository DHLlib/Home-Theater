import { useEffect, useLayoutEffect, useRef } from "react";
import { createPortal } from "react-dom";
import { AnimatePresence, motion } from "framer-motion";
import { useLocation, useNavigate, useSearchParams } from "react-router-dom";
import { Drawer } from "vaul";
import { useIsMobile } from "../hooks/useViewport";
import DetailContent from "./DetailContent";
import type { AggregatedVideo } from "../types";

/**
 * 详情弹窗宿主：挂在 Layout，监听 URL 的 ?detail=1 标记 + navigation state
 * 携带的完整 item，渲染居中模态（桌面）或 vaul 底部抽屉（移动端）。
 *
 * 开关由 URL 驱动：VideoCard.openDetail push 一次 → 这里渲染；关闭走
 * navigate(-1) 回退该 history entry，海报 layoutId 反向补间回卡片原位。
 * 直接访问 / 刷新导致 state 丢失时（无 detailItem）静默不渲染（暂不做分享降级）。
 */
export default function DetailModalHost() {
  const [searchParams] = useSearchParams();
  const location = useLocation();
  const navigate = useNavigate();
  const isMobile = useIsMobile();

  const open = searchParams.get("detail") === "1";
  const item = (location.state as { detailItem?: AggregatedVideo } | null)
    ?.detailItem;
  const active = open && !!item;

  // 记录弹窗打开时所在的路由。关闭时据此区分：回到同路由（后退/点遮罩）vs 跳走（播放/下载/设置）
  const openPathRef = useRef<string | null>(null);
  useLayoutEffect(() => {
    if (active) openPathRef.current = location.pathname;
  }, [active, location.pathname]);

  const close = () => {
    // openDetail 是一次 push，后退即关闭
    navigate(-1);
  };

  // Esc 关闭（桌面模态使用；vaul 已自带 Escape 处理）
  useEffect(() => {
    if (!active || isMobile) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") close();
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [active, isMobile]);

  // 桌面模态打开时锁住背景滚动：避免滚轮带着背景页一起走，
  // 也让滚动位置保存不被弹窗期间的滚动污染。移动端由 vaul 自己锁。
  useEffect(() => {
    if (!active || isMobile) return;
    const scrollbar = window.innerWidth - document.documentElement.clientWidth;
    const previousOverflow = document.body.style.overflow;
    const previousPadding = document.body.style.paddingRight;
    document.body.style.overflow = "hidden";
    if (scrollbar > 0) {
      document.body.style.paddingRight = `${scrollbar}px`;
    }
    return () => {
      document.body.style.overflow = previousOverflow;
      document.body.style.paddingRight = previousPadding;
    };
  }, [active, isMobile]);

  // 因「跳转到其它路由」（播放/下载/设置）而关闭：源卡片随旧页面卸载，
  // 共享元素 layoutId 的另一端已消失，若仍走退场动画会卡住。此时直接卸载，不挂 AnimatePresence。
  const navAwayClose =
    !active &&
    openPathRef.current !== null &&
    openPathRef.current !== location.pathname;
  if (navAwayClose) return null;

  // 直接访问/刷新带 ?detail=1 的链接会丢失 navigation state。这里不能静默
  // 什么都不渲染，否则用户只看到一张空页面，不知道是入口失效。
  if (open && !item) {
    return createPortal(
      <div
        role="dialog"
        aria-modal="true"
        aria-label="详情入口已失效"
        onClick={(e) => {
          if (e.target === e.currentTarget) close();
        }}
        style={{
          position: "fixed",
          inset: 0,
          zIndex: 900,
          display: "flex",
          alignItems: "center",
          justifyContent: "center",
          padding: 24,
          background: "var(--scrim)",
          backdropFilter: "blur(12px)",
        }}
      >
        <div
          style={{
            maxWidth: 360,
            padding: 20,
            borderRadius: 16,
            background: "var(--bg-elevated)",
            border: "1px solid var(--border)",
            color: "var(--text-primary)",
            display: "flex",
            flexDirection: "column",
            gap: 12,
          }}
        >
          <strong style={{ fontSize: 15 }}>详情入口已失效</strong>
          <span style={{ fontSize: 13, color: "var(--text-secondary)" }}>
            该链接没有携带视频信息，可能是刷新或分享导致的。请从列表重新打开。
          </span>
          <button
            type="button"
            onClick={close}
            style={{
              alignSelf: "flex-end",
              minHeight: 44,
              minWidth: 44,
              padding: "0 16px",
              borderRadius: 8,
              border: "1px solid var(--border)",
              background: "var(--bg-surface)",
              color: "var(--text-primary)",
              cursor: "pointer",
            }}
          >
            返回列表
          </button>
        </div>
      </div>,
      document.body
    );
  }

  return createPortal(
    isMobile ? (
      <Drawer.Root
        open={active}
        onOpenChange={(nextOpen) => {
          if (!nextOpen) close();
        }}
        direction="bottom"
      >
        <Drawer.Portal>
          <Drawer.Overlay
            style={{
              position: "fixed",
              inset: 0,
              background: "var(--scrim)",
              backdropFilter: "blur(20px)",
              zIndex: 900,
            }}
          />
          <Drawer.Content
            style={{
              position: "fixed",
              left: 0,
              right: 0,
              bottom: 0,
              zIndex: 901,
              display: "flex",
              flexDirection: "column",
              maxHeight: "calc(100dvh - 56px - env(safe-area-inset-bottom))",
              background: "var(--bg-elevated)",
              borderTopLeftRadius: 16,
              borderTopRightRadius: 16,
              border: "1px solid var(--glass-border)",
              borderBottom: "none",
            }}
          >
            <div
              style={{
                flexShrink: 0,
                padding: "12px 20px 8px",
                display: "flex",
                alignItems: "center",
                justifyContent: "center",
                position: "relative",
              }}
            >
              <Drawer.Handle
                style={{
                  width: 40,
                  height: 4,
                  borderRadius: 2,
                  background: "var(--text-muted)",
                }}
              />
              <button
                onClick={close}
                aria-label="关闭"
                style={{
                  position: "absolute",
                  right: 16,
                  top: 12,
                  width: 32,
                  height: 32,
                  borderRadius: "50%",
                  border: "1px solid var(--glass-border)",
                  background: "var(--bg)",
                  color: "var(--text-primary)",
                  fontSize: 20,
                  lineHeight: 1,
                  cursor: "pointer",
                  display: "flex",
                  alignItems: "center",
                  justifyContent: "center",
                }}
              >
                ×
              </button>
            </div>
            <div
              style={{
                flex: 1,
                minHeight: 0,
                overflowY: "auto",
                padding: "0 20px 20px",
              }}
            >
              {item && <DetailContent item={item} variant="sheet" />}
            </div>
          </Drawer.Content>
        </Drawer.Portal>
      </Drawer.Root>
    ) : (
      <AnimatePresence>
        {active && item && (
          <motion.div
            key="detail-backdrop"
            initial={{
              opacity: 0,
              backdropFilter: "blur(0px)",
              backgroundColor: "rgba(0,0,0,0)",
            }}
            animate={{
              opacity: 1,
              backdropFilter: "blur(20px)",
              backgroundColor: "var(--scrim)",
            }}
            exit={{
              opacity: 0,
              backdropFilter: "blur(0px)",
              backgroundColor: "rgba(0,0,0,0)",
            }}
            transition={{ duration: 0.3 }}
            onClick={(e) => {
              if (e.target === e.currentTarget) close();
            }}
            style={{
              position: "fixed",
              inset: 0,
              zIndex: 900,
              display: "flex",
              alignItems: "center",
              justifyContent: "center",
              padding: 24,
            }}
          >
            <motion.div
              initial={{ opacity: 0 }}
              animate={{ opacity: 1 }}
              exit={{ opacity: 0 }}
              transition={{ duration: 0.2 }}
              onClick={(e) => e.stopPropagation()}
              style={{
                position: "relative",
                width: "min(880px, 92vw)",
                maxHeight: "88vh",
                overflow: "hidden",
                display: "flex",
                flexDirection: "column",
                background: "var(--bg-elevated)",
                borderRadius: 16,
                border: "1px solid var(--border)",
                boxShadow: "0 30px 80px -20px rgba(0, 0, 0, 0.72)",
              }}
            >
              <button
                onClick={close}
                aria-label="关闭"
                className="dc-close"
              >
                ×
              </button>
              <div className="dc-modal-body">
                <DetailContent item={item} variant="modal" />
              </div>
            </motion.div>
          </motion.div>
        )}
      </AnimatePresence>
    ),
    document.body
  );
}
