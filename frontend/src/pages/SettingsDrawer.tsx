/**
 * 设置抽屉：外观（主题/语言）+ 翻译引擎凭据状态 + 专业词表库管理 +
 * 高级（API 地址覆盖）。数据源均为现有后端端点（/api/engines、/api/glossaries）。
 */

import {
  Alert,
  Button,
  Checkbox,
  Divider,
  Drawer,
  Input,
  List,
  Select,
  Space,
  Switch,
  Tag,
  Typography,
  Upload,
  message,
} from "antd";
import { UploadOutlined, DownloadOutlined } from "@ant-design/icons";
import {
  useEffect,
  useMemo,
  useState,
  type ReactNode,
} from "react";
import { useTranslation } from "react-i18next";
import { isGatewayError } from "../api/client";
import {
  glossaryDownloadUrl,
  getDoclayoutModelStatus,
  downloadDoclayoutModel,
  getGpuProviderStatus,
  downloadGpuProvider,
  removeGpuProvider,
  getEngines,
  getEngineEnvs,
  importGlossary,
  listGlossaries,
  selftestMagicpdf,
  setupMineru,
  getMineruSetupStatus,
  setupMineruCuda,
  getMineruCudaSetupStatus,
  selftestJina,
  setupJina,
  getJinaSetupStatus,
  updateEngineEnvs,
  getTranslationSettings,
  updateTranslationSettings,
  testEngine,
  getCacheStats,
  pruneCache,
  clearCache,
  startCacheMigration,
  getCacheMigrationStatus,
  type DoclayoutModelStatus,
  type GpuProviderStatus,
  type EngineEnvStatus,
  type EngineTestResult,
  type CacheStats,
  type CacheMigrationStatus,
} from "../api/endpoints";
import type { EngineInfo, GlossaryInfo } from "../api/types";
import {
  buildEngineOptions,
  engineFilterOption,
} from "../components/engineOptions";
import { useSettingsStore } from "../stores/settingsStore";
import { switchLang, type Lang } from "../i18n";

const STORAGE_API_BASE = "pdf2zh.apiBase";

interface Props {
  open: boolean;
  onClose(): void;
}

function AppearanceSection() {
  const { t, i18n } = useTranslation();
  const dark = useSettingsStore((s) => s.dark);
  const toggleTheme = useSettingsStore((s) => s.toggleTheme);
  return (
    <Space direction="vertical" size={12} style={{ width: "100%" }}>
      {/* label + htmlFor/id：此前用 <span>，开关的可访问名只剩
          checkedChildren（「深色」= 状态而非设置名），读屏会念不出这是什么设置。 */}
      <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center" }}>
        <label htmlFor="settings-theme">{t("ui.settings_theme")}</label>
        <Switch
          id="settings-theme"
          checked={dark}
          onChange={() => toggleTheme()}
          checkedChildren={t("ui.theme_dark_label")}
          unCheckedChildren={t("ui.theme_light_label")}
        />
      </div>
      <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center" }}>
        <label htmlFor="settings-language">{t("ui.settings_language")}</label>
        <Select
          id="settings-language"
          value={(i18n.language as Lang) || "zh-CN"}
          style={{ width: 140 }}
          onChange={(lng) => switchLang(lng as Lang)}
          options={[
            { value: "zh-CN", label: "简体中文" },
            { value: "en", label: "English" },
          ]}
        />
      </div>
    </Space>
  );
}

function EnginesSection({ active }: { active: boolean }) {
  const { t } = useTranslation();
  const [engines, setEngines] = useState<EngineInfo[]>([]);
  const [selected, setSelected] = useState<string | null>(null);
  const [refreshKey, setRefreshKey] = useState(0);
  const [loading, setLoading] = useState(false);
  const [failed, setFailed] = useState(false);

  useEffect(() => {
    if (!active) return;
    let cancelled = false;
    setLoading(true);
    setFailed(false);
    getEngines()
      .then((list) => {
        if (!cancelled) setEngines(list);
      })
      .catch(() => {
        // 失败必须留痕：原先这里是静默 catch，配合下面那个错误的加载态文案
        // （"等待翻译任务…"），请求失败后这个抽屉会永远显示一句与本节无关的话。
        if (!cancelled) setFailed(true);
      })
      .finally(() => {
        if (!cancelled) setLoading(false);
      });
    return () => {
      cancelled = true;
    };
  }, [active, refreshKey]);

  // 仅展示需要凭据的引擎；免凭据引擎（google/bing 等）无需设置。
  const credEngines = useMemo(
    () => engines.filter((e) => e.envs.length > 0),
    [engines],
  );
  const engineOptions = useMemo(
    () => buildEngineOptions(credEngines, t),
    [credEngines, t],
  );
  const current =
    credEngines.find((e) => e.name === selected) ?? credEngines[0] ?? null;

  if (loading) {
    return (
      <Typography.Text type="secondary">{t("ui.settings_engines_loading")}</Typography.Text>
    );
  }
  if (failed) {
    return (
      <Typography.Text type="danger">{t("ui.settings_engines_failed")}</Typography.Text>
    );
  }
  // 注意判据是过滤后的列表：原先判的是未过滤的 engines，于是「有引擎但全都
  // 不需要凭据」会绕过这个分支，渲染出一个 options=[] 的空下拉框。
  if (credEngines.length === 0) {
    return (
      <Typography.Text type="secondary">{t("ui.settings_engines_none")}</Typography.Text>
    );
  }

  return (
    <Space direction="vertical" size={10} style={{ width: "100%" }}>
      <Select
        style={{ width: "100%" }}
        placeholder={t("ui.settings_engines_select_ph")}
        value={current?.name}
        onChange={(name) => setSelected(name)}
        showSearch
        filterOption={engineFilterOption}
        options={engineOptions}
      />
      {current && (
        <EngineCredentialForm
          key={current.name}
          engine={current}
          onSaved={() => setRefreshKey((k) => k + 1)}
        />
      )}
    </Space>
  );
}

/** 单引擎凭据编辑：脱敏回显 + 覆盖输入 + 显式清除，仅提交有变更的键。 */
function EngineCredentialForm({
  engine,
  onSaved,
}: {
  engine: EngineInfo;
  onSaved(): void;
}) {
  const { t } = useTranslation();
  const [status, setStatus] = useState<EngineEnvStatus[]>([]);
  const [drafts, setDrafts] = useState<Record<string, string>>({});
  const [cleared, setCleared] = useState<string[]>([]);
  const [saving, setSaving] = useState(false);
  const [testing, setTesting] = useState(false);
  const [testResult, setTestResult] = useState<EngineTestResult | null>(null);

  useEffect(() => {
    let cancelled = false;
    getEngineEnvs(engine.name)
      .then((res) => {
        if (!cancelled) setStatus(res.envs);
      })
      .catch(() => {
        /* ignore */
      });
    return () => {
      cancelled = true;
    };
  }, [engine.name]);

  function draftOf(key: string): string {
    return drafts[key] ?? "";
  }

  function isCleared(key: string): boolean {
    return cleared.includes(key);
  }

  function setDraft(key: string, value: string) {
    setDrafts((d) => ({ ...d, [key]: value }));
    setCleared((c) => c.filter((k) => k !== key));
  }

  function markClear(key: string) {
    setCleared((c) => (c.includes(key) ? c : [...c, key]));
    setDrafts((d) => ({ ...d, [key]: "" }));
  }

  async function save() {
    const payload: Record<string, string> = {};
    for (const env of status) {
      if (isCleared(env.key)) payload[env.key] = "";
      else {
        const v = draftOf(env.key).trim();
        if (v) payload[env.key] = v;
      }
    }
    if (Object.keys(payload).length === 0) return;
    setSaving(true);
    try {
      const res = await updateEngineEnvs(engine.name, payload);
      setStatus(res.envs);
      setDrafts({});
      setCleared([]);
      onSaved();
      message.success(t("ui.settings_credentials_saved"));
    } catch (err) {
      message.error(String(err));
    } finally {
      setSaving(false);
    }
  }

  async function runTest() {
    setTesting(true);
    setTestResult(null);
    try {
      setTestResult(await testEngine(engine.name));
    } catch (err) {
      setTestResult({
        ok: false,
        engine: engine.name,
        latency_ms: 0,
        error: isGatewayError(err)
          ? t("ui.backend_unreachable", { status: err.status })
          : String(err),
      });
    } finally {
      setTesting(false);
    }
  }

  const dirty =
    Object.entries(drafts).some(([, v]) => v.trim()) || cleared.length > 0;

  return (
    <Space direction="vertical" size={8} style={{ width: "100%" }}>
      <Typography.Paragraph type="secondary" style={{ marginBottom: 0, fontSize: 12 }}>
        {t("ui.settings_engines_hint")} {t("ui.settings_credentials_hint")}
      </Typography.Paragraph>
      {status.map((env) => (
        <div key={env.key}>
          <div style={{ marginBottom: 4 }}>
            <Typography.Text style={{ fontFamily: "var(--text-font-mono)", fontSize: 12 }}>
              {env.key}
            </Typography.Text>
            {env.configured && !isCleared(env.key) && (
              <Button type="link" size="small" onClick={() => markClear(env.key)}>
                {t("ui.settings_credential_clear")}
              </Button>
            )}
            {isCleared(env.key) && (
              <Tag color="red" style={{ marginLeft: 8 }}>{t("ui.settings_credential_will_clear")}</Tag>
            )}
          </div>
          <Input.Password
            value={draftOf(env.key)}
            disabled={isCleared(env.key)}
            placeholder={
              isCleared(env.key)
                ? ""
                : env.configured
                  ? t("ui.settings_credential_overwrite_ph", { mask: env.masked })
                  : t("ui.settings_credential_missing_ph")
            }
            onChange={(e) => setDraft(env.key, e.target.value)}
          />
        </div>
      ))}
      <Space size={8}>
        <Button type="primary" size="small" loading={saving} disabled={!dirty} onClick={() => void save()}>
          {t("ui.settings_credentials_save")}
        </Button>
        {/* 真实探测：凭据是否可用，只有发一次请求才知道 */}
        <Button size="small" loading={testing} onClick={() => void runTest()}>
          {t("ui.settings_provider_test")}
        </Button>
      </Space>
      {testResult && (
        <Tag color={testResult.ok ? "green" : "red"} style={{ whiteSpace: "normal" }}>
          {testResult.ok
            ? t("ui.settings_provider_test_ok", {
                ms: Math.round(testResult.latency_ms),
                sample: testResult.sample ?? "",
              })
            : t("ui.settings_provider_test_fail", {
                error: testResult.error ?? "unknown error",
              })}
        </Tag>
      )}
    </Space>
  );
}

function GlossariesSection({ active }: { active: boolean }) {
  const { t } = useTranslation();
  const [items, setItems] = useState<GlossaryInfo[]>([]);
  const [busy, setBusy] = useState(false);

  async function reload() {
    try {
      setItems(await listGlossaries());
    } catch {
      /* 服务未就绪时静默 */
    }
  }

  useEffect(() => {
    if (active) void reload();
  }, [active]);

  async function onImport(file: File) {
    setBusy(true);
    try {
      await importGlossary(file);
      void message.success(t("ui.backend_status_ok"));
      await reload();
    } catch (err) {
      void message.error(String(err));
    } finally {
      setBusy(false);
    }
  }

  return (
    <Space direction="vertical" size={8} style={{ width: "100%" }}>
      <Upload
        accept=".csv"
        showUploadList={false}
        beforeUpload={(file) => {
          void onImport(file);
          return false;
        }}
      >
        <Button icon={<UploadOutlined />} loading={busy}>
          {t("ui.settings_glossary_import")}
        </Button>
      </Upload>
      {items.length === 0 ? (
        <Typography.Text type="secondary">{t("ui.settings_glossary_empty")}</Typography.Text>
      ) : (
        <List
          size="small"
          dataSource={items}
          rowKey={(g) => g.name}
          renderItem={(g) => (
            <List.Item
              style={{ paddingBlock: 4 }}
              actions={[
                <Button key="dl" size="small" type="link" href={glossaryDownloadUrl(g.name)} target="_blank">
                  CSV
                </Button>,
              ]}
            >
              <Space size={8}>
                <span>{g.name}</span>
                {typeof g.entries === "number" ? (
                  <Typography.Text type="secondary" style={{ fontSize: 12 }}>
                    {t("ui.settings_glossary_entries", { count: g.entries })}
                  </Typography.Text>
                ) : (
                  <Tag color="red">{g.error || t("ui.status_failed")}</Tag>
                )}
              </Space>
            </List.Item>
          )}
        />
      )}
    </Space>
  );
}

/** doclayout ONNX 版面模型：状态查询 + 按需下载（轮询进度）。 */
function ModelsSection({ active }: { active: boolean }) {
  const { t } = useTranslation();
  const [status, setStatus] = useState<DoclayoutModelStatus | null>(null);
  const [starting, setStarting] = useState(false);

  async function refresh() {
    try {
      setStatus(await getDoclayoutModelStatus());
    } catch {
      /* 服务未就绪时静默 */
    }
  }

  useEffect(() => {
    if (active) void refresh();
  }, [active]);

  useEffect(() => {
    if (!status?.downloading) return;
    const timer = window.setInterval(() => void refresh(), 2000);
    return () => window.clearInterval(timer);
  }, [status?.downloading]);

  async function start() {
    setStarting(true);
    try {
      await downloadDoclayoutModel();
      await refresh();
    } catch (err) {
      message.error(String(err));
    } finally {
      setStarting(false);
    }
  }

  let tag = <Tag>{t("ui.settings_models_missing")}</Tag>;
  if (status?.downloading) tag = <Tag color="processing">{t("ui.settings_models_downloading")}</Tag>;
  else if (status?.last_error) tag = <Tag color="red">{t("ui.settings_models_failed")}</Tag>;
  else if (status?.exists && status.sha_ok)
    tag = <Tag color="green">{t("ui.settings_models_ready")}</Tag>;
  else if (status?.exists && !status.sha_ok)
    tag = <Tag color="warning">{t("ui.settings_models_invalid")}</Tag>;

  return (
    <Space direction="vertical" size={8} style={{ width: "100%" }}>
      <Typography.Paragraph type="secondary" style={{ marginBottom: 0, fontSize: 12 }}>
        {t("ui.settings_models_hint")}
      </Typography.Paragraph>
      <Space wrap size={8}>
        {tag}
        {status?.exists && (
          <Typography.Text type="secondary" style={{ fontSize: 12 }}>
            {(status.size_bytes / 1048576).toFixed(1)} MB
          </Typography.Text>
        )}
        {status?.last_error && (
          <Typography.Text type="danger" style={{ fontSize: 12 }}>
            {status.last_error}
          </Typography.Text>
        )}
      </Space>
      <Button
        icon={<DownloadOutlined />}
        loading={starting}
        disabled={!!status?.downloading}
        onClick={() => void start()}
      >
        {status?.downloading ? t("ui.settings_models_downloading") : t("ui.settings_models_download")}
      </Button>
    </Space>
  );
}
/** CUDA execution provider：本体不携带，按需下载安装后启用 GPU 版面加速。
 *  体积随 onnxruntime 版本而变，不在此处写死 —— 安装后由
 *  /api/gpu/provider 的 cuda_dll_size_bytes 如实展示（见下方 MB 读数）。 */
function GpuProviderSection({ active }: { active: boolean }) {
  const { t } = useTranslation();
  const [status, setStatus] = useState<GpuProviderStatus | null>(null);
  const [busy, setBusy] = useState(false);

  async function refresh() {
    try {
      setStatus(await getGpuProviderStatus());
    } catch {
      /* 服务未就绪时静默 */
    }
  }

  useEffect(() => {
    if (active) void refresh();
  }, [active]);

  useEffect(() => {
    if (!status?.downloading) return;
    const timer = window.setInterval(() => void refresh(), 2000);
    return () => window.clearInterval(timer);
  }, [status?.downloading]);

  async function download() {
    setBusy(true);
    try {
      await downloadGpuProvider();
      await refresh();
    } catch (err) {
      message.error(String(err));
    } finally {
      setBusy(false);
    }
  }

  async function remove() {
    setBusy(true);
    try {
      await removeGpuProvider();
      await refresh();
    } catch (err) {
      message.error(String(err));
    } finally {
      setBusy(false);
    }
  }

  const pct =
    status && status.total_bytes > 0
      ? Math.min(100, Math.round((status.progress_bytes / status.total_bytes) * 100))
      : 0;

  let tag = <Tag>{t("ui.settings_gpu_provider_missing")}</Tag>;
  if (status?.downloading)
    tag = <Tag color="processing">{t("ui.settings_gpu_provider_downloading", { percent: pct })}</Tag>;
  else if (status?.last_error) tag = <Tag color="red">{t("ui.settings_gpu_provider_failed")}</Tag>;
  else if (status?.cuda_active) tag = <Tag color="green">{t("ui.settings_gpu_provider_active")}</Tag>;
  else if (status?.cuda_dll_present)
    tag = <Tag color="warning">{t("ui.settings_gpu_provider_installed")}</Tag>;

  return (
    <Space direction="vertical" size={8} style={{ width: "100%" }}>
      <Typography.Paragraph type="secondary" style={{ marginBottom: 0, fontSize: 12 }}>
        {t("ui.settings_gpu_provider_hint")}
      </Typography.Paragraph>
      <Space wrap size={8}>
        {tag}
        {status?.cuda_dll_present && (
          <Typography.Text type="secondary" style={{ fontSize: 12 }}>
            {(status.cuda_dll_size_bytes / 1048576).toFixed(0)} MB
          </Typography.Text>
        )}
        {status?.last_error && (
          <Typography.Text type="danger" style={{ fontSize: 12 }}>
            {status.last_error}
          </Typography.Text>
        )}
      </Space>
      <Space wrap size={8}>
        <Button
          icon={<DownloadOutlined />}
          loading={busy}
          disabled={!!status?.downloading || status?.cuda_active}
          onClick={() => void download()}
        >
          {status?.downloading
            ? t("ui.settings_gpu_provider_downloading", { percent: pct })
            : t("ui.settings_gpu_provider_download")}
        </Button>
        {status?.cuda_dll_present && !status?.cuda_active && (
          <Button size="small" disabled={!!status?.downloading} onClick={() => void remove()}>
            {t("ui.settings_gpu_provider_remove")}
          </Button>
        )}
      </Space>
    </Space>
  );
}



/** MinerU / magic-pdf 高级解析：探测状态 + 一键构建隔离 venv（模型与应用分离）。 */
function MineruSection() {
  const { t } = useTranslation();
  const [state, setState] = useState<{ ok: boolean; hint: string } | null>(null);
  const [copied, setCopied] = useState(false);
  const [installing, setInstalling] = useState(false);
  const [installError, setInstallError] = useState<string | null>(null);
  // 启用 MinerU GPU（隔离 venv 的 torch → CUDA 版）的状态与轮询
  const [cudaInstalling, setCudaInstalling] = useState(false);
  const [cudaError, setCudaError] = useState<string | null>(null);
  const [mineruCuda, setMineruCuda] = useState<boolean | null>(null);

  async function refresh() {
    try {
      const r = await selftestMagicpdf();
      setState({ ok: r.ok, hint: r.hint ?? "" });
      setMineruCuda(r.mineru_cuda ?? false);
    } catch {
      /* 服务未就绪时静默 */
    }
  }

  useEffect(() => {
    void refresh();
  }, []);

  useEffect(() => {
    if (!installing) return;
    const timer = window.setInterval(async () => {
      try {
        const s = await getMineruSetupStatus();
        if (!s.running) {
          setInstalling(false);
          window.clearInterval(timer);
          if (s.error) setInstallError(s.error);
          else setInstallError(null);
          void refresh();
        }
      } catch {
        /* ignore */
      }
    }, 2000);
    return () => window.clearInterval(timer);
  }, [installing]);

  useEffect(() => {
    if (!cudaInstalling) return;
    const timer = window.setInterval(async () => {
      try {
        const s = await getMineruCudaSetupStatus();
        if (!s.running) {
          setCudaInstalling(false);
          window.clearInterval(timer);
          if (s.error) setCudaError(s.error);
          else setCudaError(null);
          void refresh();
        }
      } catch {
        /* ignore */
      }
    }, 2000);
    return () => window.clearInterval(timer);
  }, [cudaInstalling]);

  async function copyCommand() {
    const cmd = state?.hint || 'pip install -U "magic-pdf[full]"';
    try {
      await navigator.clipboard.writeText(cmd);
      setCopied(true);
      window.setTimeout(() => setCopied(false), 2000);
    } catch {
      message.error(t("ui.label_error"));
    }
  }

  async function startInstall() {
    setInstallError(null);
    setInstalling(true);
    try {
      const res = await setupMineru();
      if (!res.started) {
        setInstalling(false);
        if (res.reason) setInstallError(res.reason);
      }
    } catch (err) {
      setInstalling(false);
      setInstallError(String(err));
    }
  }

  async function startCuda() {
    setCudaError(null);
    setCudaInstalling(true);
    try {
      const res = await setupMineruCuda();
      if (!res.started) {
        setCudaInstalling(false);
        if (res.reason) setCudaError(res.reason);
      }
    } catch (err) {
      setCudaInstalling(false);
      setCudaError(String(err));
    }
  }

  return (
    <Space direction="vertical" size={8} style={{ width: "100%" }}>
      <Typography.Paragraph type="secondary" style={{ marginBottom: 0, fontSize: 12 }}>
        {t("ui.settings_mineru_hint")}
      </Typography.Paragraph>
      {state?.ok ? (
        <Tag color="green">{t("ui.settings_mineru_ready")}</Tag>
      ) : (
        <Space direction="vertical" size={6} style={{ width: "100%" }}>
          <Button
            type="primary"
            size="small"
            loading={installing}
            onClick={() => void startInstall()}
          >
            {installing
              ? t("ui.settings_mineru_installing")
              : t("ui.settings_mineru_install")}
          </Button>
          {installError && (
            <Typography.Text type="danger" style={{ fontSize: 12 }}>
              {installError}
            </Typography.Text>
          )}
          {state?.hint && (
            <Input.TextArea
              value={state.hint}
              readOnly
              autoSize
              style={{ fontFamily: "var(--text-font-mono)", fontSize: 12 }}
            />
          )}
          <Button size="small" onClick={() => void copyCommand()}>
            {copied ? t("ui.settings_copied") : t("ui.settings_copy")}
          </Button>
        </Space>
      )}
      <Divider style={{ margin: "4px 0" }} />
      {/* 启用 MinerU GPU：隔离 venv 的 torch 升级为 CUDA 版（torch ~2GB 下载，后台执行）。

          整行只在 MinerU 已就绪时渲染。此前它落在 state?.ok 三元式之外，
          于是在「MinerU 根本没装」的机器上也会显示，而
          selftest 在无 venv 时返回 mineru_cuda=false —— 于是 UI 谎称
          「MinerU 当前为 CPU 推理」，安装按钮还可用，点击只会打向一个
          不存在的环境。 */}
      {state?.ok && (
        <>
          <Space wrap size={8}>
            {cudaInstalling ? (
              <Tag color="processing">{t("ui.settings_mineru_cuda_enabling")}</Tag>
            ) : mineruCuda === true ? (
              <Tag color="green">{t("ui.settings_mineru_cuda_ready")}</Tag>
            ) : mineruCuda === false ? (
              <Tag color="warning">{t("ui.settings_mineru_cuda_cpu")}</Tag>
            ) : (
              <Tag>{t("ui.label_unknown")}</Tag>
            )}
            <Button
              size="small"
              loading={cudaInstalling}
              disabled={cudaInstalling || mineruCuda === true}
              onClick={() => void startCuda()}
            >
              {cudaInstalling
                ? t("ui.settings_mineru_cuda_enabling")
                : t("ui.settings_mineru_cuda_enable")}
            </Button>
          </Space>
          {cudaError && (
            <Typography.Text type="danger" style={{ fontSize: 12 }}>
              {cudaError}
            </Typography.Text>
          )}
        </>
      )}
    </Space>
  );
}

function JinaSection() {
  const { t } = useTranslation();
  const [state, setState] = useState<{
    ok: boolean;
    interpreter: string;
    hint: string;
  } | null>(null);
  const [installing, setInstalling] = useState(false);
  const [installError, setInstallError] = useState<string | null>(null);

  async function refresh() {
    try {
      const result = await selftestJina();
      setState(result);
    } catch {
      setState(null);
    }
  }

  useEffect(() => {
    void refresh();
  }, []);

  useEffect(() => {
    if (!installing) return;
    const timer = window.setInterval(async () => {
      try {
        const status = await getJinaSetupStatus();
        if (!status.running) {
          setInstalling(false);
          window.clearInterval(timer);
          setInstallError(status.error);
          void refresh();
        }
      } catch {
        setInstalling(false);
      }
    }, 2000);
    return () => window.clearInterval(timer);
  }, [installing]);

  async function startInstall() {
    setInstallError(null);
    setInstalling(true);
    try {
      const result = await setupJina();
      if (!result.started) {
        setInstalling(false);
        setInstallError(result.reason || t("ui.label_error"));
      }
    } catch (error) {
      setInstalling(false);
      setInstallError(String(error));
    }
  }

  return (
    <Space direction="vertical" size={8} style={{ width: "100%" }}>
      <Typography.Paragraph type="secondary" style={{ marginBottom: 0, fontSize: 12 }}>
        {t("ui.settings_jina_hint")}
      </Typography.Paragraph>
      {state?.ok ? (
        <Space direction="vertical" size={4} style={{ width: "100%" }}>
          <Tag color="green">{t("ui.settings_jina_ready")}</Tag>
          {state.interpreter && (
            <Typography.Text type="secondary" style={{ fontSize: 11 }}>
              {state.interpreter}
            </Typography.Text>
          )}
        </Space>
      ) : (
        <Space direction="vertical" size={6} style={{ width: "100%" }}>
          <Button
            type="primary"
            size="small"
            loading={installing}
            onClick={() => void startInstall()}
          >
            {installing
              ? t("ui.settings_jina_installing")
              : t("ui.settings_jina_install")}
          </Button>
          {state?.hint && (
            <Typography.Text type="secondary" style={{ fontSize: 12 }}>
              {state.hint}
            </Typography.Text>
          )}
        </Space>
      )}
      {installError && (
        <Typography.Text type="danger" style={{ fontSize: 12 }}>
          {installError}
        </Typography.Text>
      )}
    </Space>
  );
}

function ConnectionSection() {
  const { t } = useTranslation();
  const [value, setValue] = useState("");

  useEffect(() => {
    try {
      setValue(window.localStorage.getItem(STORAGE_API_BASE) ?? "");
    } catch {
      /* ignore */
    }
  }, []);

  function save() {
    try {
      if (value.trim()) {
        window.localStorage.setItem(STORAGE_API_BASE, value.trim().replace(/\/+$/, ""));
      } else {
        window.localStorage.removeItem(STORAGE_API_BASE);
      }
      window.location.reload();
    } catch {
      void message.error(t("ui.label_error"));
    }
  }

  return (
    /* settings_api_base 这个标签串一直存在却从未渲染 —— 输入框的可访问名
       只有那个 URL 占位符。补上 label/htmlFor，顺带让死键复活。 */
    <Space direction="vertical" size={8} style={{ width: "100%" }}>
      <label htmlFor="settings-api-base" style={{ fontSize: 12 }}>
        {t("ui.settings_api_base")}
      </label>
      <Input
        id="settings-api-base"
        value={value}
        onChange={(e) => setValue(e.target.value)}
        placeholder="http://127.0.0.1:11009"
        allowClear
      />
      <Button onClick={save}>{t("ui.settings_save_reload")}</Button>
    </Space>
  );
}

function TranslationSection({ active }: { active: boolean }) {
  /* 翻译限速：RPM 是主设置，秒/请求是从它推导出来的等价表达。为什么值得在
     GUI 上：请求次数就是 RPM，匿名翻译端点按 IP 限流，被限流后整本书会翻译
     失败 —— 而唯一的逃生口此前只有环境变量，桌面用户根本找不到。写的是后端
     ConfigManager 的运行时键，保存后新任务立即生效，不需要重启进程。 */
  const { t } = useTranslation();
  const [value, setValue] = useState("");
  const [rpmValue, setRpmValue] = useState("");
  const [maxSeconds, setMaxSeconds] = useState(60);
  const [maxRpm, setMaxRpm] = useState(6000);
  const [effective, setEffective] = useState(0);
  const [configured, setConfigured] = useState(false);
  const [configuredRpm, setConfiguredRpm] = useState(false);
  const [envActive, setEnvActive] = useState(false);
  const [rpmEnvActive, setRpmEnvActive] = useState(false);
  const [engineDefaultRpm, setEngineDefaultRpm] = useState(60);
  const [fallbackEngines, setFallbackEngines] = useState<string[]>([]);
  const [engines, setEngines] = useState<EngineInfo[]>([]);
  const [fallbackEnv, setFallbackEnv] = useState("");
  const [busy, setBusy] = useState(false);

  function apply(data: Awaited<ReturnType<typeof getTranslationSettings>>) {
    setMaxSeconds(Number(data.max_request_interval) || 60);
    setMaxRpm(Number(data.max_requests_per_minute_limit) || 6000);
    setEffective(Number(data.min_request_interval) || 0);
    setConfigured(Boolean(data.configured));
    setConfiguredRpm(Boolean(data.configured_rpm));
    setEnvActive(Boolean(data.sources?.env));
    setRpmEnvActive(Boolean(data.sources?.rpm_env));
    setFallbackEnv(data.fallback_engines_env ?? "");
    setFallbackEngines(
      (data.fallback_engines ?? "")
        .split(",")
        .map((s) => s.trim())
        .filter(Boolean),
    );
    setEngineDefaultRpm(
      Math.max(0, ...Object.values(data.engine_default_rpm ?? { google: 60 })),
    );
    setValue(
      data.configured && Number(data.min_request_interval) > 0
        ? String(data.min_request_interval)
        : "",
    );
    setRpmValue(
      data.configured_rpm ? String(Number(data.max_requests_per_minute) || 0) : "",
    );
  }

  useEffect(() => {
    if (!active) return;
    let alive = true;
    void (async () => {
      try {
        const [data, engineList] = await Promise.all([
          getTranslationSettings(),
          getEngines(),
        ]);
        if (!alive) return;
        apply(data);
        setEngines(engineList);
      } catch {
        /* 服务未就绪：保持空态，保存时由后端报错 */
      }
    })();
    return () => {
      alive = false;
    };
  }, [active]);

  async function save() {
    setBusy(true);
    try {
      const text = value.trim();
      const rpmText = rpmValue.trim();
      // 先本地挡一道：后端也会校验，但往返一次只为拿到 400 不划算。
      // 提示要点名具体原因（格式 / 越界），而不是通用的"错误"。
      if (text && !/^\d+(\.\d+)?$/.test(text)) {
        void message.error(t("ui.settings_translation_bad_format"));
        return;
      }
      if (rpmText && !/^\d+$/.test(rpmText)) {
        void message.error(t("ui.settings_translation_rpm_bad_format"));
        return;
      }
      const seconds = text ? Number(text) : 0;
      if (seconds < 0 || (maxSeconds && seconds > maxSeconds)) {
        void message.error(t("ui.settings_translation_out_of_range", { max: maxSeconds }));
        return;
      }
      const rpm = rpmText ? Number(rpmText) : 0;
      if (rpm > maxRpm) {
        void message.error(t("ui.settings_translation_rpm_out_of_range", { max: maxRpm }));
        return;
      }
      await updateTranslationSettings(
        text ? seconds : null,
        rpmText ? rpm : "",
        fallbackEngines.join(","),
      );
      void message.success(t("ui.settings_translation_saved"));
      apply(await getTranslationSettings());
    } catch (err) {
      // 502/503/504 是网关（开发代理或系统代理）够不到后端，不是设置被拒
      void message.error(
        isGatewayError(err)
          ? t("ui.backend_unreachable", { status: err.status })
          : String(err),
      );
    } finally {
      setBusy(false);
    }
  }

  const effectiveRpm = effective > 0 ? Math.round(60 / effective) : 0;

  return (
    <Space direction="vertical" size={8} style={{ width: "100%" }}>
      <Typography.Paragraph type="secondary" style={{ marginBottom: 0, fontSize: 12 }}>
        {t("ui.settings_translation_hint")}
      </Typography.Paragraph>
      <Typography.Text type="secondary" style={{ fontSize: 12 }}>
        {effective > 0
          ? t("ui.settings_translation_current", {
              value: effective,
              rpm: effectiveRpm,
            })
          : configured || configuredRpm
            ? t("ui.settings_translation_zero")
            : t("ui.settings_translation_none")}
      </Typography.Text>
      {/* 未配置用户限速时，Google/Bing 仍有引擎默认值 —— 不能说成"不限速" */}
      {!configured && !configuredRpm && engineDefaultRpm > 0 && (
        <Typography.Text type="secondary" style={{ fontSize: 12 }}>
          {t("ui.settings_translation_default_rpm", { value: engineDefaultRpm })}
        </Typography.Text>
      )}
      {/* 没配用户设置却有环境变量时，光说"不限速"是假的 —— 实际受 env 管着 */}
      {!configured && envActive && (
        <Typography.Text type="warning" style={{ fontSize: 12 }}>
          {t("ui.settings_translation_env_active", { value: effective })}
        </Typography.Text>
      )}
      <Space.Compact style={{ width: "100%" }}>
        <Input
          id="settings-translation-rpm"
          value={rpmValue}
          onChange={(e) => setRpmValue(e.target.value)}
          placeholder={t("ui.settings_translation_rpm_zero")}
          addonBefore={t("ui.settings_translation_rpm")}
          inputMode="numeric"
          allowClear
        />
        <Button type="primary" loading={busy} onClick={() => void save()}>
          {t("ui.settings_translation_save")}
        </Button>
      </Space.Compact>
      <Space size={6} wrap>
        <Typography.Text type="secondary" style={{ fontSize: 12 }}>
          {t("ui.settings_translation_rpm_preset")}
        </Typography.Text>
        <Button size="small" onClick={() => setRpmValue("60")}>
          {t("ui.settings_translation_rpm_recommended")}
        </Button>
        <Button size="small" onClick={() => setRpmValue("120")}>
          120
        </Button>
        <Button size="small" onClick={() => setRpmValue("0")}>
          {t("ui.settings_translation_rpm_zero")}
        </Button>
      </Space>
      <Typography.Text type="secondary" style={{ fontSize: 12 }}>
        {t("ui.settings_translation_rpm_max_hint", { max: maxRpm })}
      </Typography.Text>
      {rpmEnvActive && (
        <Typography.Text type="warning" style={{ fontSize: 12 }}>
          {t("ui.settings_translation_rpm_env_active", { value: effectiveRpm })}
        </Typography.Text>
      )}
      {/* 秒/请求保留为精确设置；与 RPM 同时填写时取更慢的那个 */}
      <Space.Compact style={{ width: "100%" }}>
        <Input
          id="settings-translation-interval"
          value={value}
          onChange={(e) => setValue(e.target.value)}
          placeholder={t("ui.settings_translation_zero")}
          addonBefore={t("ui.settings_translation_interval")}
          inputMode="decimal"
          allowClear
        />
      </Space.Compact>
      <Typography.Text type="secondary" style={{ fontSize: 12 }}>
        {t("ui.settings_translation_max_hint", { max: maxSeconds })}
      </Typography.Text>
      <Typography.Text type="secondary" style={{ fontSize: 12 }}>
        {t("ui.settings_translation_env_note")}
      </Typography.Text>
      <Typography.Text type="secondary" style={{ fontSize: 12 }}>
        {t("ui.settings_translation_rpm_env_note")}
      </Typography.Text>
      {/* 备用引擎链：主引擎失败时按顺序切换（见 pdf2zh.failover） */}
      <Typography.Text type="secondary" style={{ fontSize: 12 }}>
        {t("ui.settings_translation_fallback_hint")}
      </Typography.Text>
      <Select
        mode="multiple"
        allowClear
        style={{ width: "100%" }}
        placeholder={t("ui.settings_translation_fallback_ph")}
        value={fallbackEngines}
        onChange={(names) => setFallbackEngines(names)}
        options={buildEngineOptions(engines, t)}
        filterOption={engineFilterOption}
      />
      {fallbackEnv && (
        <Typography.Text type="warning" style={{ fontSize: 12 }}>
          {t("ui.settings_translation_fallback_env", { value: fallbackEnv })}
        </Typography.Text>
      )}
    </Space>
  );
}

function CacheSection({ active }: { active: boolean }) {
  /* 缓存维护：legacy 缓存没有自动淘汰（实测本机 1.28 GB / 547k 行），
     桌面端需要一个查看/裁剪/清空的入口，而不是让用户手删 ~/.cache/pdf2zh。 */
  const { t } = useTranslation();
  const [stats, setStats] = useState<CacheStats | null>(null);
  const [maxRows, setMaxRows] = useState("200000");
  const [vacuum, setVacuum] = useState(false);
  const [busy, setBusy] = useState(false);
  const [migration, setMigration] = useState<CacheMigrationStatus | null>(null);

  async function refresh() {
    try {
      setStats(await getCacheStats());
    } catch {
      /* 服务未就绪：保持空态 */
    }
  }

  useEffect(() => {
    if (active) void refresh();
  }, [active]);

  // 迁移是后台任务：运行期间每 2s 拉一次进度，结束后刷新统计。
  useEffect(() => {
    if (!migration?.running) return;
    const timer = window.setInterval(() => {
      void (async () => {
        try {
          const status = await getCacheMigrationStatus();
          setMigration(status);
          if (!status.running) void refresh();
        } catch {
          /* 服务未就绪：下一轮再试 */
        }
      })();
    }, 2000);
    return () => window.clearInterval(timer);
  }, [migration?.running]);

  async function migrate() {
    setBusy(true);
    try {
      const res = await startCacheMigration();
      if (!res.started) {
        void message.info(t("ui.settings_cache_migrate_running"));
      }
      setMigration(await getCacheMigrationStatus());
    } catch (err) {
      void message.error(String(err));
    } finally {
      setBusy(false);
    }
  }

  async function prune() {
    const rows = Number(maxRows);
    if (!Number.isInteger(rows) || rows < 0) {
      void message.error(t("ui.settings_cache_rows_bad"));
      return;
    }
    setBusy(true);
    try {
      const res = await pruneCache(rows, vacuum);
      void message.success(t("ui.settings_cache_pruned", { n: res.deleted }));
      setStats(res.after);
    } catch (err) {
      void message.error(String(err));
    } finally {
      setBusy(false);
    }
  }

  async function clear() {
    setBusy(true);
    try {
      const res = await clearCache();
      void message.success(t("ui.settings_cache_cleared", { n: res.deleted }));
      setStats(res.after);
    } catch (err) {
      void message.error(String(err));
    } finally {
      setBusy(false);
    }
  }

  return (
    <Space direction="vertical" size={8} style={{ width: "100%" }}>
      <Typography.Text type="secondary" style={{ fontSize: 12 }}>
        {stats
          ? t("ui.settings_cache_stats", {
              rows: stats.rows ?? "?",
              legacy: stats.legacy_rows_estimate ?? "?",
              mb: stats.size_mb,
            })
          : t("ui.settings_cache_loading")}
      </Typography.Text>
      {stats && (
        <Typography.Text code style={{ fontSize: 11, wordBreak: "break-all" }}>
          {stats.db_path}
        </Typography.Text>
      )}
      <Space.Compact style={{ width: "100%" }}>
        <Input
          value={maxRows}
          onChange={(e) => setMaxRows(e.target.value)}
          addonBefore={t("ui.settings_cache_keep_rows")}
          inputMode="numeric"
        />
        <Button loading={busy} onClick={() => void prune()}>
          {t("ui.settings_cache_prune")}
        </Button>
      </Space.Compact>
      <Checkbox checked={vacuum} onChange={(e) => setVacuum(e.target.checked)}>
        <Typography.Text style={{ fontSize: 12 }}>
          {t("ui.settings_cache_vacuum")}
        </Typography.Text>
      </Checkbox>
      <Space size={8} wrap>
        <Button
          size="small"
          loading={busy || Boolean(migration?.running)}
          onClick={() => void migrate()}
        >
          {t("ui.settings_cache_migrate")}
        </Button>
        {migration && (
          <Typography.Text
            type={migration.error ? "danger" : "secondary"}
            style={{ fontSize: 12 }}
          >
            {migration.running
              ? t("ui.settings_cache_migrate_progress", { n: migration.copied })
              : migration.error || t("ui.settings_cache_migrate_done", { n: migration.copied })}
          </Typography.Text>
        )}
      </Space>
      <Button danger size="small" loading={busy} onClick={() => void clear()}>
        {t("ui.settings_cache_clear")}
      </Button>
    </Space>
  );
}

export default function SettingsDrawer({ open, onClose }: Props) {
  const { t } = useTranslation();

  function section(title: string, node: ReactNode) {
    return (
      <>
        <Divider titlePlacement="left" style={{ marginTop: 16 }}>
          {title}
        </Divider>
        {node}
      </>
    );
  }

  return (
    <Drawer
      title={t("ui.header_settings")}
      placement="right"
      width={420}
      open={open}
      onClose={onClose}
    >
      {section(t("ui.settings_appearance"), <AppearanceSection />)}
      {section(
        t("ui.settings_engines"),
        <Space direction="vertical" size={6} style={{ width: "100%" }}>
          <Typography.Paragraph type="secondary" style={{ marginBottom: 0, fontSize: 12 }}>
            {t("ui.settings_engines_hint")}
          </Typography.Paragraph>
          <EnginesSection active={open} />
        </Space>,
      )}
      {section(
        t("ui.settings_models"),
        <ModelsSection active={open} />,
      )}
      {section(t("ui.settings_gpu_provider"), <GpuProviderSection active={open} />)}
      {section(t("ui.settings_mineru"), <MineruSection />)}
      {section(t("ui.settings_jina"), <JinaSection />)}
      {section(
        t("ui.settings_translation"),
        <TranslationSection active={open} />,
      )}
      {section(t("ui.settings_cache"), <CacheSection active={open} />)}
      {section(
        t("ui.settings_glossaries"),
        <Space direction="vertical" size={6} style={{ width: "100%" }}>
          <Typography.Paragraph type="secondary" style={{ marginBottom: 0, fontSize: 12 }}>
            {t("ui.settings_glossaries_hint")}
          </Typography.Paragraph>
          <GlossariesSection active={open} />
        </Space>,
      )}
      {section(
        t("ui.settings_advanced"),
        <Space direction="vertical" size={6} style={{ width: "100%" }}>
          <Typography.Paragraph type="secondary" style={{ marginBottom: 0, fontSize: 12 }}>
            {t("ui.settings_api_base_hint")}
          </Typography.Paragraph>
          <ConnectionSection />
        </Space>,
      )}
      <Alert
        style={{ marginTop: 24 }}
        type="info"
        showIcon
        message={`${t("ui.brand_subtitle")} · v${__APP_VERSION__}`}
      />
    </Drawer>
  );
}
