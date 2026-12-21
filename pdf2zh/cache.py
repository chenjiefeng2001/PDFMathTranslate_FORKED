import logging
import os
import json
import hashlib
import atexit
import threading
import time
import copy
from collections import OrderedDict

from peewee import Model, SqliteDatabase, AutoField, CharField, TextField, SQL, fn
from typing import Optional

# we don't init the database here
db = SqliteDatabase(None)
logger = logging.getLogger(__name__)


class _TranslationCache(Model):
    id = AutoField()
    translate_engine = CharField(max_length=20)
    translate_engine_params = TextField()
    original_text = TextField()
    translation = TextField()

    class Meta:
        database = db
        constraints = [SQL("""
            UNIQUE (
                translate_engine,
                translate_engine_params,
                original_text
                )
            ON CONFLICT REPLACE
            """)]


class _FileCache(Model):
    """文件级别的翻译缓存：记录已翻译完成的文件的 hash -> 输出文件路径映射"""

    id = AutoField()
    file_hash = CharField(max_length=64, unique=True)
    file_name = CharField(max_length=512)
    lang_in = CharField(max_length=10)
    lang_out = CharField(max_length=10)
    service = CharField(max_length=50)
    mono_path = TextField()
    dual_path = TextField()
    page_range = TextField(default="")
    created_at = CharField(max_length=32)

    class Meta:
        database = db


# === 缓存写合并 ===
# 每段一次 INSERT + commit，在 4 个并行 worker 同库写时会产生锁竞争。
# 攒批提交（默认 32 条或显式 flush）把提交次数降一个数量级；代价是崩溃时
# 最多丢一批缓存（只是重译，不影响任何产物）。
_WRITE_BATCH = 32
_pending_lock = threading.Lock()
_pending_writes: list[dict] = []


def _enqueue_write(row: dict) -> None:
    with _pending_lock:
        _pending_writes.append(row)
        full = len(_pending_writes) >= _WRITE_BATCH
    if full:
        flush_translation_cache()


def flush_translation_cache() -> int:
    """把待写缓存一次性写入（幂等；返回写入条数）。

    维护接口（stats/prune/clear）与进程退出前都必须先调用它，
    否则会看到“已经写过却查不到”的旧状态。单条失败与整批 busy 各重试一次。
    """
    with _pending_lock:
        rows = _pending_writes[:]
        _pending_writes.clear()
    if not rows:
        return 0
    written_total = 0
    last_err: Optional[Exception] = None
    for _attempt in (1, 2):
        failed: list[dict] = []
        written_round = 0
        try:
            with db.atomic():
                for row in rows:
                    try:
                        _TranslationCache.create(**row)
                        written_round += 1
                    except Exception as exc:  # noqa: BLE001 -- 单条冲突不拖垮整批
                        last_err = exc
                        failed.append(row)
        except Exception as exc:  # noqa: BLE001 -- SQLite busy: 整批退避重试
            last_err = exc
            written_round = 0
            failed = rows
        written_total += written_round
        if not failed:
            _maybe_enforce_retention()
            return written_total
        rows = failed
        time.sleep(0.2)
    logger.warning("cache batch write failed (%d rows): %s", len(rows), last_err)
    return written_total


atexit.register(flush_translation_cache)


class TranslationCache:
    #: 进程内 LRU 上限。同一段文本在分块/分页/多文件之间高度重复：
    #: 命中时省掉一次 SQLite 查询（实测大库 p50 0.47ms、p99 15ms）。
    _MEMO_MAX = 4096
    _memo: "OrderedDict[tuple, str]" = OrderedDict()
    _memo_lock = threading.Lock()

    @classmethod
    def _memo_get(cls, key: tuple) -> Optional[str]:
        with cls._memo_lock:
            if key not in cls._memo:
                return None
            cls._memo.move_to_end(key)
            return cls._memo[key]

    @classmethod
    def _memo_put(cls, key: tuple, value: str) -> None:
        with cls._memo_lock:
            cls._memo[key] = value
            cls._memo.move_to_end(key)
            while len(cls._memo) > cls._MEMO_MAX:
                cls._memo.popitem(last=False)

    @classmethod
    def clear_memo(cls) -> None:
        """清空进程内 LRU（缓存被裁剪/清空/测试隔离时调用）。"""
        with cls._memo_lock:
            cls._memo.clear()

    @staticmethod
    def _sort_dict_recursively(obj):
        if isinstance(obj, (set, frozenset)):
            return sorted(
                (TranslationCache._sort_dict_recursively(item) for item in obj),
                key=repr,
            )
        if isinstance(obj, dict):
            return {
                k: TranslationCache._sort_dict_recursively(obj[k])
                for k in sorted(obj.keys(), key=lambda item: str(item))
            }
        elif isinstance(obj, list):
            return [TranslationCache._sort_dict_recursively(item) for item in obj]
        return obj

    def __init__(self, translate_engine: str, translate_engine_params: dict = None):
        assert (
            len(translate_engine) < 20
        ), "current cache require translate engine name less than 20 characters"
        self.translate_engine = translate_engine
        self.replace_params(translate_engine_params)

    # The program typically starts multi-threaded translation
    # only after cache parameters are fully configured,
    # so thread safety doesn't need to be considered here.
    def replace_params(self, params: dict = None):
        if params is None:
            params = {}
        self.params = copy.deepcopy(params)
        params = self._sort_dict_recursively(self.params)
        self.translate_engine_params = json.dumps(params)

    def update_params(self, params: dict = None):
        if params is None:
            params = {}
        self.params.update(params)
        self.replace_params(self.params)

    def add_params(self, k: str, v):
        self.params[k] = v
        self.replace_params(self.params)

    # Since peewee and the underlying sqlite are thread-safe,
    # get and set operations don't need locks.
    def get(self, original_text: str) -> Optional[str]:
        """查询缓存;SQLite busy(并行页 worker 写冲突)时退避重试一次。

        失败降级为未命中(代价=同段文本重复翻译),绝不向翻译主流程抛异常。
        先查进程内 LRU，命中时完全不碰 SQLite。
        """
        key = (self.translate_engine, self.translate_engine_params, original_text)
        memo = self._memo_get(key)
        if memo is not None:
            return memo
        last_err: Optional[Exception] = None
        for _attempt in (1, 2):
            try:
                result = _TranslationCache.get_or_none(
                    translate_engine=self.translate_engine,
                    translate_engine_params=self.translate_engine_params,
                    original_text=original_text,
                )
                if result is not None:
                    self._memo_put(key, result.translation)
                    return result.translation
                return None
            except Exception as e:
                last_err = e
                time.sleep(0.2)
        logger.warning("Error getting cache after retry: %s", last_err)
        return None

    def set(self, original_text: str, translation: str):
        """写入缓存：先进进程内 LRU 与待写队列，攒批提交（默认 32 条）。

        失败由 :func:`flush_translation_cache` 统一重试一次并记 warning。
        缓存丢失只会导致重译，绝不影响翻译产物。
        """
        self._memo_put(
            (self.translate_engine, self.translate_engine_params, original_text),
            translation,
        )
        _enqueue_write(
            {
                "translate_engine": self.translate_engine,
                "translate_engine_params": self.translate_engine_params,
                "original_text": original_text,
                "translation": translation,
            }
        )


# ========== 文件级 Hash 缓存操作 ==========


def compute_file_hash(file_path: str) -> str:
    """计算文件的 SHA256 哈希值"""
    sha256 = hashlib.sha256()
    with open(file_path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            sha256.update(chunk)
    return sha256.hexdigest()


def get_file_cache(file_hash: str) -> Optional[dict]:
    """根据文件 hash 查找是否已有翻译缓存"""
    try:
        result = _FileCache.get_or_none(file_hash=file_hash)
        if (
            result is not None
            and os.path.exists(result.mono_path)
            and os.path.exists(result.dual_path)
        ):
            return {
                "file_hash": result.file_hash,
                "file_name": result.file_name,
                "lang_in": result.lang_in,
                "lang_out": result.lang_out,
                "service": result.service,
                "mono_path": result.mono_path,
                "dual_path": result.dual_path,
                "page_range": result.page_range,
                "created_at": result.created_at,
            }
        # 文件已被删除，清除缓存记录
        if result is not None:
            result.delete_instance()
            logger.info(f"缓存文件已不存在，清除 hash 记录: {file_hash[:12]}...")
    except Exception as e:
        logger.debug(f"Error getting file cache: {e}")
    return None


def set_file_cache(
    file_hash: str,
    file_name: str,
    lang_in: str,
    lang_out: str,
    service: str,
    mono_path: str,
    dual_path: str,
    page_range: str = "",
) -> None:
    """记录已翻译完成的文件缓存"""
    from datetime import datetime

    try:
        _FileCache.create(
            file_hash=file_hash,
            file_name=file_name,
            lang_in=lang_in,
            lang_out=lang_out,
            service=service,
            mono_path=mono_path,
            dual_path=dual_path,
            page_range=page_range,
            created_at=datetime.now().isoformat(),
        )
        logger.info(f"文件翻译缓存已记录: {file_name} ({file_hash[:12]}...)")
    except Exception as e:
        logger.warning("Error setting file cache: %s", e)


def _normalize_page_range(value: Optional[str]) -> str:
    return ",".join(
        part.strip() for part in str(value or "").split(",") if part.strip()
    )


def check_file_cache(
    file_path: str,
    lang_in: str,
    lang_out: str,
    service: str,
    page_range: str = "",
) -> Optional[dict]:
    """综合检查：计算文件 hash 并查看是否已有缓存"""
    try:
        file_hash = compute_file_hash(file_path)
        cache = get_file_cache(file_hash)
        if cache:
            # 验证翻译参数是否匹配
            if (
                cache["lang_in"] == lang_in
                and cache["lang_out"] == lang_out
                and cache["service"] == service
                and _normalize_page_range(cache.get("page_range"))
                == _normalize_page_range(page_range)
            ):
                return cache
    except Exception as e:
        logger.debug(f"Error checking file cache: {e}")
    return None


def get_all_cached_hashes() -> set:
    """获取所有已缓存的文件的 hash 集合，用于前端快速展示"""
    try:
        results = _FileCache.select()
        return {r.file_hash for r in results}
    except Exception as e:
        logger.debug(f"Error getting all cached hashes: {e}")
        return set()


def _resolve_cache_db_path():
    """缓存库路径：``PDF2ZH_CACHE_DIR`` > ``~/.cache/pdf2zh``。

    为什么要这个环境变量
    ------------------
    路径原先是硬编码的 ``~/.cache/pdf2zh``，于是**测试套件会往用户真实缓存里
    写**。实测后果不只是"脏"：本机那个库长到 754 MB / 811,917 行之后，
    ``tests/test_translator.py`` 里两条普普通通的缓存用例在全量跑时从 0.06s
    涨到 36s / 27s（单跑时库是干净的，所以单跑永远看不出来）。

    ``pdf2zh/translation_cache.py`` 早就有同名钩子，这里补齐 —— 两套缓存库
    各自一个位置、重定向方式却不一致，是实打实的接线缺口。

    目录不可创建时退回默认路径并告警：缓存写不进去不该让翻译失败。
    """
    default_dir = os.path.join(os.path.expanduser("~"), ".cache", "pdf2zh")
    env_dir = (os.environ.get("PDF2ZH_CACHE_DIR") or "").strip()
    if not env_dir:
        return default_dir
    try:
        os.makedirs(env_dir, exist_ok=True)
    except OSError as exc:
        logger.warning(
            "PDF2ZH_CACHE_DIR %s not usable (%s); falling back to default",
            env_dir,
            str(exc)[:120],
        )
        return default_dir
    return env_dir


def init_db(remove_exists=False):
    cache_folder = _resolve_cache_db_path()
    os.makedirs(cache_folder, exist_ok=True)
    # The current version does not support database migration, so add the version number to the file name.
    cache_db_path = os.path.join(cache_folder, "cache.v1.db")
    if remove_exists and os.path.exists(cache_db_path):
        os.remove(cache_db_path)
    db.init(
        cache_db_path,
        pragmas={
            "journal_mode": "wal",
            # 并行页翻译 worker 同时写缓存:锁等待放宽到 30s(与
            # translation_cache.py 一致)。旧值 1000ms 时 busy 冲突即失败,
            # 写入被吞 -> 缓存丢失 -> 同段文本重复走网络翻译。
            "busy_timeout": 30000,
            "synchronous": "normal",
        },
    )
    db.create_tables([_TranslationCache, _FileCache], safe=True)


def init_test_db():
    import tempfile

    cache_db_path = tempfile.mktemp(suffix=".db")
    test_db = SqliteDatabase(
        cache_db_path,
        pragmas={
            "journal_mode": "wal",
            "busy_timeout": 1000,
        },
    )
    test_db.bind([_TranslationCache, _FileCache], bind_refs=False, bind_backrefs=False)
    test_db.connect()
    test_db.create_tables([_TranslationCache, _FileCache], safe=True)
    # 进程内 LRU 属于“上一个库”，换库后必须清空，否则读到已不存在库里的旧值。
    TranslationCache.clear_memo()
    return test_db


def clean_test_db(test_db):
    test_db.drop_tables([_TranslationCache, _FileCache])
    test_db.close()
    db_path = test_db.database
    if os.path.exists(db_path):
        os.remove(test_db.database)
    wal_path = db_path + "-wal"
    if os.path.exists(wal_path):
        os.remove(wal_path)
    shm_path = db_path + "-shm"
    if os.path.exists(shm_path):
        os.remove(shm_path)
    # 还原全局绑定：peewee 的 bind 是改模型的 _meta.database，close 不会撤销。
    # 不还原的话，后续任何缓存读写都会打到这个已关闭/已删除的测试库
    # （表现为 peewee.OperationalError: no such table: _translationcache）。
    db.bind([_TranslationCache, _FileCache], bind_refs=False, bind_backrefs=False)
    TranslationCache.clear_memo()


init_db()


# ========== 缓存生命周期（统计 / 裁剪 / 清空） ==========
# 背景：legacy 缓存没有任何淘汰机制，实测本机已长到 1.28 GB / 547,202 行。
# 旧行只增不减，查询长尾（p99 15ms）随之变差；用户也没有任何入口查看或清理。

#: 自动保留：每 N 次写入检查一次。用自增 id 估算行数（max(id)），
#: 按 id 区间删除最旧行 —— O(1)，绝不在热路径上 COUNT(*)。
_RETENTION_CHECK_EVERY = 256
_retention_lock = threading.Lock()
_retention_writes = 0


def _max_cache_rows() -> int:
    """``PDF2ZH_CACHE_MAX_ROWS``（默认 200000；0 = 不自动淘汰）。"""
    raw = (os.environ.get("PDF2ZH_CACHE_MAX_ROWS") or "").strip()
    if not raw:
        return 200_000
    try:
        return max(0, int(raw))
    except ValueError:
        return 200_000


def _maybe_enforce_retention() -> int:
    """有界缓存增长：返回本次删除的行数（未到检查点/未超限时为 0）。"""
    global _retention_writes
    with _retention_lock:
        _retention_writes += 1
        due = _retention_writes % max(1, _RETENTION_CHECK_EVERY) == 0
    if not due:
        return 0
    max_rows = _max_cache_rows()
    if max_rows <= 0:
        return 0
    try:
        newest = _TranslationCache.select(fn.MAX(_TranslationCache.id)).scalar()
        if not newest or newest <= max_rows:
            return 0
        removed = (
            _TranslationCache.delete()
            .where(_TranslationCache.id <= newest - max_rows)
            .execute()
        )
        if removed:
            logger.info(
                "cache retention: removed %d old rows (keep=%d)", removed, max_rows
            )
        return removed
    except Exception as exc:  # noqa: BLE001 -- 清理失败不该影响翻译
        logger.debug("cache retention failed: %s", exc)
        return 0


def _cache_db_path() -> str:
    try:
        if db.database is not None:
            return str(db.database)
    except Exception:  # noqa: BLE001 -- 未初始化时回落到路径解析
        pass
    return os.path.join(_resolve_cache_db_path(), "cache.v1.db")


def cache_stats() -> dict:
    """缓存现状：行数、库大小、进程内 LRU 条目数（先落盘待写批次）。"""
    flush_translation_cache()
    path = _cache_db_path()
    rows = None
    try:
        rows = _TranslationCache.select().count()
    except Exception as exc:  # noqa: BLE001 -- 统计失败不该让设置页报错
        logger.debug("cache stats failed: %s", exc)
    size = os.path.getsize(path) if os.path.exists(path) else 0
    return {
        "db_path": path,
        "rows": rows,
        "size_bytes": size,
        "size_mb": round(size / 1048576, 1),
        "memo_entries": len(TranslationCache._memo),
    }


def prune_translation_cache(max_rows: int = 200_000, vacuum: bool = False) -> dict:
    """只保留最新的 ``max_rows`` 行（按自增 id ≈ 插入顺序）。

    ``vacuum=True`` 会执行 SQLite ``VACUUM`` 真正归还磁盘空间（大库耗时长，
    默认关闭；仅裁剪也会复用空闲页，不再增长）。
    """
    flush_translation_cache()
    before = cache_stats()
    max_rows = max(0, int(max_rows))
    deleted = 0
    try:
        total = _TranslationCache.select().count()
        excess = total - max_rows
        if excess > 0:
            cutoff = (
                _TranslationCache.select(_TranslationCache.id)
                .order_by(_TranslationCache.id.desc())
                .offset(max_rows)
                .limit(1)
                .scalar()
            )
            if cutoff is not None:
                deleted = (
                    _TranslationCache.delete()
                    .where(_TranslationCache.id <= cutoff)
                    .execute()
                )
        if vacuum:
            db.execute_sql("VACUUM")
    except Exception as exc:
        logger.warning("cache prune failed: %s", exc)
        raise
    TranslationCache.clear_memo()
    return {
        "deleted": deleted,
        "vacuum": bool(vacuum),
        "before": before,
        "after": cache_stats(),
    }


def clear_translation_cache() -> dict:
    """清空翻译缓存（含文件级 hash 缓存记录；不删除已生成的 PDF）。"""
    flush_translation_cache()
    before = cache_stats()
    deleted = 0
    try:
        deleted = _TranslationCache.delete().execute()
        _FileCache.delete().execute()
    except Exception as exc:
        logger.warning("cache clear failed: %s", exc)
        raise
    TranslationCache.clear_memo()
    return {"deleted": deleted, "before": before, "after": cache_stats()}
