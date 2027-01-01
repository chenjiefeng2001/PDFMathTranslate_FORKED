/** App 外观：antd 主题（亮/暗）+ Design Tokens 品牌色对齐 + 全局壳（头部/设置入口）。 */

import { Alert, Button, ConfigProvider, Space, Spin, Typography, theme as antdTheme } from "antd";
import { MoonOutlined, SettingOutlined, SunOutlined } from "@ant-design/icons";
import zhCN from "antd/locale/zh_CN";
import enUS from "antd/locale/en_US";
import type { ReactNode } from "react";
import { lazy, Suspense, useEffect, useState } from "react";
import { useTranslation } from "react-i18next";
import tokens from "../../../pdf2zh/gui/assets/generated/tokens/tokens.json";
import { getHealth } from "../api/endpoints";
import { currentLang, switchLang } from "../i18n";
import type { Lang } from "../i18n";
import { useSettingsStore } from "../stores/settingsStore";

// 设置抽屉只在用户打开时才需要：惰性加载避免把 38KB 的页面逻辑
// （以及它引用的组件）放进首屏 chunk。
const SettingsDrawer = lazy(() => import("../pages/SettingsDrawer"));

const BRAND = (tokens as { light: Record<string, string> }).light["color_accent"] || "#165dff";

/**
 * 健康门闩：主窗口在 sidecar 就绪前显示，轮询 /api/health 通过后才挂载
 * 业务页面。打开失败调查显示极端情况（后端异常退出、端口被外部程序占用
 * 又不响应等）会无限转圈——连续失败约 40s 后切换为可重试的错误态兜底。
 *
 * 轮询策略：前 5 次 300ms 快速探测（sidecar 通常 1-2s 就绪），之后退避到
 * 1s 长轮询。总超时 30s（实测 AV + Defender 扫描叠加时首启 ~20s）。
 */
function ReadyGate({ children }: { children: ReactNode }) {
  const { t } = useTranslation();
  const [ready, setReady] = useState(false);
  const [failed, setFailed] = useState(false);
  const [elapsed, setElapsed] = useState(0);

  useEffect(() => {
    if (ready || failed) return undefined;
    let cancelled = false;
    let timer = 0;
    let attempts = 0;
    const startTime = Date.now();

    async function poll() {
      if (cancelled) return;
      try {
        await getHealth();
        if (!cancelled) setReady(true);
        return;
      } catch {
        /* 服务未就绪，继续等 */
      }
      if (cancelled) return;
      attempts++;
      setElapsed(Math.floor((Date.now() - startTime) / 1000));
      // 前 5 次快速探测（300ms），之后退避到 1s
      const delay = attempts < 5 ? 300 : 1000;
      // 总超时 30s
      if (attempts >= 30) {
        setFailed(true);
        return;
      }
      timer = window.setTimeout(() => void poll(), delay);
    }
    void poll();
    return () => {
      cancelled = true;
      if (timer) window.clearTimeout(timer);
    };
  }, [ready, failed]);

  if (ready) return <>{children}</>;
  if (failed) {
    return (
      <div
        style={{
          height: "60vh",
          display: "flex",
          alignItems: "center",
          justifyContent: "center",
          flexDirection: "column",
          gap: 12,
        }}
      >
        <Typography.Text type="danger">{t("ui.connect_failed")}</Typography.Text>
        <Button
          onClick={() => {
            setFailed(false);
            setElapsed(0);
          }}
        >
          {t("ui.connect_retry")}
        </Button>
      </div>
    );
  }
  return (
    <div
      style={{
        height: "60vh",
        display: "flex",
        alignItems: "center",
        justifyContent: "center",
        flexDirection: "column",
        gap: 12,
      }}
    >
      <Spin size="large" />
      <Typography.Text type="secondary" style={{ fontSize: 13 }}>
        {t("ui.connecting")}
        {elapsed > 0 && ` (${elapsed}s)`}
      </Typography.Text>
    </div>
  );
}

export function AppShell({ children }: { children: ReactNode }) {
  const { t, i18n } = useTranslation();
  const dark = useSettingsStore((s) => s.dark);
  const toggleTheme = useSettingsStore((s) => s.toggleTheme);
  // 语言必须从 i18n 派生，不能用本地 state：设置抽屉里的 switchLang() 只
  // 改 i18n，不会同步这里的状态，于是「在抽屉里切语言 → 回到顶部」会出现
  // 按钮标签仍是旧语言、ConfigProvider 的 antd 内置文案也停在旧语言。
  const lang: Lang = (i18n.resolvedLanguage as Lang) || currentLang();
  const [settingsOpen, setSettingsOpen] = useState(false);
  // `next_kernel=false` 表示 sidecar 回落到 legacy BabelDOC 管线（内置内核缺失或
  // 缺第三方依赖）：真实两次桌面翻译的根因。这里给一条常驻横幅——否则用户只会
  // 觉得「修复没生效」。附带原因（如 `No module named 'tomlkit'`），因为「内核
  // 目录齐全、health 报 true、任务却回落 legacy」这种事故只有原因能定位。
  const [legacyPipeline, setLegacyPipeline] = useState<string | null>(null);

  // R-17：桌面壳的运行期健康看门狗在连续 3 次 `/api/health` 失败（≈90 s）后
  // emit `backend-unresponsive`。现场审计里 sidecar 被系统/安全软件整体 suspend
  // 时，前端只能表现为「进度条不动」，用户无法区分「在解析」与「被挂起」。
  // 这里只做可见化：不自动重启（任务状态只在 sidecar 内存里，重启等于丢任务）。
  const [backendStuck, setBackendStuck] = useState(false);

  useEffect(() => {
    let cancelled = false;
    let dispose: (() => void) | undefined;
    void (async () => {
      try {
        const { listen } = await import("@tauri-apps/api/event");
        const offUnresponsive = await listen("backend-unresponsive", () =>
          setBackendStuck(true),
        );
        const offRecovered = await listen("backend-recovered", () =>
          setBackendStuck(false),
        );
        if (cancelled) {
          offUnresponsive();
          offRecovered();
          return;
        }
        dispose = () => {
          offUnresponsive();
          offRecovered();
        };
      } catch {
        // 浏览器开发态没有 Tauri 事件通道：横幅不出现，其余功能不受影响。
      }
    })();
    return () => {
      cancelled = true;
      dispose?.();
    };
  }, []);

  useEffect(() => {
    let cancelled = false;
    let timer = 0;
    let attempts = 0;
    const MAX_ATTEMPTS = 45;
    // sidecar 启动比首帧慢：单次探测在「服务还没起来」时只会静默失败，
    // 横幅就永远不出现。按 ReadyGate 的节奏重试；内核深度探测要真正 import
    // 一次内核（约 2.6s），所以 pending 期间继续等，别把浅结论当定论。
    const poll = () => {
      if (cancelled) return;
      getHealth()
        .then((h) => {
          if (cancelled) return;
          if (h?.next_kernel === false) {
            setLegacyPipeline(h.next_kernel_reason || "");
            return;
          }
          if (h?.next_kernel_probe_pending) {
            attempts += 1;
            if (attempts < MAX_ATTEMPTS) timer = window.setTimeout(poll, 1000);
            return;
          }
          setLegacyPipeline(null);
        })
        .catch(() => {
          attempts += 1;
          if (!cancelled && attempts < MAX_ATTEMPTS) {
            timer = window.setTimeout(poll, attempts < 5 ? 300 : 1000);
          }
        });
    };
    poll();
    return () => {
      cancelled = true;
      if (timer) window.clearTimeout(timer);
    };
  }, []);

  // data-theme 挂在 <html> 上：tokens.css 的暗色变量覆盖与原生控件
  // color-scheme 都依赖它；body 背景同步，避免 overscroll 露白。
  useEffect(() => {
    document.documentElement.dataset.theme = dark ? "dark" : "light";
    document.body.style.background = dark ? "#14161b" : "#f5f6fa";
  }, [dark]);

  return (
    <ConfigProvider
      locale={lang === "zh-CN" ? zhCN : enUS}
      theme={{
        algorithm: dark ? antdTheme.darkAlgorithm : antdTheme.defaultAlgorithm,
        token: {
          colorPrimary: BRAND,
          colorLink: BRAND,
          borderRadius: 6,
        },
      }}
    >
      <div
        style={{
          minHeight: "100vh",
          background: "var(--color-bg)",
          color: "var(--color-text-primary)",
          transition: "background var(--motion-normal) ease",
        }}
      >
        <header
          style={{
            position: "sticky",
            top: 0,
            zIndex: 100,
            display: "flex",
            alignItems: "center",
            gap: 12,
            padding: "10px 20px",
            background: "var(--color-surface)",
            borderBottom: "1px solid var(--color-border)",
          }}
        >
          <div>
            <strong style={{ fontSize: 16 }}>PDFMathTranslate</strong>
            <div style={{ fontSize: 12, opacity: 0.6 }}>{t("ui.brand_subtitle")}</div>
          </div>
          <span style={{ flex: 1 }} />
          <Space size={8}>
            <Button
              type="text"
              icon={dark ? <SunOutlined /> : <MoonOutlined />}
              onClick={() => toggleTheme()}
              aria-label={dark ? t("ui.theme_light_label") : t("ui.theme_dark_label")}
            >
              {dark ? t("ui.theme_light_label") : t("ui.theme_dark_label")}
            </Button>
            <Button
              type="text"
              onClick={() => {
                switchLang(lang === "zh-CN" ? "en" : "zh-CN");
              }}
            >
              {lang === "zh-CN" ? "English" : "中文"}
            </Button>
            <Button
              type="text"
              icon={<SettingOutlined />}
              onClick={() => setSettingsOpen(true)}
            >
              {t("ui.header_settings")}
            </Button>
          </Space>
        </header>
        {legacyPipeline !== null && (
          <Alert
            banner
            type="warning"
            showIcon
            message={t("ui.legacy_pipeline")}
            description={
              legacyPipeline
                ? t("ui.legacy_pipeline_reason", { reason: legacyPipeline })
                : undefined
            }
            style={{ borderRadius: 0 }}
          />
        )}
        {backendStuck && (
          <Alert
            banner
            type="error"
            showIcon
            message={t("ui.backend_stuck")}
            style={{ borderRadius: 0 }}
          />
        )}
        <main>
          <ReadyGate>{children}</ReadyGate>
        </main>
      </div>
      {settingsOpen && (
        <Suspense fallback={null}>
          <SettingsDrawer
            open={settingsOpen}
            onClose={() => setSettingsOpen(false)}
          />
        </Suspense>
      )}
    </ConfigProvider>
  );
}
