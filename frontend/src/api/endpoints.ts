/** 类型化端点封装：业务代码只依赖这些函数与 types.ts。 */

import { api } from "./client";
import type { EngineInfo, GlossaryInfo, TaskState } from "./types";

export const INGEST_BACKENDS = ["auto", "mineru", "marker", "jina"] as const;
export type IngestBackend = (typeof INGEST_BACKENDS)[number];

/**
 * 就绪探针。``next_kernel`` 表示内置 pdf2zh_next 内核是否可用：false 时所有
 * 任务都会回落到 legacy BabelDOC 管线（magicpdf 的目录/重排修复不生效）。
 */
export function getHealth(): Promise<{
  status: string;
  tasks: number;
  next_kernel?: boolean;
  /** 内核深度探测（真的 import 一次）的失败原因；null 表示可用/尚未出结论。 */
  next_kernel_reason?: string | null;
  /** 深度探测还在后台跑：此时 next_kernel=true 只是「目录在」的浅结论。 */
  next_kernel_probe_pending?: boolean;
}> {
  return api().get("/api/health");
}

export function getEngines(): Promise<EngineInfo[]> {
  return api().get("/api/engines");
}

export function listTasks(): Promise<TaskState[]> {
  return api().get("/api/tasks");
}

export function getTask(taskId: string): Promise<TaskState> {
  return api().get(`/api/tasks/${taskId}`);
}

export interface SubmitParams {
  /** 批量上传：一个或多个文件，逐个以重复的 ``files`` 部件发送。 */
  files?: File[];
  sourcePath?: string;
  targetLang: string;
  sourceLang: string;
  engine: string;
  threads?: number;
  pageRange?: string;
  parseEngine?: string;
  ingestBackend?: IngestBackend;
  modeChoice?: string;
  ocrMode?: string;
  /** magicpdf(MinerU) 链路的 OCR 三态。独立于 ocrMode —— 后者属 BabelDOC。 */
  magicpdfOcrMode?: string;
  backend?: string;
  jinaModel?: string;
  jinaRevision?: string;
  jinaPrompt?: string;
  jinaDevice?: string;
  jinaDpi?: number;
  jinaMaxPixels?: number;
  jinaMaxNewTokens?: number;
  jinaTimeout?: number;
  jinaCacheDir?: string;
  jinaMinCoverage?: number;
  jinaOffline?: boolean;
  outputDir?: string;
  ignoreCache?: boolean;
  glossaryNames?: string[];
  /** MinerU 显存预算（GB，空=auto 自动保守估算），对应 MINERU_VIRTUAL_VRAM_SIZE。 */
  mineruVramSize?: string;
  /** MinerU 处理窗口页数（空=引擎默认），对应 MINERU_PROCESSING_WINDOW_SIZE。 */
  mineruWindowSize?: string;
  /** MinerU 显式解析方法（auto/ocr/txt，空=跟随 OCR 开关）。 */
  mineruParseMethod?: string;
  /** MinerU 解析后端（pipeline/hybrid/vlm，空=pipeline 本地后端）。 */
  mineruBackend?: string;
  /** v3 flight-recorder trace（magicpdf 链路生效），对应 CLI --trace。 */
  traceEnabled?: boolean;
  /** trace 输出根目录（JSONL→<dir>/trace/，审计→<dir>/audit/），对应 CLI --trace-dir。 */
  traceDir?: string;
}

export function submitTask(params: SubmitParams): Promise<{ task_id: string }> {
  const form = new FormData();
  for (const f of params.files ?? []) {
    if (f) form.append("files", f);
  }
  if (params.sourcePath) form.append("source_path", params.sourcePath);
  form.append("target_lang", params.targetLang);
  form.append("source_lang", params.sourceLang);
  form.append("engine", params.engine);
  form.append("threads", String(params.threads ?? 4));
  if (params.pageRange) form.append("page_range", params.pageRange);
  if (params.parseEngine) form.append("parse_engine", params.parseEngine);
  if (params.ingestBackend) form.append("ingest_backend", params.ingestBackend);
  if (params.modeChoice && params.modeChoice !== "auto") {
    form.append("mode_choice", params.modeChoice);
  }
  if (params.ocrMode) form.append("ocr_mode", params.ocrMode);
  // 必须显式发送（哪怕是 "auto"）：不发送时后端会退回把 ocr_mode 当作
  // magicpdf 侧开关的 legacy 兼容分支，于是「BabelDOC 黑字白底」这个
  // 明确标注了非 OCR 的选项会真的打开 MinerU OCR。
  if (params.magicpdfOcrMode) {
    form.append("magicpdf_ocr_mode", params.magicpdfOcrMode);
  }
  if (params.backend) form.append("backend", params.backend);
  if (params.jinaModel) {
    form.append("jina_model", params.jinaModel);
    form.append("jina_revision", params.jinaRevision ?? "");
  } else if (params.jinaRevision) {
    form.append("jina_revision", params.jinaRevision);
  }
  if (params.jinaPrompt) form.append("jina_prompt", params.jinaPrompt);
  if (params.jinaDevice) form.append("jina_device", params.jinaDevice);
  if (typeof params.jinaDpi === "number") {
    form.append("jina_dpi", String(params.jinaDpi));
  }
  if (typeof params.jinaMaxPixels === "number") {
    form.append("jina_max_pixels", String(params.jinaMaxPixels));
  }
  if (typeof params.jinaMaxNewTokens === "number") {
    form.append("jina_max_new_tokens", String(params.jinaMaxNewTokens));
  }
  if (typeof params.jinaTimeout === "number") {
    form.append("jina_timeout", String(params.jinaTimeout));
  }
  if (params.jinaCacheDir) form.append("jina_cache_dir", params.jinaCacheDir);
  if (typeof params.jinaMinCoverage === "number") {
    form.append("jina_min_coverage", String(params.jinaMinCoverage));
  }
  if (typeof params.jinaOffline === "boolean") {
    form.append("jina_offline", String(params.jinaOffline));
  }
  if (params.outputDir) form.append("output_dir", params.outputDir);
  form.append("ignore_cache", String(!!params.ignoreCache));
  if (params.mineruVramSize) form.append("mineru_vram_size", params.mineruVramSize);
  if (params.mineruWindowSize) form.append("mineru_window_size", params.mineruWindowSize);
  if (params.mineruParseMethod) form.append("mineru_parse_method", params.mineruParseMethod);
  if (params.mineruBackend) form.append("mineru_backend", params.mineruBackend);
  if (params.traceEnabled) form.append("trace_enabled", "true");
  if (params.traceDir) form.append("trace_dir", params.traceDir);
  if (params.glossaryNames?.length) {
    form.append("glossary_files", params.glossaryNames.join(","));
  }
  return api().postForm("/api/tasks", form);
}

export type TaskAction = "pause" | "resume" | "skip";

export function controlTask(
  taskId: string,
  action: TaskAction,
): Promise<Record<string, unknown>> {
  return api().request(`POST`, `/api/tasks/${taskId}/${action}`);
}

export function cancelTask(taskId: string): Promise<{ cancelled: boolean }> {
  return api().request("DELETE", `/api/tasks/${taskId}`);
}

/* ── 词表库（设置界面） ──────────────────────────────────────────── */

export function listGlossaries(): Promise<GlossaryInfo[]> {
  return api().get("/api/glossaries");
}

export function importGlossary(
  file: File,
  name?: string,
): Promise<GlossaryInfo> {
  const form = new FormData();
  form.append("file", file);
  if (name) form.append("name", name);
  return api().postForm("/api/glossaries", form);
}

export function glossaryDownloadUrl(name: string): string {
  return `${resolveApiBaseForHref()}/api/glossaries/${encodeURIComponent(name)}/download`;
}

/* ── 引擎凭据（设置界面） ────────────────────────────────────────── */

export interface EngineEnvStatus {
  key: string;
  configured: boolean;
  /** 脱敏回显（如 "sk-••••ab12"），未配置为空串 */
  masked: string;
}

export function getEngineEnvs(engineName: string): Promise<{
  name: string;
  envs: EngineEnvStatus[];
}> {
  return api().get(`/api/engines/${encodeURIComponent(engineName)}/envs`);
}

export function updateEngineEnvs(
  engineName: string,
  envs: Record<string, string>,
): Promise<{ name: string; envs: EngineEnvStatus[] }> {
  return api().request("PUT", `/api/engines/${encodeURIComponent(engineName)}/envs`, { envs });
}

/* ── 引擎自检 / 运行指标 ─────────────────────────────────────────── */

export interface EngineMetrics {
  name: string;
  requests: number;
  ok: number;
  errors: number;
  rate_limited: number;
  cache_hits: number;
  avg_latency_s: number;
  last_error?: string;
}

export interface EngineTestResult {
  ok: boolean;
  engine: string;
  latency_ms: number;
  sample?: string;
  error?: string;
}

/** 用一次真实请求探测引擎（用户主动触发；后端永远 200 + ok 字段）。 */
export function testEngine(engineName: string): Promise<EngineTestResult> {
  return api().request("POST", `/api/engines/${encodeURIComponent(engineName)}/test`, {});
}

export function getEngineMetrics(engineName: string): Promise<EngineMetrics> {
  return api().get(`/api/engines/${encodeURIComponent(engineName)}/metrics`);
}

/* ── 翻译缓存维护 ───────────────────────────────────────────────── */

export interface CacheStats {
  db_path: string;
  rows: number | null;
  /** 旧库（v1）行数上界估计（max(id)，O(1)）。 */
  legacy_rows_estimate: number | null;
  size_bytes: number;
  size_mb: number;
  memo_entries: number;
}

export interface CacheMaintenanceResult {
  deleted: number;
  deleted_v2?: number;
  deleted_legacy?: number;
  before: CacheStats;
  after: CacheStats;
  vacuum?: boolean;
}

export interface CacheMigrationStatus {
  running: boolean;
  done: boolean;
  error: string;
  copied: number;
  scanned: number;
  last_id: number;
}

export function getCacheStats(): Promise<CacheStats> {
  return api().get("/api/cache/stats");
}

/** 只保留最新 maxRows 行；vacuum 为真时额外归还磁盘空间（大库较慢）。 */
export function pruneCache(
  maxRows: number,
  vacuum = false,
  includeLegacy = true,
): Promise<CacheMaintenanceResult> {
  return api().request("POST", "/api/cache/prune", {
    max_rows: maxRows,
    vacuum,
    include_legacy: includeLegacy,
  });
}

/** 清空翻译缓存（不删除已生成的 PDF）。 */
export function clearCache(): Promise<CacheMaintenanceResult> {
  return api().request("DELETE", "/api/cache");
}

/** 后台把旧库迁移到哈希主键表（幂等，不删除旧库）。 */
export function startCacheMigration(batch = 2000): Promise<{ started: boolean; reason?: string }> {
  return api().request("POST", "/api/cache/migrate", { batch });
}

export function getCacheMigrationStatus(): Promise<CacheMigrationStatus> {
  return api().get("/api/cache/migrate");
}

/* ── 翻译节流设置（设置抽屉） ──────────────────────────────────────── */

export interface TranslationSettings {
  /** 当前生效的请求间隔（秒）；0 = 不限速。 */
  min_request_interval: number;
  /** 后端允许的上限（秒），UI 据此给出提示。 */
  max_request_interval: number;
  /** 用户是否显式配过间隔（决定回显"未设置还是 0"）。 */
  configured: boolean;
  /** 用户配置的每分钟请求数；0 = 显式不限速，未配置时看 configured_rpm。 */
  max_requests_per_minute: number;
  max_requests_per_minute_limit: number;
  configured_rpm: boolean;
  /** 匿名网页引擎在用户未配置时的默认 RPM（google/bing → 60）。 */
  engine_default_rpm: Record<string, number>;
  /** 备用引擎链（逗号分隔）；主引擎失败时按顺序切换。 */
  fallback_engines: string;
  fallback_engines_env: string;
  sources: {
    config: number | string | null;
    env: number | string | null;
    rpm_config: number | string | null;
    rpm_env: number | string | null;
  };
}

export function getTranslationSettings(): Promise<TranslationSettings> {
  return api().get("/api/settings/translation");
}

/** 写入节流设置；间隔/RPM 传 "" 或 null 表示清除，回到引擎默认。 */
export function updateTranslationSettings(
  interval: number | "" | null,
  rpm?: number | "" | null,
  fallbackEngines?: string | null,
): Promise<{
  min_request_interval: number;
  max_requests_per_minute: number | null;
  fallback_engines: string;
  effective: number;
}> {
  const payload: Record<string, number | string> = {
    min_request_interval: interval ?? "",
  };
  if (rpm !== undefined) payload.max_requests_per_minute = rpm ?? "";
  if (fallbackEngines !== undefined) payload.fallback_engines = fallbackEngines ?? "";
  return api().request("PUT", "/api/settings/translation", payload);
}

/* ── 模型管理 / 可用性探测 ───────────────────────────────────────── */

export interface DoclayoutModelStatus {
  path: string;
  exists: boolean;
  size_bytes: number;
  sha_ok: boolean;
  downloading: boolean;
  last_error: string | null;
}

export function getDoclayoutModelStatus(): Promise<DoclayoutModelStatus> {
  return api().get("/api/models/doclayout");
}

export function downloadDoclayoutModel(): Promise<{ started: boolean; reason?: string }> {
  return api().request("POST", "/api/models/doclayout/download");
}

export interface GpuProviderStatus {
  onnxruntime_version: string;
  target_path: string;
  cuda_dll_present: boolean;
  cuda_dll_size_bytes: number;
  available_providers: string[];
  cuda_active: boolean;
  downloading: boolean;
  progress_bytes: number;
  total_bytes: number;
  done: boolean;
  last_error: string | null;
}

export function getGpuProviderStatus(): Promise<GpuProviderStatus> {
  return api().get("/api/gpu/provider");
}

export function downloadGpuProvider(): Promise<{ started: boolean; reason?: string }> {
  return api().request("POST", "/api/gpu/provider/download");
}

export function removeGpuProvider(): Promise<{ removed: boolean }> {
  return api().request("POST", "/api/gpu/provider/remove");
}

export interface SelftestMagicpdfResult {
  ok: boolean;
  backend: string;
  hint: string;
  /** MinerU 隔离 venv 的 torch 是否 CUDA 可用（子进程解析实际使用）。 */
  mineru_cuda: boolean;
  mineru_venv: string;
}

export function selftestMagicpdf(): Promise<SelftestMagicpdfResult> {
  return api().get("/api/selftest/magicpdf");
}

export function pickDirectory(title?: string): Promise<{ path: string; error?: string }> {
  return api().request("POST", "/api/pick-directory", { title: title ?? "" });
}

export interface MineruSetupStatus {
  running: boolean;
  done: boolean;
  error: string | null;
  interpreter: string | null;
}

export function setupMineru(): Promise<{ started: boolean; reason?: string }> {
  return api().request("POST", "/api/setup/mineru");
}

export function getMineruSetupStatus(): Promise<MineruSetupStatus> {
  return api().get("/api/setup/mineru");
}

/** 启用 MinerU GPU：后台把隔离 venv 的 torch 升级为 CUDA 版。 */
export function setupMineruCuda(): Promise<{ started: boolean; reason?: string }> {
  return api().request("POST", "/api/setup/mineru/cuda");
}

export function getMineruCudaSetupStatus(): Promise<MineruSetupStatus> {
  return api().get("/api/setup/mineru/cuda");
}

export interface JinaSetupStatus {
  running: boolean;
  done: boolean;
  error: string | null;
  interpreter: string | null;
}

export interface JinaSelftestResult {
  ok: boolean;
  interpreter: string;
  hint: string;
}

export function selftestJina(): Promise<JinaSelftestResult> {
  return api().get("/api/selftest/jina");
}

export function setupJina(): Promise<{ started: boolean; reason?: string }> {
  return api().request("POST", "/api/setup/jina");
}

export function getJinaSetupStatus(): Promise<JinaSetupStatus> {
  return api().get("/api/setup/jina");
}

/** 结果文件下载地址（浏览器原生 GET，尊重 apiBase 解析链）。 */
export function artifactUrl(taskId: string, index: number): string {
  const base = resolveApiBaseForHref();
  return `${base}/api/tasks/${taskId}/artifacts/${index}`;
}

/** 批量任务「全部下载（ZIP）」地址。 */
export function resultZipUrl(taskId: string): string {
  const base = resolveApiBaseForHref();
  return `${base}/api/tasks/${taskId}/result-zip`;
}

function resolveApiBaseForHref(): string {
  // 与 client.resolveApiBase 相同的解析链（避免循环导入的轻量复制）
  const injected =
    typeof window !== "undefined" ? window.__PDF2ZH_RUNTIME__?.apiBase : undefined;
  if (injected) return injected.replace(/\/+$/, "");
  try {
    const overridden = window.localStorage.getItem("pdf2zh.apiBase");
    if (overridden) return overridden.replace(/\/+$/, "");
  } catch {
    /* ignore */
  }
  const envBase = import.meta.env.VITE_API_BASE as string | undefined;
  return envBase ? envBase.replace(/\/+$/, "") : "";
}
