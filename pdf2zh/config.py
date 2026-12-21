import json
from pathlib import Path
from threading import RLock  # 改成 RLock
import os
import copy

from pdf2zh.secrets import is_protected, protect, unprotect

#: 凭据类键名标记：只有这些值需要加密（模型名/URL/开关保持可读）。
_SECRET_KEY_MARKERS = ("KEY", "TOKEN", "SECRET", "PASSWORD", "AUTH", "CREDENTIAL")


def _looks_secret(key) -> bool:
    upper = str(key or "").upper()
    return any(marker in upper for marker in _SECRET_KEY_MARKERS)


def _protect_envs(envs):
    """落盘前加密凭据值（按键名判定；None/非字符串原样保留）。"""
    return {
        key: (
            protect(value) if isinstance(value, str) and _looks_secret(key) else value
        )
        for key, value in (envs or {}).items()
    }


def _unprotect_envs(envs):
    """读取后解密凭据值；返回新字典，避免调用方改到配置内存态。

    所有字符串都过一遍 ``unprotect``（它只处理 ``dpapi:`` 前缀），这样即使
    将来某个“不敏感”键名也被加密，读取侧仍然正确。
    """
    return {
        key: (unprotect(value) if isinstance(value, str) else value)
        for key, value in (envs or {}).items()
    }


def _migrate_plaintext_secrets(envs) -> bool:
    """把已存在的明文凭据原地加密；返回是否有改动。

    老用户的 key 是明文存的，不能要求他们“重新保存一次”才受保护：
    启动时静默迁移一次即可（``protect`` 幂等，已加密的值不动）。
    """
    changed = False
    for key, value in list((envs or {}).items()):
        if (
            isinstance(value, str)
            and value
            and _looks_secret(key)
            and not is_protected(value)
        ):
            envs[key] = protect(value)
            changed = changed or envs[key] != value
    return changed


class ConfigManager:
    _instance = None
    _lock = RLock()  # 用 RLock 替换 Lock，允许在同一个线程中重复获取锁
    #: 配置修订号（见 _save_config / revision）
    _revision = 0

    @classmethod
    def get_instance(cls):
        """获取单例实例"""
        # 先判断是否存在实例，如果不存在再加锁进行初始化
        if cls._instance is None:
            with cls._lock:
                if cls._instance is None:
                    cls._instance = cls()
        return cls._instance

    def __init__(self):
        # 防止重复初始化
        if hasattr(self, "_initialized") and self._initialized:
            return
        self._initialized = True

        env_dir = (os.environ.get("PDF2ZH_CONFIG_DIR") or "").strip()
        base = (
            Path(env_dir) if env_dir else Path.home() / ".config" / "PDFMathTranslate"
        )
        self._config_path = base / "config.json"
        self._config_data = {}

        # 这里不要再加锁，因为外层可能已经加了锁 (get_instance), RLock也无妨
        self._ensure_config_exists()
        self._migrate_stored_secrets()

    def _migrate_stored_secrets(self):
        """把老配置里的明文凭据静默加密一次（``protect`` 幂等）。"""
        migrated = False
        for translator in self._config_data.get("translators", []) or []:
            migrated = (
                _migrate_plaintext_secrets(translator.get("envs") or {}) or migrated
            )
        if migrated:
            self._save_config()

    def _ensure_config_exists(self, isInit=True):
        """确保配置文件存在，如果不存在则创建默认配置"""
        # 这里也不需要显式再次加锁，原因同上，方法体中再调用 _load_config()，
        # 而 _load_config() 内部会加锁。因为 RLock 是可重入的，不会阻塞。
        if not self._config_path.exists():
            if isInit:
                self._config_path.parent.mkdir(parents=True, exist_ok=True)
                self._config_data = {}  # 默认配置内容
                self._save_config()
            else:
                raise ValueError(f"config file {self._config_path} not found!")
        else:
            self._load_config()

    def _load_config(self):
        """从 config.json 中加载配置"""
        with self._lock:  # 加锁确保线程安全
            with self._config_path.open("r", encoding="utf-8") as f:
                self._config_data = json.load(f)

    def _save_config(self):
        """保存配置到 config.json"""
        with self._lock:  # 加锁确保线程安全
            # 移除循环引用并写入
            cleaned_data = self._remove_circular_references(self._config_data)
            with self._config_path.open("w", encoding="utf-8") as f:
                json.dump(cleaned_data, f, indent=4, ensure_ascii=False)
            # 每次落盘都递增修订号：翻译器复用缓存（pdf2zh.translator.
            # get_shared_translator）据此判断凭据/配置是否已变化，
            # 避免“保存了新 key 却还在用旧实例”。
            type(self)._revision += 1

    @classmethod
    def revision(cls) -> int:
        """配置修订号（只增不减；任何落盘都会递增）。"""
        return cls._revision

    def _remove_circular_references(self, obj, seen=None):
        """递归移除循环引用"""
        if seen is None:
            seen = set()
        # 仅容器类型可能构成循环引用；字符串/数字等不可变对象会被
        # CPython 驻留共享（同一字面量是同一对象），若一并跟踪 id 会把
        # 重复出现的相同值误判为循环引用而改写为 null。
        if not isinstance(obj, (dict, list)):
            return obj
        obj_id = id(obj)
        if obj_id in seen:
            return None  # 遇到已处理过的对象，视为循环引用
        seen.add(obj_id)

        if isinstance(obj, dict):
            return {
                k: self._remove_circular_references(v, seen) for k, v in obj.items()
            }
        return [self._remove_circular_references(i, seen) for i in obj]

    @classmethod
    def custome_config(cls, file_path):
        """使用自定义路径加载配置文件"""
        custom_path = Path(file_path)
        if not custom_path.exists():
            raise ValueError(f"Config file {custom_path} not found!")
        # 加锁
        with cls._lock:
            instance = cls()
            instance._config_path = custom_path
            # 此处传 isInit=False，若不存在则报错；若存在则正常 _load_config()
            instance._ensure_config_exists(isInit=False)
            cls._instance = instance

    @classmethod
    def get(cls, key, default=None):
        """获取配置值"""
        instance = cls.get_instance()
        # 读取时，加锁或不加锁都行。但为了统一，我们在修改配置前后都要加锁。
        # get 只要最终需要保存，则会加锁 -> _save_config()
        if key in instance._config_data:
            return instance._config_data[key]

        # 若环境变量中存在该 key，则使用环境变量并写回 config
        if key in os.environ:
            value = os.environ[key]
            instance._config_data[key] = value
            instance._save_config()
            return value

        # 若 default 不为 None，则设置并保存
        if default is not None:
            instance._config_data[key] = default
            instance._save_config()
            return default

        # 找不到则抛出异常
        # raise KeyError(f"{key} is not found in config file or environment variables.")
        return default

    @classmethod
    def set(cls, key, value):
        """设置配置值并保存"""
        instance = cls.get_instance()
        with instance._lock:
            instance._config_data[key] = value
            instance._save_config()

    @classmethod
    def get_translator_by_name(cls, name):
        """根据 name 获取对应的 translator 配置（凭据已解密，返回新字典）"""
        instance = cls.get_instance()
        translators = instance._config_data.get("translators", [])
        for translator in translators:
            if translator.get("name") == name:
                return _unprotect_envs(translator.get("envs") or {})
        return None

    @classmethod
    def set_translator_by_name(cls, name, new_translator_envs):
        """根据 name 设置或更新 translator 配置（凭据加密后再落盘）"""
        instance = cls.get_instance()
        protected = _protect_envs(new_translator_envs)
        with instance._lock:
            translators = instance._config_data.get("translators", [])
            for translator in translators:
                if translator.get("name") == name:
                    translator["envs"] = copy.deepcopy(protected)
                    instance._save_config()
                    return
            translators.append({"name": name, "envs": copy.deepcopy(protected)})
            instance._config_data["translators"] = translators
            instance._save_config()

    @classmethod
    def get_env_by_translatername(cls, translater_name, name, default=None):
        """根据 name 获取对应的 translator 配置（返回解密后的值）"""
        instance = cls.get_instance()
        translators = instance._config_data.get("translators", [])
        for translator in translators:
            if translator.get("name") == translater_name.name:
                stored = unprotect(translator["envs"].get(name))
                if stored:
                    return stored
                else:
                    with instance._lock:
                        translator["envs"][name] = default
                        instance._save_config()
                        return default

        with instance._lock:
            translators = instance._config_data.get("translators", [])
            for translator in translators:
                if translator.get("name") == translater_name.name:
                    translator["envs"][name] = default
                    instance._save_config()
                    return default
            translators.append(
                {
                    "name": translater_name.name,
                    "envs": copy.deepcopy(translater_name.envs),
                }
            )
            instance._config_data["translators"] = translators
            instance._save_config()
            return default

    @classmethod
    def delete(cls, key):
        """删除配置值并保存"""
        instance = cls.get_instance()
        with instance._lock:
            if key in instance._config_data:
                del instance._config_data[key]
                instance._save_config()

    @classmethod
    def clear(cls):
        """删除配置值并保存"""
        instance = cls.get_instance()
        with instance._lock:
            instance._config_data = {}
            instance._save_config()

    @classmethod
    def all(cls):
        """返回所有配置项"""
        instance = cls.get_instance()
        # 这里只做读取操作，一般可不加锁。不过为了保险也可以加锁。
        return instance._config_data

    @classmethod
    def remove(cls):
        instance = cls.get_instance()
        with instance._lock:
            os.remove(instance._config_path)
