/** 仪表盘主页：上传 → 配置（基础+高级） → 提交 → 执行状态（ProgressPanel） → 结果下载与预览。 */

import {
  Alert,
  Button,
  Card,
  Collapse,
  Divider,
  Form,
  Input,
  InputNumber,
  List,
  Progress as MiniProgress,
  Row,
  Col,
  Select,
  Steps,
  Space,
  Switch,
  Tag,
  Upload,
  Typography,
} from "antd";
import {
  FolderOpenOutlined,
  InboxOutlined,
} from "@ant-design/icons";
import { lazy, Suspense, useEffect, useMemo, useState } from "react";
import { useTranslation } from "react-i18next";
import {
  artifactUrl,
  getTask,
  INGEST_BACKENDS,
  listGlossaries,
  listTasks,
  selftestMagicpdf,
  pickDirectory,
} from "../api/endpoints";
import type { IngestBackend } from "../api/endpoints";
import type { ResultFile, TaskState } from "../api/types";
import { isTerminal } from "../api/types";
import { isTauri, pickExistingDirectory } from "../api/nativeSave";
import {
  buildEngineOptions,
  engineFilterOption,
} from "../components/engineOptions";
import { useAppStore } from "../stores/taskStore";
import { hasDiagnostics } from "../utils/diagnostics";
import ProgressPanel, { statusLabelKey } from "./ProgressPanel";
import { ArtifactRow, BatchSaveToFolder, ZipDownload } from "../components/ArtifactPanel";

// pdfjs-dist（主库 ~1MB + worker 1.26MB）仅在预览渲染时才需要；
// 惰性加载把它拆出首屏 bundle。
const PdfPreview = lazy(() => import("./PdfPreview"));
// 诊断面板只在有诊断数据时才渲染：惰性加载让它不进首屏 chunk。
const DiagnosticsPanel = lazy(() => import("./DiagnosticsPanel"));

const LANGS = [
  "auto", "zh-CN", "zh-TW", "en", "ja", "ko",
  "fr", "de", "ru", "es", "it", "pt", "ar", "hi",
];

function StatusTag({ status }: { status: string }) {
  const { t } = useTranslation();
  const key = statusLabelKey(status);
  const color =
    status === "completed"
      ? "green"
      : status === "failed" || status === "cancelled"
        ? "red"
        : status === "paused"
          ? "orange"
          : "blue";
  return <Tag color={color}>{key ? t(key) : status}</Tag>;
}

export default function Dashboard() {
  const { t } = useTranslation();
  const [form] = Form.useForm();

  const engines = useAppStore((s) => s.engines);
  const enginesLoading = useAppStore((s) => s.enginesLoading);
  const tasks = useAppStore((s) => s.tasks);
  const activeId = useAppStore((s) => s.activeId);
  const connected = useAppStore((s) => s.connected);
  const submitting = useAppStore((s) => s.submitting);
  const error = useAppStore((s) => s.error);
  const logs = useAppStore((s) => s.logs);
  const bootstrap = useAppStore((s) => s.bootstrap);
  const submit = useAppStore((s) => s.submit);
  const control = useAppStore((s) => s.control);
  const cancelActive = useAppStore((s) => s.cancelActive);

  const [glossaryOptions, setGlossaryOptions] = useState<
    { value: string; label: string }[]
  >([]);
  const [magicpdfOk, setMagicpdfOk] = useState<boolean | null>(null);
  const [previewIndex, setPreviewIndex] = useState(0);
  const [initialOutputDir, setInitialOutputDir] = useState("");

  useEffect(() => {
    let stored = "";
    try {
      stored = window.localStorage.getItem("pdf2zh.outputDir") ?? "";
    } catch {
      /* ignore */
    }
    setInitialOutputDir(stored);
    if (stored) form.setFieldValue("output_dir", stored);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  useEffect(() => {
    listGlossaries()
      .then((items) =>
        setGlossaryOptions(
          items
            .filter((g) => !g.error)
            .map((g) => ({
              value: g.name,
              label: `${g.name} · ${g.entries ?? 0}`,
            })),
        ),
      )
      .catch(() => {
        /* 服务未就绪时静默 */
      });
    selftestMagicpdf()
      .then((r) => setMagicpdfOk(r.ok))
      .catch(() => setMagicpdfOk(null));
  }, []);

  useEffect(() => {
    void bootstrap();
  }, [bootstrap]);

  const engineOptions = useMemo(
    () => buildEngineOptions(engines, t),
    [engines, t],
  );

  // engine 是必填项，提交时会被强制造一个值（onSubmit 里 `|| "google"`），
  // 但那份默认值从没和注册表核对过：后端去掉/改名某个服务后，表单里会留着一个
  // 不存在的 id 并被原样提交。这里在选项到达后校正一次 —— 只在当前值确实不在
  // 列表里时才写，用户自己选过的值不动。
  useEffect(() => {
    if (engineOptions.length === 0) return;
    const current = form.getFieldValue("engine");
    if (engineOptions.some((o) => o.value === current)) return;
    form.setFieldValue("engine", engineOptions[0].value);
  }, [engineOptions, form]);

  const active: TaskState | null = activeId ? tasks[activeId] ?? null : null;

  // 历史任务：新任务在前；至少一条即展示。
  const history: TaskState[] = useMemo(
    () =>
      Object.values(tasks).sort(
        (a, b) => (b.created_at ?? 0) - (a.created_at ?? 0),
      ),
    [tasks],
  );

  useEffect(() => {
    void refreshHistory();
    const timer = window.setInterval(() => void refreshHistory(), 15000);
    return () => window.clearInterval(timer);
  }, []);

  async function refreshHistory() {
    try {
      const list = await listTasks();
      useAppStore.setState((s) => {
        const merged = { ...s.tasks };
        for (const task of list) merged[task.task_id] = task;
        return { tasks: merged };
      });
    } catch {
      /* ignore */
    }
  }

  async function refreshArtifacts() {
    if (!activeId) return;
    try {
      const full = await getTask(activeId);
      useAppStore.setState((s) => ({
        tasks: { ...s.tasks, [activeId]: full },
      }));
    } catch {
      /* 忽略 */
    }
  }

  useEffect(() => {
    if (active && isTerminal(active.status)) void refreshArtifacts();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [active?.status]);

  // 切换任务时预览回到第一个产物。
  useEffect(() => {
    setPreviewIndex(0);
  }, [activeId]);

  async function onSubmit(values: Record<string, unknown>) {
    // 批量提交：fileList 中的所有文件作为一个批量任务发送；
    // 后端按数量自动路由单文件/批量执行器（逐文件进度 + 结果 ZIP）。
    const picked = Array.isArray(values.file) ? values.file : [];
    const blobs = picked
      .map((f: { originFileObj?: File | null }) => f?.originFileObj ?? null)
      .filter((b: File | null): b is File => !!b);
    if (
      blobs.length === 0 ||
      useAppStore.getState().submitting // 读 store 实时值，防闭包竞态重复提交
    )
      return;
    const taskId = await submit({
      files: blobs,
      targetLang: (values.target_lang as string) || "zh-CN",
      sourceLang: (values.source_lang as string) || "auto",
      engine: (values.engine as string) || "google",
      threads: values.threads as number,
      pageRange: (values.page_range as string) || undefined,
      parseEngine: (values.parse_engine as string) || "auto",
      ingestBackend: (values.ingest_backend as IngestBackend) || "auto",
      modeChoice: (values.mode_choice as string) || "auto",
      ocrMode: (values.ocr_mode as string) || "auto",
      magicpdfOcrMode: (values.magicpdf_ocr_mode as string) || "auto",
      backend: (values.backend as string) || "auto",
      jinaModel: ((values.jina_model as string) || "").trim(),
      jinaRevision: ((values.jina_revision as string) || "").trim(),
      jinaPrompt: ((values.jina_prompt as string) || "").trim(),
      jinaDevice: ((values.jina_device as string) || "auto").trim(),
      jinaDpi: values.jina_dpi as number | undefined,
      jinaMaxPixels: values.jina_max_pixels as number | undefined,
      jinaMaxNewTokens: values.jina_max_new_tokens as number | undefined,
      jinaTimeout: values.jina_timeout as number | undefined,
      jinaCacheDir: ((values.jina_cache_dir as string) || "").trim(),
      jinaMinCoverage: values.jina_min_coverage as number | undefined,
      jinaOffline: !!values.jina_offline,
      outputDir: ((values.output_dir as string) || "").trim(),
      ignoreCache: !!values.ignore_cache,
      glossaryNames: (values.glossary_names as string[]) || [],
      // InputNumber 产出 number 而非 string；后端要的是纯数字字符串
      // （写进 MINERU_VIRTUAL_VRAM_SIZE / MINERU_PROCESSING_WINDOW_SIZE）。
      mineruVramSize:
        values.mineru_vram_size != null && values.mineru_vram_size !== ""
          ? String(values.mineru_vram_size)
          : "",
      mineruWindowSize:
        values.mineru_window_size != null && values.mineru_window_size !== ""
          ? String(values.mineru_window_size)
          : "",
      mineruParseMethod: ((values.mineru_parse_method as string) || "").trim(),
      mineruBackend: ((values.mineru_backend as string) || "").trim(),
      traceEnabled: !!values.trace_enabled,
      traceDir: ((values.trace_dir as string) || "").trim(),
    });
    if (taskId) {
      // 任务已入列：清空待提交队列，避免同一文件被重复提交；
      // 输出目录跨会话记忆。
      form.setFieldValue("file", []);
      try {
        const outDir = ((values.output_dir as string) || "").trim();
        if (outDir) window.localStorage.setItem("pdf2zh.outputDir", outDir);
      } catch {
        /* ignore */
      }
    }
  }

  const artifacts: ResultFile[] = active?.result_files ?? [];
  const pickedFiles = (Form.useWatch("file", form) ?? []) as {
    name?: string;
  }[];
  const selectedGlossaries =
    (Form.useWatch("glossary_names", form) as string[] | undefined) ?? [];
  // 词表只在 BabelDOC 两条分支里被传下去（runtime_service 把 glossary_files
  // 只交给 babeldoc_next / legacy babeldoc 适配器），magicpdf 与 legacy 内核
  // 都收不到。此前 UI 只在 tooltip 里写「babeldoc 解析引擎生效」，而
  // parse_engine 默认是 auto —— 用户选词表、提交，词表被静默丢弃。
  const parseEngine = (Form.useWatch("parse_engine", form) as string) || "auto";
  const glossaryIgnored =
    selectedGlossaries.length > 0 && parseEngine !== "babeldoc";
  const selectedCount = pickedFiles.length;
  const selectedNames = pickedFiles
    .map((f) => f.name)
    .filter((n): n is string => !!n);

  const currentStep =
    !active ? (selectedCount > 0 ? 1 : 0) : isTerminal(active.status) ? 3 : 2;

  return (
    <div style={{ maxWidth: 1280, margin: "0 auto", padding: 24 }}>
      {error && <Alert type="error" showIcon message={error} />}

      <Steps
        current={currentStep}
        style={{ marginBottom: 24 }}
        items={[
          { title: t("ui.section_upload") },
          { title: t("ui.section_config") },
          { title: t("ui.progress_translate") },
          { title: t("ui.section_preview") },
        ]}
      />

      <Row gutter={[24, 24]}>
        <Col xs={24} lg={15}>

      <Form
        form={form}
        layout="vertical"
        onFinish={onSubmit}
        initialValues={{
          target_lang: "zh-CN",
          source_lang: "auto",
          // engine 故意不给初值：注册表到达前填 "google" 会让下拉框显示一个
          // 不存在于选项里的原始 id（冷启动预热可达数秒）。下面的 effect 在
          // engines 到达后写入真实可选项。
          threads: 4,
          parse_engine: "auto",
          ingest_backend: "auto",
          mode_choice: "auto",
          ocr_mode: "auto",
          magicpdf_ocr_mode: "auto",
          backend: "auto",
          jina_model: "",
          jina_revision: "",
          jina_prompt: "",
          jina_device: "auto",
          jina_dpi: undefined,
          jina_max_pixels: undefined,
          jina_max_new_tokens: undefined,
          jina_timeout: undefined,
          jina_cache_dir: "",
          jina_min_coverage: undefined,
          jina_offline: false,
          output_dir: initialOutputDir,
          mineru_vram_size: "",
          mineru_window_size: "",
          mineru_parse_method: "",
          mineru_backend: "",
          trace_enabled: false,
          trace_dir: "",
        }}
      >
        {/* 文件上传（支持多选/拖入多个，批量翻译） */}
        <Card
          title={t("ui.section_upload")}
          extra={
            selectedCount > 0 ? (
              <Typography.Text type="secondary" style={{ fontSize: 12 }}>
                {t("ui.upload_selected_prefix")}
                {/* 英文 "file(s)" 兜底 + 无条件用「、」连接：英文界面里
                    顿号也是错的。数量与分隔符都交给 i18n。 */}
                {selectedNames.length > 0
                  ? selectedNames.join(t("ui.list_separator"))
                  : t("ui.upload_selected_count", { count: selectedCount })}
              </Typography.Text>
            ) : undefined
          }
        >
          <Form.Item name="file" valuePropName="fileList" getValueFromEvent={(e) => e?.fileList}>
            <Upload.Dragger
              multiple
              accept=".pdf,.docx"
              beforeUpload={() => false}
              disabled={submitting}
            >
              <p className="ant-upload-drag-icon">
                <InboxOutlined />
              </p>
              <p className="ant-upload-text">{t("ui.upload_label_file")}</p>
              <p className="ant-upload-hint">{t("ui.upload_formats_hint")}</p>
            </Upload.Dragger>
          </Form.Item>
        </Card>

        {/* 翻译配置 */}
        <Card title={t("ui.section_config")} style={{ marginTop: 16 }}>
          <Space wrap size={12}>
            <Form.Item label={t("ui.config_lang_target")} name="target_lang">
              <Select style={{ width: 140 }} options={LANGS.map((l) => ({ value: l, label: l }))} />
            </Form.Item>
            <Form.Item label={t("ui.config_lang_source")} name="source_lang">
              <Select style={{ width: 140 }} options={LANGS.map((l) => ({ value: l, label: l }))} />
            </Form.Item>
            <Form.Item label={t("ui.config_engine")} name="engine">
              <Select
                style={{ width: 240 }}
                showSearch
                loading={enginesLoading}
                filterOption={engineFilterOption}
                placeholder={
                  enginesLoading ? t("ui.engine_loading") : t("ui.engine_select")
                }
                notFoundContent={
                  enginesLoading ? undefined : t("ui.engine_none")
                }
                options={engineOptions}
              />
            </Form.Item>
          </Space>

          <Collapse
            ghost
            items={[
              {
                key: "advanced",
                label: t("ui.config_advanced"),
                children: (
                  <Space direction="vertical" size={12} style={{ width: "100%" }}>
                    <Typography.Text strong>
                      {t("ui.config_section_processing", { defaultValue: "处理参数" })}
                    </Typography.Text>
                    <Space wrap size={12}>
                      <Form.Item label={t("ui.config_threads")} name="threads">
                        <InputNumber min={1} max={32} />
                      </Form.Item>
                      <Form.Item label={t("ui.config_pages")} name="page_range">
                        <Input placeholder="1-5, 8" style={{ width: 120 }} allowClear />
                      </Form.Item>
                      <Form.Item label={t("ui.config_parse_engine")} name="parse_engine" tooltip={t("ui.config_parse_engine_info")}>
                        <Select
                          style={{ width: 180 }}
                          options={[
                            { value: "auto", label: t("ui.config_parse_engine_auto") },
                            { value: "legacy", label: t("ui.config_parse_engine_legacy") },
                            { value: "babeldoc", label: t("ui.config_parse_engine_babeldoc") },
                            {
                              value: "magicpdf",
                              disabled: magicpdfOk === false,
                              label:
                                t("ui.config_parse_engine_magicpdf") +
                                (magicpdfOk === false
                                  ? ` · ${t("ui.parse_engine_unavailable")}`
                                  : ""),
                            },
                          ]}
                        />
                      </Form.Item>
                      <Form.Item
                        label={t("ui.config_ingest_backend")}
                        name="ingest_backend"
                        tooltip={t("ui.config_ingest_backend_info")}
                      >
                        <Select
                          style={{ width: 200 }}
                          options={INGEST_BACKENDS.map((value) => ({
                            value,
                            label: t(`ui.config_ingest_${value}`, {
                              defaultValue: value,
                            }),
                          }))}
                        />
                      </Form.Item>
                    </Space>
                    <Typography.Text strong>
                      {t("ui.config_section_jina", { defaultValue: "Jina OCR" })}
                    </Typography.Text>
                    <Space wrap size={12}>
                      <Form.Item
                        label={t("ui.config_jina_model")}
                        name="jina_model"
                        tooltip={t("ui.config_jina_model_info")}
                      >
                        <Input placeholder={t("ui.config_jina_default")} allowClear />
                      </Form.Item>
                      <Form.Item
                        label={t("ui.config_jina_revision")}
                        name="jina_revision"
                        tooltip={t("ui.config_jina_revision_info")}
                      >
                        <Input placeholder={t("ui.config_jina_default")} allowClear />
                      </Form.Item>
                      <Form.Item
                        label={t("ui.config_jina_prompt")}
                        name="jina_prompt"
                        tooltip={t("ui.config_jina_prompt_info")}
                      >
                        <Input placeholder={t("ui.config_jina_default")} allowClear />
                      </Form.Item>
                      <Form.Item
                        label={t("ui.config_jina_device")}
                        name="jina_device"
                        tooltip={t("ui.config_jina_device_info")}
                      >
                        <Select
                          style={{ width: 140 }}
                          options={[
                            { value: "auto", label: t("ui.config_jina_device_auto") },
                            { value: "cpu", label: t("ui.config_jina_device_cpu") },
                            { value: "cuda", label: t("ui.config_jina_device_cuda") },
                          ]}
                        />
                      </Form.Item>
                      <Form.Item
                        label={t("ui.config_jina_dpi")}
                        name="jina_dpi"
                        tooltip={t("ui.config_jina_dpi_info")}
                      >
                        <InputNumber min={72} max={600} step={10} precision={0} style={{ width: 120 }} />
                      </Form.Item>
                      <Form.Item
                        label={t("ui.config_jina_max_pixels")}
                        name="jina_max_pixels"
                        tooltip={t("ui.config_jina_max_pixels_info")}
                      >
                        <InputNumber
                          min={1_000_000}
                          max={64_000_000}
                          step={100_000}
                          precision={0}
                          style={{ width: 150 }}
                        />
                      </Form.Item>
                      <Form.Item
                        label={t("ui.config_jina_max_new_tokens")}
                        name="jina_max_new_tokens"
                        tooltip={t("ui.config_jina_max_new_tokens_info")}
                      >
                        <InputNumber
                          min={1}
                          max={32768}
                          step={256}
                          precision={0}
                          style={{ width: 150 }}
                        />
                      </Form.Item>
                      <Form.Item
                        label={t("ui.config_jina_timeout")}
                        name="jina_timeout"
                        tooltip={t("ui.config_jina_timeout_info")}
                      >
                        <InputNumber
                          min={1}
                          max={86400}
                          step={10}
                          precision={1}
                          style={{ width: 140 }}
                        />
                      </Form.Item>
                      <Form.Item
                        label={t("ui.config_jina_cache_dir")}
                        name="jina_cache_dir"
                        tooltip={t("ui.config_jina_cache_dir_info")}
                      >
                        <Input placeholder={t("ui.config_jina_default")} allowClear style={{ width: 260 }} />
                      </Form.Item>
                      <Form.Item
                        label={t("ui.config_jina_min_coverage")}
                        name="jina_min_coverage"
                        tooltip={t("ui.config_jina_min_coverage_info")}
                      >
                        <InputNumber
                          min={0}
                          max={1}
                          step={0.05}
                          precision={2}
                          style={{ width: 130 }}
                        />
                      </Form.Item>
                      <Form.Item
                        label={t("ui.config_jina_offline")}
                        name="jina_offline"
                        valuePropName="checked"
                        tooltip={t("ui.config_jina_offline_info")}
                      >
                        <Switch />
                      </Form.Item>
                    </Space>
                    <Typography.Text strong>
                      {t("ui.config_section_modes", { defaultValue: "模式与缓存" })}
                    </Typography.Text>
                    <Space wrap size={12}>
                      <Form.Item label={t("ui.config_mode")} name="mode_choice" tooltip={t("ui.config_mode_info")}>
                        <Select
                          style={{ width: 160 }}
                          options={[
                            { value: "auto", label: t("ui.config_mode_auto") },
                            { value: "quick", label: t("ui.config_mode_quick") },
                            { value: "standard", label: t("ui.config_mode_standard") },
                            { value: "quality", label: t("ui.config_mode_quality") },
                            { value: "babeldoc", label: t("ui.config_mode_babeldoc") },
                          ]}
                        />
                      </Form.Item>
                      <Form.Item label={t("ui.config_ocr_mode")} name="ocr_mode" tooltip={t("ui.config_ocr_mode_info")}>
                        <Select
                          style={{ width: 220 }}
                          options={[
                            { value: "auto", label: t("ui.config_ocr_mode_auto") },
                            { value: "on", label: t("ui.config_ocr_mode_on") },
                            { value: "off", label: t("ui.config_ocr_mode_off") },
                          ]}
                        />
                      </Form.Item>
                      {/* MinerU 链路自己的 OCR 三态。这是**唯一**真正跑 OCR 的开关：
                          上面的 ocr_mode 属 BabelDOC，只做黑字白底。二者语义独立，
                          必须分列，否则「（非 OCR）」的选项会因后端 legacy fallback
                          真的把 MinerU OCR 打开（api/endpoints.ts 现在也发这个字段）。 */}
                      <Form.Item
                        label={t("ui.config_magicpdf_ocr")}
                        name="magicpdf_ocr_mode"
                        tooltip={t("ui.config_magicpdf_ocr_info")}
                      >
                        <Select
                          style={{ width: 200 }}
                          options={[
                            { value: "auto", label: t("ui.config_magicpdf_ocr_auto") },
                            { value: "on", label: t("ui.config_magicpdf_ocr_on") },
                            { value: "off", label: t("ui.config_magicpdf_ocr_off") },
                          ]}
                        />
                      </Form.Item>
                      <Form.Item label={t("ui.config_ignore_cache")} name="ignore_cache" valuePropName="checked">
                        <Switch />
                      </Form.Item>
                    </Space>
                    <Typography.Text strong>
                      {t("ui.config_section_mineru", { defaultValue: "MinerU 与输出" })}
                    </Typography.Text>
                    <Space wrap size={12}>
                      <Form.Item label={t("ui.config_backend")} name="backend" tooltip={t("ui.config_backend_info")}>
                        <Select
                          style={{ width: 200 }}
                          options={[
                            { value: "auto", label: t("ui.config_backend_auto") },
                            { value: "cpu", label: t("ui.config_backend_cpu") },
                            { value: "cuda", label: t("ui.config_backend_cuda") },
                            { value: "dml", label: t("ui.config_backend_dml") },
                          ]}
                        />
                      </Form.Item>
                      <Form.Item
                        label={t("ui.config_mineru_vram")}
                        name="mineru_vram_size"
                        tooltip={t("ui.config_mineru_vram_info")}
                      >
                        {/* 数值字段此前是自由文本框：「6GB」「六」「0x10」都会
                            原样提交，而后端只接受纯 GB 数字（worker 写进
                            MINERU_VIRTUAL_VRAM_SIZE）。改用 InputNumber 并
                            给出区间。 */}
                        <InputNumber
                          style={{ width: 140 }}
                          min={4}
                          max={32}
                          step={1}
                          placeholder={t("ui.config_mineru_auto")}
                        />
                      </Form.Item>
                      <Form.Item
                        label={t("ui.config_mineru_window")}
                        name="mineru_window_size"
                        tooltip={t("ui.config_mineru_window_info")}
                      >
                        <InputNumber
                          style={{ width: 140 }}
                          min={1}
                          max={512}
                          step={8}
                          placeholder={t("ui.config_mineru_auto")}
                        />
                      </Form.Item>
                      <Form.Item
                        label={t("ui.config_mineru_parse_method")}
                        name="mineru_parse_method"
                        tooltip={t("ui.config_mineru_parse_method_info")}
                      >
                        {/* 「留空」与「auto」是两个不同的取值（留空=跟随上方
                            OCR 开关；auto=恒不 OCR，见 magicpdf_adapter
                            parse_method 推导），此前两者都显示「自动」，
                            用户无法分辨自己在哪个状态。 */}
                        <Select
                          style={{ width: 220 }}
                          allowClear
                          placeholder={t("ui.config_mineru_follow_ocr")}
                          options={[
                            {
                              value: "auto",
                              label: t("ui.config_mineru_auto_no_ocr"),
                            },
                            { value: "ocr", label: t("ui.config_mineru_ocr") },
                            { value: "txt", label: t("ui.config_mineru_txt") },
                          ]}
                        />
                      </Form.Item>
                      <Form.Item
                        label={t("ui.config_mineru_backend")}
                        name="mineru_backend"
                        tooltip={t("ui.config_mineru_backend_info")}
                      >
                        {/* 空值等价于 pipeline，而 pipeline 同时是一个选项，
                            所以占位符不能写「自动」。 */}
                        <Select
                          style={{ width: 200 }}
                          allowClear
                          placeholder={t("ui.config_mineru_default_pipeline")}
                          options={[
                            {
                              value: "pipeline",
                              label: t("ui.config_mineru_pipeline"),
                            },
                            { value: "hybrid", label: t("ui.config_mineru_hybrid") },
                            { value: "vlm", label: t("ui.config_mineru_vlm") },
                          ]}
                        />
                      </Form.Item>
                      <Form.Item
                        label={t("ui.config_trace_enabled")}
                        name="trace_enabled"
                        valuePropName="checked"
                        tooltip={t("ui.config_trace_enabled_info")}
                      >
                        <Switch />
                      </Form.Item>
                      <Form.Item
                        label={t("ui.config_trace_dir")}
                        name="trace_dir"
                        tooltip={t("ui.config_trace_dir_info")}
                      >
                        <Input
                          placeholder={t("ui.config_trace_dir_ph")}
                          allowClear
                        />
                      </Form.Item>
                      <Form.Item
                        label={t("ui.config_output_dir")}
                        name="output_dir"
                        tooltip={t("ui.config_output_dir_hint")}
                        style={{ minWidth: 320, flex: 1 }}
                      >
                        {/* 手输仍可用（高级场景），桌面壳内提供原生选夹一键填入。 */}
                        <Input
                          placeholder={t("ui.config_output_dir_ph")}
                          allowClear
                          addonAfter={
                            <FolderOpenOutlined
                              style={{ cursor: "pointer" }}
                              onClick={() => {
                                if (isTauri()) {
                                  void pickExistingDirectory(
                                    t("ui.download_folder_pick_title"),
                                  ).then((dir) => {
                                    if (dir) form.setFieldValue("output_dir", dir);
                                  });
                                } else {
                                  void pickDirectory(t("ui.download_folder_pick_title")).then((res) => {
                                    if (res?.path) form.setFieldValue("output_dir", res.path);
                                  });
                                }
                              }}
                            />
                          }
                        />
                      </Form.Item>
                    </Space>
                    {glossaryOptions.length > 0 && (
                      <>
                        <Form.Item
                          label={t("ui.config_glossary_files")}
                          name="glossary_names"
                          tooltip={t("ui.config_glossary_files_info")}
                          style={{ minWidth: 320, flex: 1 }}
                        >
                          <Select
                            mode="multiple"
                            allowClear
                            placeholder={t("ui.config_glossary_select_ph")}
                            options={glossaryOptions}
                            style={{ width: "100%" }}
                          />
                        </Form.Item>
                        {glossaryIgnored && (
                          <Alert
                            style={{ width: "100%", marginTop: 8 }}
                            showIcon
                            type={
                              parseEngine === "auto" ? "info" : "warning"
                            }
                            message={
                              parseEngine === "auto"
                                ? t("ui.glossary_needs_babeldoc_auto")
                                : t("ui.glossary_ignored")
                            }
                          />
                        )}
                      </>
                    )}
                  </Space>
                ),
              },
            ]}
          />

          <Button
            type="primary"
            htmlType="submit"
            loading={submitting}
            disabled={selectedCount === 0 || submitting}
            block
            size="large"
          >
            {selectedCount > 1
              ? `${t("ui.progress_translate")} · ${t("ui.batch_count", { count: selectedCount })}`
              : t("ui.progress_translate")}
          </Button>
        </Card>
      </Form>
        </Col>

        <Col xs={24} lg={9}>
          <div style={{ position: "sticky", top: 80, display: "grid", gap: 16 }}>
            {/* 执行状态（进度条 / 阶段 / 控制按钮 / 日志） */}
            {active && (
              <Card title={t("ui.section_progress")}>
                <ProgressPanel
                  task={active}
                  connected={connected}
                  logs={logs[active.task_id] ?? []}
                  onPause={() => void control("pause")}
                  onResume={() => void control("resume")}
                  onSkip={() => void control("skip")}
                  onCancel={() => void cancelActive()}
                />
              </Card>
            )}

            {/* 任务历史 */}
            {history.length > 0 && (
              <Card size="small" title={t("ui.task_history")}>
                <List
                  size="small"
                  dataSource={history.slice(0, 10)}
                  renderItem={(item) => (
                    <List.Item
                      style={{
                        cursor: "pointer",
                        background: item.task_id === activeId ? "var(--color-accent-soft)" : undefined,
                        borderRadius: 6,
                        paddingInline: 8,
                      }}
                      onClick={() => useAppStore.getState().setActive(item.task_id)}
                    >
                      <Space wrap size={10} style={{ width: "100%" }}>
                        <StatusTag status={item.status} />
                        <span style={{ fontFamily: "var(--text-font-mono)", fontSize: 12 }}>{item.task_id}</span>
                        <MiniProgress
                          percent={Math.round(item.progress)}
                          size="small"
                          style={{ width: 110, margin: 0 }}
                          showInfo={false}
                        />
                        <span style={{ fontSize: 12, opacity: 0.7 }}>
                          {Math.round(item.progress)}%
                        </span>
                        <span style={{ fontSize: 12, opacity: 0.55 }}>
                          {new Date(item.created_at * 1000).toLocaleString()}
                        </span>
                      </Space>
                    </List.Item>
                  )}
                />
              </Card>
            )}

            {/* 诊断与质量评分（深度面板） */}
            {active && hasDiagnostics(active) && (
              <Card size="small" title={t("ui.section_diagnostics")}>
                <Space direction="vertical" style={{ width: "100%" }}>
                  {active.diagnostic_summary && <div>{active.diagnostic_summary}</div>}
                  {active.quality_scores && (
                    <Space wrap>
                      {Object.entries(active.quality_scores).map(([k, v]) => (
                        <Tag key={k}>
                          {k}: {typeof v === "number" ? v.toFixed(2) : String(v)}
                        </Tag>
                      ))}
                    </Space>
                  )}
                  <Suspense fallback={null}>
                    <DiagnosticsPanel task={active} />
                  </Suspense>
                </Space>
              </Card>
            )}
          </div>
        </Col>
      </Row>

      {/* 预览与下载 */}
      {activeId && (
        <Card title={t("ui.section_preview")} style={{ marginTop: 24 }}>
          {/* 批量失败明细 */}
          {(active?.failed_files ?? 0) > 0 && (
            <Alert
              type="warning"
              showIcon
              style={{ marginBottom: 12 }}
              message={t("ui.batch_failed_files", { count: active?.failed_files ?? 0 })}
              description={
                <List
                  size="small"
                  dataSource={active?.file_failures ?? []}
                  renderItem={(item) => (
                    <List.Item style={{ paddingInline: 0 }}>
                      <Typography.Text delete style={{ fontSize: 12 }}>
                        {item.file}
                      </Typography.Text>
                      <Typography.Text type="secondary" style={{ fontSize: 12, marginLeft: 8 }}>
                        {item.error}
                      </Typography.Text>
                    </List.Item>
                  )}
                />
              }
            />
          )}
          {artifacts.length > 0 ? (
            <Space direction="vertical" size={12} style={{ width: "100%" }}>
              <Space wrap size={8}>
                <ZipDownload
                  taskId={activeId}
                  zipName={active?.result_zip_name ?? null}
                />
                {isTauri() && artifacts.length > 1 && (
                  <BatchSaveToFolder
                    items={artifacts.map((f, i) => ({
                      name: f.name || `artifact-${i}`,
                      url: artifactUrl(activeId, i),
                    }))}
                  />
                )}
                <Typography.Text type="secondary" style={{ fontSize: 12 }}>
                  {artifacts.some((f) => /\.pdf$/i.test(f.name || ""))
                    ? t("ui.preview_pick_hint")
                    : t("ui.preview_no_pdf_hint")}
                </Typography.Text>
              </Space>
              <List
                size="small"
                dataSource={artifacts.map((f, i) => ({
                  key: i,
                  name: f.name || `artifact-${i}`,
                  url: artifactUrl(activeId, i),
                  previewable: /\.pdf$/i.test(f.name || ""),
                }))}
                renderItem={(item) => (
                  <ArtifactRow
                    name={item.name}
                    url={item.url}
                    selected={item.previewable && previewIndex === item.key}
                    onSelect={
                      item.previewable ? () => setPreviewIndex(item.key) : undefined
                    }
                  />
                )}
              />
              <Divider style={{ margin: "4px 0" }} />
              <Typography.Text strong>{t("ui.preview_title")}</Typography.Text>
              <Suspense
                fallback={
                  <div style={{ textAlign: "center", padding: 24, opacity: 0.6 }}>
                    {t("ui.loading")}
                  </div>
                }
              >
                <PdfPreview
                  key={previewIndex}
                  url={artifactUrl(
                    activeId,
                    Math.min(previewIndex, artifacts.length - 1),
                  )}
                />
              </Suspense>
            </Space>
          ) : null}
        </Card>
      )}
    </div>
  );
}



