#![cfg_attr(not(debug_assertions), windows_subsystem = "windows")]
//! PDFMathTranslate 桌面外壳（Tauri v2）。
//!
//! 职责（对应 frontend/README.md 的三处接缝）：
//! 1. Sidecar：以子进程托管 REST/SSE 后端（onedir sidecar / 兼容旧单文件 /
//!    开发态 PDF2ZH_PYTHON）；
//! 2. 启动体验：主窗口立即可见，sidecar 冷启动期由 SPA ReadyGate 呈现
//!    「连接中」状态（冷启动 trace 结论：押后显示 = 4~5s 盲等）；
//! 3. 注入：webview initialization_script 在页面脚本执行前写入
//!    `window.__PDF2ZH_RUNTIME__.apiBase` —— 前端业务代码零改动。
//!
//! 环境变量：
//! - PDF2ZH_API_PORT（默认 11009；仅在内置 sidecar 模式下生效）
//! - PDF2ZH_API_URL  （设置后不再拉起 sidecar，直接连接该后端，如
//!   http://127.0.0.1:11009 或远程实例）
//! - PDF2ZH_PYTHON   （默认 "python"；打包分发时应指向捆绑解释器/sidecar 可执行文件）

use std::process::{Child, Command, Stdio};
use std::sync::{Arc, Mutex};
use std::time::Duration;

#[cfg(windows)]
use std::os::windows::process::CommandExt;

/// Windows `CREATE_NO_WINDOW`：子进程不分配控制台窗口。
///
/// sidecar 是 PyInstaller ``console=True`` 的控制台程序（spec 里如此），
/// 由 GUI 子系统的桌面壳拉起时，Windows 会给它一个新的控制台窗口
/// （实测子进程树里出现 conhost.exe）。我们本来就把它 stdout/stderr
/// 重定向到 %TEMP%\pdf2zh-sidecar.log，控制台没有任何用途，
/// 只是让用户看到多一个黑框。用创建标志隐藏即可，不必重建 sidecar，
/// 也不影响 multiprocessing 的 spawn worker（它们不需要控制台）。
#[cfg(windows)]
const CREATE_NO_WINDOW: u32 = 0x0800_0000;

#[cfg(windows)]
use std::os::windows::ffi::OsStrExt;

/// 选一个当前空闲的 TCP 端口（绑定 127.0.0.1:0 由系统分配后立即释放）。
///
/// 冷启动排障（doc/perf/coldstart-trace）之后的打开失败调查表明：固定
/// 11009 是一类故障的总根源——上次会话的孤儿 sidecar / 双开实例 / 其他
/// 软件占用都会让新 sidecar `[Errno 10048]` 秒死，而壳层既不感知子进程
/// 存活也不清理孤儿。动态端口从根上消灭冲突面；理论上的释放-复用竞窗
/// 概率极低，且后果退化为旧行为而非更糟。
fn pick_free_port() -> u16 {
    std::net::TcpListener::bind("127.0.0.1:0")
        .expect("failed to bind ephemeral port for sidecar")
        .local_addr()
        .expect("ephemeral listener has no local addr")
        .port()
}

fn api_port() -> u16 {
    if let Ok(v) = std::env::var("PDF2ZH_API_PORT") {
        if let Ok(p) = v.parse() {
            return p; // 显式指定时尊重用户（开发/调试场景）
        }
    }
    pick_free_port()
}

/// 单次语义探活：TCP 连通后发送 `GET /api/health` 并校验状态行是 200。
///
/// 启动路径（`wait_for_api`）与运行期看门狗（`runtime_watchdog`，R-17）共用：
/// 只看「后端还能不能答一句 health」，不关心子进程句柄，也不阻塞启动。
fn probe_health(port: u16, timeout: Duration) -> bool {
    use std::io::{BufRead, BufReader, Write};
    use std::net::TcpStream;

    let Ok(mut stream) = TcpStream::connect(("127.0.0.1", port)) else {
        return false;
    };
    stream.set_read_timeout(Some(timeout)).ok();
    stream.set_write_timeout(Some(timeout)).ok();
    let request =
        format!("GET /api/health HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nConnection: close\r\n\r\n");
    if stream.write_all(request.as_bytes()).is_err() {
        return false;
    }
    let mut reader = BufReader::new(&stream);
    let mut status_line = String::new();
    reader.read_line(&mut status_line).is_ok() && status_line.contains("200")
}

/// 语义级健康检查：TCP 连通后发送 HTTP GET /api/health 并校验响应。
///
/// 旧实现只做 TCP 探活（端口可连接 = 就绪），但 sidecar 进程可能"活着"
/// 但内部初始化未完成（FastAPI 已绑定端口但翻译引擎未就绪、uvicorn 尚在
/// 预热 worker pool）。前端 ReadyGate 通过 TCP 探活后仍会遇到 API 错误。
///
/// 新实现：TCP 连通后发送一行 HTTP/1.1 请求，读取状态行：
/// - 200 OK → sidecar 完全就绪
/// - 连接拒绝 / 超时 / 进程退出 → 未就绪
/// - 其他状态码（如 503）→ sidecar 在响应但未就绪，继续等待
fn wait_for_api(port: u16, child: &mut Child, timeout_secs: u64) -> (bool, String) {
    let deadline = std::time::Instant::now() + Duration::from_secs(timeout_secs);
    loop {
        if probe_health(port, Duration::from_secs(2)) {
            return (true, String::new());
        }
        // fail-fast：子进程已退出（含 panic/绑定失败），继续轮询毫无意义。
        if let Some(status) = child.try_wait().ok().flatten() {
            return (
                false,
                format!("sidecar process exited early (code {status:?}); see log file"),
            );
        }
        if std::time::Instant::now() >= deadline {
            return (false, format!("not ready within {timeout_secs}s"));
        }
        std::thread::sleep(Duration::from_millis(300));
    }
}

/// 运行期健康看门狗（R-17）：让「进度条永久卡住」变成可解释的状态。
///
/// 现场审计（桌面端 12 本批量，2026-12-31/2027-01-01）：01:45 起 sidecar 的
/// 90/90 线程全部 `Wait, Suspended`、CPU 增量 0、端口仍可 connect 但 20 s 无
/// 任何字节响应，任务 `updated_at` 冻在 page 329/858 —— 前端只能表现为
/// 「进度条不动」，用户无法区分「正在跑 doclayout」「在等网络」与「进程被
/// 系统/安全软件挂起」。
///
/// 每 30 s 探一次 `/api/health`（20 s 超时）：连续 3 次失败（≈90 s）emit
/// `backend-unresponsive`，前端渲染常驻横幅；恢复后 emit `backend-recovered`
/// 让横幅自动消失。**不自动重启**：任务状态只在 sidecar 内存里，重启等于丢掉
/// 在跑任务，这个决定必须留给用户（补跑剩余文件比静默丢进度安全）。
fn runtime_watchdog(handle: &tauri::AppHandle, port: u16) {
    use tauri::Emitter;

    let mut failures: u32 = 0;
    loop {
        std::thread::sleep(Duration::from_secs(30));
        // R-18：探针超时 3 s → 20 s。重负载阶段（版面分析 / 段落翻译）进程内
        // 的 GIL 与 anyio 线程池会被挤住，/api/health 实测会拖到 25-40 s 才答；
        // 3 s 会把「正常但慢」误判成「后端无响应」，横幅在正常翻译全程闪个不停。
        // 20 s 仍能抓住真正的挂起（suspended 进程永远不答），又不会把慢误报。
        if probe_health(port, Duration::from_secs(20)) {
            if failures >= 3 {
                eprintln!("pdf2zh backend answered again on 127.0.0.1:{port}");
                let _ = handle.emit("backend-recovered", port);
            }
            failures = 0;
            continue;
        }
        failures = failures.saturating_add(1);
        if failures == 3 {
            eprintln!(
                "pdf2zh backend unresponsive on 127.0.0.1:{port} (3 probes failed); \
                 process may be suspended"
            );
            let _ = handle.emit("backend-unresponsive", port);
        }
    }
}

#[cfg(windows)]
extern "system" {
    /// kernel32 导出，删除一个文件**或备用数据流**。Mark-of-the-Web 就住在
    /// `Zone.Identifier` 这个 ADS 里，删掉它即等于解封 —— 没有别的 API 可用。
    /// 不写 `#[link]`：kernel32 由 std 链上（函数级 `#[link]` 已被弃用），而
    /// 正因为它确实在默认库里，这次链接才成功。
    fn DeleteFileW(lpFileName: *const u16) -> i32;
}

/// 清除 Windows 的 Mark-of-the-Web。
///
/// 为什么必须做：webview 里 `http://tauri.localhost/`（Tauri 桌面壳的 origin）
/// 触发的下载会被 Windows 打上 `Zone.Identifier: ZoneId=3`（Internet 区）。
/// Edge/Chrome 依此走 SmartScreen / 增强安全策略，**直接拒绝打开**，报的是
/// "We can't open this file. Something went wrong." —— 而 MuPDF / pikepdf /
/// PDFium(pypdfium2) 走普通 Win32 打开，完全不看这个标记，于是同一份字节
/// 「所有解析器都正常、只有浏览器打不开」。
///
/// 另一个坑：`std::fs::write` 是截断写，**保留**已存在的 ADS，所以重存同一个
/// 文件名不会清掉标记，必须显式删流。
///
/// 没有 `UnblockFile` 这个 API。上一版实现声明并调用了 `UnblockFileW`，并注释
/// 说它由 kernel32 导出 —— 实测 shlwapi / shell32 / kernel32 / kernelbase 里
/// 都没有这个导出（`GetProcAddress` 全部返回 NULL）。`cargo check` 不做链接，
/// 所以这个符号一路混到 CI 才炸成 `LNK2019: unresolved external symbol
/// UnblockFileW`，把整个 Tauri 打包链路打断。**链接错误只能靠链接发现。**
///
/// 非 Windows 或调用失败一律忽略：这是尽力而为的清理，不该让保存失败。
#[cfg(windows)]
fn unblock_mark_of_the_web(path: &std::path::Path) {
    let mut stream: Vec<u16> = path.as_os_str().encode_wide().collect();
    // 追加 ADS 名 ":Zone.Identifier" 与结尾 NUL。
    stream.extend(":Zone.Identifier\0".encode_utf16());
    // SAFETY: stream 以 NUL 结尾，内容完全由上面构造；DeleteFileW 不写入该
    // 缓冲区，返回值只表示成功与否。
    unsafe {
        DeleteFileW(stream.as_ptr());
    }
}

#[cfg(not(windows))]
fn unblock_mark_of_the_web(_path: &std::path::Path) {}

/// 把前端抓取的字节流写到用户经原生对话框选定的路径。
///
/// 只接受 dialog 插件返回的路径（前端保证来源），因此无需开放
/// tauri-plugin-fs 的任意路径写权限；父目录不存在时自动创建。
#[tauri::command]
fn save_bytes(path: String, data: Vec<u8>) -> Result<(), String> {
    if std::path::Path::new(&path).is_dir() {
        return Err("target path is a directory".into());
    }
    if let Some(parent) = std::path::Path::new(&path).parent() {
        if !parent.as_os_str().is_empty() {
            std::fs::create_dir_all(parent).map_err(|e| e.to_string())?;
        }
    }
    std::fs::write(&path, data).map_err(|e| e.to_string())?;
    unblock_mark_of_the_web(std::path::Path::new(&path));
    Ok(())
}

/// sidecar stdout/stderr 落盘路径（每次启动截断重开）。
///
/// 打开失败调查显示：sidecar 的 `[Errno 10048]` 等关键错误此前完全丢失
/// （子进程 stderr 无重定向），排障只能靠猜。落盘后失败弹窗可直接指路。
fn sidecar_log_path() -> std::path::PathBuf {
    std::env::temp_dir().join("pdf2zh-sidecar.log")
}

/// 读取日志末尾若干行，供启动失败弹窗直接展示。
///
/// 打开失败的现场往往只有一行关键信息（`unrecognized arguments: --port`、
/// `[Errno 10048]`、`No module named ...`），此前弹窗只给出日志路径，
/// 用户还得自己去 %TEMP% 里翻；把尾巴带进弹窗即可一眼定位。
///
/// 编码注意：历史日志里中文是 cp936 字节、ONNX Runtime 的 C++ stderr 是
/// UTF-16LE 字节，`read_to_string` 遇到非法 UTF-8 会整体失败（弹窗空白）。
/// 因此按字节读、lossy 解码，再去掉 NUL 与 ANSI 转义。
fn log_tail(path: &std::path::Path, max_lines: usize) -> String {
    let bytes = match std::fs::read(path) {
        Ok(bytes) => bytes,
        Err(_) => return String::new(),
    };
    let text = normalize_log_text(&String::from_utf8_lossy(&bytes));
    let mut tail: String = text
        .lines()
        .rev()
        .take(max_lines)
        .collect::<Vec<_>>()
        .into_iter()
        .rev()
        .collect::<Vec<_>>()
        .join("\n");
    // 单行超长（进度条、traceback）时只留末端，避免弹窗撑爆
    const MAX_CHARS: usize = 1500;
    let len = tail.chars().count();
    if len > MAX_CHARS {
        tail = tail.chars().skip(len - MAX_CHARS).collect();
    }
    tail
}

/// 规整日志文本：去 NUL（UTF-16LE 残块）+ 剥 ANSI 颜色转义。
fn normalize_log_text(raw: &str) -> String {
    let without_nul: String = raw.chars().filter(|c| *c != '\u{0}').collect();
    let mut out = String::with_capacity(without_nul.len());
    let mut chars = without_nul.chars().peekable();
    while let Some(c) = chars.next() {
        if c == '\u{1b}' {
            // ESC '[' ... 终止字节 0x40..=0x7e（CSI）；其它 ESC 序列整体丢弃
            if matches!(chars.peek(), Some('[')) {
                chars.next();
                for next in chars.by_ref() {
                    if ('\u{40}'..='\u{7e}').contains(&next) {
                        break;
                    }
                }
                continue;
            }
            continue;
        }
        out.push(c);
    }
    out
}

fn sidecar_stdio(log_path: &std::path::Path) -> (Stdio, Stdio) {
    match std::fs::File::create(log_path) {
        Ok(file) => match file.try_clone() {
            Ok(dup) => (file.into(), dup.into()),
            Err(_) => (Stdio::inherit(), Stdio::inherit()),
        },
        Err(_) => (Stdio::inherit(), Stdio::inherit()), // 退回旧行为
    }
}

/// 从 `start` 逐级向上寻找仓库根（同时含 `pdf2zh/pdf2zh.py` 与
/// `pyproject.toml`）。
///
/// 存在的理由见 `spawn_api_server` 的后备分支：未安装的 `target/release`
/// 可执行文件旁边没有捆绑 sidecar，只能退回 `python -m pdf2zh.pdf2zh`，
/// 而那条路径必须锚定到源码树，否则会命中全局 site-packages 里的旧版本。
fn find_repo_root(start: &std::path::Path) -> Option<std::path::PathBuf> {
    let mut cursor = Some(start);
    while let Some(dir) = cursor {
        if dir.join("pdf2zh").join("pdf2zh.py").is_file() && dir.join("pyproject.toml").is_file() {
            return Some(dir.to_path_buf());
        }
        cursor = dir.parent();
    }
    None
}

fn spawn_api_server(port: u16, log_path: &std::path::Path) -> Child {
    // 优先级：
    // 1. 捆绑 sidecar onedir 资源（tauri resources：安装目录下
    //    pdf2zh-api-sidecar/pdf2zh-api-sidecar.exe）—— 生产/分发形态；
    // 2. PDF2ZH_PYTHON 显式解释器 → `python -m pdf2zh.pdf2zh --api` —— 开发后备。
    //
    // 动态端口下理论上不再有同映像孤儿挡路；但强杀/崩溃遗留的僵尸仍会
    // 白白占着 ~64MB 内存，且单实例锁保证此刻不该有任何存活者——
    // spawn 前按映像名清场（best-effort，失败忽略）。开发态 python 后备
    // 不做此清理，避免误伤用户其他 python 进程。
    if let Ok(current_exe) = std::env::current_exe() {
        let exe_dir = current_exe.parent().expect("exe has no parent dir");
        let candidate = exe_dir.join("pdf2zh-api-sidecar/pdf2zh-api-sidecar.exe");
        if candidate.exists() {
            // best-effort 清场：单实例锁保证此刻不该有其他存活 sidecar
            let cleanup = std::process::Command::new("taskkill")
                .args(["/F", "/IM", "pdf2zh-api-sidecar.exe"])
                .output();
            if let Ok(out) = cleanup {
                eprintln!(
                    "stale sidecar cleanup rc={}",
                    out.status.code().unwrap_or(-1)
                );
            }
            let (out, err) = sidecar_stdio(log_path);
            let mut cmd = Command::new(&candidate);
            cmd.args(["--port", &port.to_string()])
                .env("PYTHONUTF8", "1")
                .env("PYTHONIOENCODING", "utf-8")
                .stdout(out)
                .stderr(err);
            #[cfg(windows)]
            cmd.creation_flags(CREATE_NO_WINDOW);
            return cmd
                .spawn()
                .unwrap_or_else(|e| panic!("failed to spawn bundled api sidecar: {e}"));
        }
    }
    let python = std::env::var("PDF2ZH_PYTHON").unwrap_or_else(|_| "python".to_string());
    let port_arg = port.to_string();
    let (out, err) = sidecar_stdio(log_path);
    // 开发后备必须拿到壳层实际注入前端的端口：曾漏传 --port，python 侧又
    // 硬编码 11009，动态端口下看门狗永远连不上自己的后端（本地启动失败）。
    let mut cmd = Command::new(&python);
    cmd.args(["-m", "pdf2zh.pdf2zh", "--api", "--port", &port_arg])
        .env("PYTHONUTF8", "1")
        .env("PYTHONIOENCODING", "utf-8")
        .stdout(out)
        .stderr(err);
    // 把后备路径锚定到源码树。
    //
    // 直接跑打包中间产物 `target/release/pdf2zh-desktop.exe` 时（旁边没有
    // `pdf2zh-api-sidecar/` 资源目录），就会走到这里；而双击运行时的工作
    // 目录不是仓库根，`python -m pdf2zh.pdf2zh` 于是解析到**全局已安装的
    // pdf2zh**。旧版本没有 `--port`，sidecar 以
    // `error: unrecognized arguments: --port` 秒退，应用只留下一个
    // 「启动失败」弹窗（打开失败的根因之一）。
    // 固定 cwd + PYTHONPATH 到仓库根后，后备路径永远跑当前源码。
    if let Ok(current_exe) = std::env::current_exe() {
        if let Some(root) = current_exe.parent().and_then(find_repo_root) {
            let mut search_path = root.clone().into_os_string();
            if let Some(existing) = std::env::var_os("PYTHONPATH") {
                if !existing.is_empty() {
                    search_path.push(if cfg!(windows) { ";" } else { ":" });
                    search_path.push(existing);
                }
            }
            cmd.current_dir(&root).env("PYTHONPATH", search_path);
        }
    }
    #[cfg(windows)]
    cmd.creation_flags(CREATE_NO_WINDOW);
    cmd.spawn()
        .expect("failed to spawn pdf2zh API server (check PDF2ZH_PYTHON)")
}

const MAIN_LABEL: &str = "main";

fn kill_server(server: &Arc<Mutex<Option<Child>>>) {
    if let Ok(mut guard) = server.lock() {
        if let Some(mut child) = guard.take() {
            let _ = child.kill();
        }
    }
}

/// 单实例守卫（早于一切副作用执行）。
///
/// 双开调查发现：tauri-plugin-single-instance 在 builder 初始化时才生效，
/// 而第二实例在那之前已经完成「taskkill 清场 + 拉起自己的 sidecar」——
/// 会把第一实例的后端误杀。这里用内核命名互斥体在 main() 最前面拦截，
/// 第二实例直接静默退出；插件的聚焦回调仍作为第二道防线保留。
#[cfg(windows)]
fn ensure_single_instance() {
    const ERROR_ALREADY_EXISTS: u32 = 183;
    #[link(name = "kernel32")]
    extern "system" {
        fn CreateMutexW(
            lpattributes: *mut core::ffi::c_void,
            binitialowner: i32,
            lpname: *const u16,
        ) -> *mut core::ffi::c_void;
        fn GetLastError() -> u32;
    }
    #[link(name = "user32")]
    extern "system" {
        fn MessageBoxW(
            hwnd: *mut core::ffi::c_void,
            text: *const u16,
            caption: *const u16,
            utype: u32,
        ) -> i32;
    }
    let name: Vec<u16> = std::os::windows::ffi::OsStrExt::encode_wide(std::ffi::OsStr::new(
        "Local\\PDFMathTranslate.SingleInstance",
    ))
    .chain(std::iter::once(0))
    .collect();
    unsafe {
        let _ = CreateMutexW(core::ptr::null_mut(), 0, name.as_ptr());
        if GetLastError() == ERROR_ALREADY_EXISTS {
            // 已有实例在运行：温和提示后退出（不做窗口聚焦——那是插件的事）。
            let msg: Vec<u16> = std::os::windows::ffi::OsStrExt::encode_wide(std::ffi::OsStr::new(
                "PDFMathTranslate 已在运行",
            ))
            .chain(std::iter::once(0))
            .collect();
            let cap: Vec<u16> = std::os::windows::ffi::OsStrExt::encode_wide(std::ffi::OsStr::new(
                "PDFMathTranslate",
            ))
            .chain(std::iter::once(0))
            .collect();
            MessageBoxW(
                core::ptr::null_mut(),
                msg.as_ptr(),
                cap.as_ptr(),
                0x40, // MB_ICONINFORMATION
            );
            std::process::exit(0);
        }
        // 故意不关闭互斥体句柄：持有到进程退出即所需语义。
    }
}

#[cfg(not(windows))]
fn ensure_single_instance() {}

/// 外部后端模式：设置 ``PDF2ZH_API_URL`` 时不再拉起 sidecar。
///
/// sidecar 的唯一职责就是承载 Python 后端；用户若已单独运行后端
/// （``pdf2zh --api --port N``、远程机器、或者调试时想复用同一个进程），
/// 再起一个既浪费内存又可能抢缓存库。此时直接把该地址注入前端。
fn external_api_url() -> Option<String> {
    std::env::var("PDF2ZH_API_URL")
        .ok()
        .map(|v| v.trim().trim_end_matches('/').to_string())
        .filter(|v| !v.is_empty())
}

fn main() {
    ensure_single_instance();
    let external_api = external_api_url();
    let port = if external_api.is_some() {
        0 // 不监听本地端口：没有要探活的子进程
    } else {
        api_port()
    };
    let log_path = sidecar_log_path();
    let server_slot = Arc::new(Mutex::new(if external_api.is_some() {
        None
    } else {
        Some(spawn_api_server(port, &log_path))
    }));
    let api_base = match &external_api {
        Some(url) => url.clone(),
        None => format!("http://127.0.0.1:{port}"),
    };
    let spawn_watchdog = external_api.is_none();
    let watchdog_slot = server_slot.clone();
    let exit_slot = server_slot.clone();

    let app = tauri::Builder::default()
        // 单实例：双开时第二实例立即退出并把已有主窗拉到前台。
        // 双开后端（内存×2、任务状态分裂）是打开失败调查中确认的故障面之一。
        .plugin(tauri_plugin_single_instance::init(|app, _args, _cwd| {
            use tauri::Manager;
            if let Some(w) = app.get_webview_window(MAIN_LABEL) {
                let _ = w.show();
                let _ = w.set_focus();
            }
        }))
        .plugin(tauri_plugin_dialog::init())
        .invoke_handler(tauri::generate_handler![save_bytes])
        .setup(move |app| {
            // 注入点：页面任何脚本执行之前生效（Phase A/B 约定的宿主接缝）。
            let init_script = format!(
                "window.__PDF2ZH_RUNTIME__ = {{ apiBase: '{}' }};",
                api_base
            );

            // 主窗口：立即可见。冷启动期（sidecar 导入+绑定端口 ~2-4s）由
            // SPA 的 ReadyGate 呈现「连接中」状态——冷启动 trace（doc/perf/
            // coldstart-trace/report.md）表明把显示押后到 API 就绪会让用户
            // 对着小闪屏盲等 4~5s，感知远差于立即给出真实 UI 骨架。
            tauri::WebviewWindowBuilder::new(
                app,
                MAIN_LABEL,
                tauri::WebviewUrl::default(),
            )
            .title("PDFMathTranslate")
            .inner_size(1200.0, 860.0)
            .initialization_script(&init_script)
            .build()?;

            let handle = app.handle().clone();
            if !spawn_watchdog {
                return Ok(());
            }
            std::thread::spawn(move || {
                // 启动看门狗：TCP 探活 + 子进程存活双监测。sidecar 提前死亡
                // （bind 冲突/依赖损坏）立即失败，不再傻等满超时；超时上限
                // 60s（实测 AV 与安装后扫描叠加时首启可达 20s+）。
                // guard 收窄到一个作用域：失败分支要 kill_server(&watchdog_slot)
                // 再抢同一把锁，`MutexGuard` 若活到闭包结尾就会自锁（旧实现即
                // 死在这里：弹完错误对话框后进程既不退出也不回收 sidecar）。
                let outcome = {
                    let mut guard = watchdog_slot.lock().ok();
                    match guard.as_mut().and_then(|c| c.as_mut()) {
                        Some(child) => match wait_for_api(port, child, 60) {
                            (true, _) => None,
                            (false, why) => Some(why),
                        },
                        None => Some("internal error: server handle missing".to_string()),
                    }
                };
                if let Some(why) = outcome {
                    eprintln!("pdf2zh API server failed on 127.0.0.1:{port}: {why}");
                    use tauri_plugin_dialog::{DialogExt, MessageDialogKind};
                    let tail = log_tail(&log_path, 25);
                    let _ = handle
                        .dialog()
                        .message(format!(
                            "PDFMathTranslate 启动失败 / Failed to start\n\n{why}\n\n日志 / log:\n{}\n\n{}",
                            log_path.display(),
                            if tail.is_empty() {
                                "<empty>".to_string()
                            } else {
                                tail
                            }
                        ))
                        .kind(MessageDialogKind::Error)
                        .blocking_show();
                    kill_server(&watchdog_slot);
                    handle.exit(1);
                    return;
                }
                // R-17：后端已就绪，转入运行期健康看门狗（30 s 间隔 / 3 s 超时
                // / 连续 3 次失败 emit 前端横幅）。
                runtime_watchdog(&handle, port);
            });

            Ok(())
        })
        .build(tauri::generate_context!())
        .expect("error while building tauri application");

    app.run(move |_app_handle, event| {
        // 主进程退出时回收 API 子进程。
        if matches!(event, tauri::RunEvent::Exit) {
            kill_server(&exit_slot);
        }
    });
}
