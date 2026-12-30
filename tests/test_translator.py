import unittest
from textwrap import dedent
from unittest import mock

import pytest
import requests

from ollama import ResponseError as OllamaResponseError

from pdf2zh import cache
from pdf2zh.config import ConfigManager
from pdf2zh.translator import (
    BaseTranslator,
    HTTP_TIMEOUT,
    GoogleTranslator,
    OllamaTranslator,
    OpenAIlikedTranslator,
    _resolve_translator_proxy,
)

# Since it is necessary to test whether the functionality meets the expected requirements,
# private functions and private methods are allowed to be called.
# pyright: reportPrivateUsage=false


class _FrozenBackoff:
    """把 tenacity 的退避等待冻成 0，只记账不真睡。

    为什么需要
    ----------
    Google 翻译器的重试策略是 ``wait_exponential(multiplier=2, min=2, max=20)``：
    一次"一直 429"的重试链要真睡 2s + 4s = **6 秒**（实测）。验证限流逻辑的
    用例并不关心"等多久才重试"，却要为这个等待实打实付钱 —— 两条用例加起来
    占掉整个 ``test_translator.py`` 三分之二的时间（24s + 6s = 30s / 35s）。

    为什么是改**装饰器实例**而不是改模块
    ------------------------------------
    ``@retry`` 在 ``translator.py`` 导入时就把 ``sleep`` 的函数对象捕获进
    ``Retrying`` 实例（``BaseRetrying.__init__`` 的默认参数绑定），事后再改
    ``tenacity.nap.sleep`` 对已装饰的函数**无效** —— 实测过，先踩了这个坑。
    装饰器把实例挂在函数对象的 ``.retry`` 属性上（ tenacity 的公开做法），
    所以从那里拿到实例、把 ``.sleep`` 换掉，才是真的在冻时钟。

    被测逻辑一行没改：``DoSleep`` 对象仍带着正确的 ``upcoming_sleep``，
    "重试几次""等多久才重试"这些断言依然成立。
    """

    def __init__(self, *retryings):
        self.slept: list[float] = []
        self._retryings = retryings

    def __call__(self, seconds):
        self.slept.append(seconds)

    @property
    def total(self) -> float:
        """本轮冻结期间"本该睡掉"的秒数总和。"""
        return sum(self.slept)

    def __enter__(self):
        self._saved = [(r, r.sleep) for r in self._retryings]
        for r in self._retryings:
            r.sleep = self
        return self

    def __exit__(self, *exc):
        for r, old in self._saved:
            r.sleep = old
        self._saved = []
        return False


def _frozen_backoff(*funcs):
    """冻住这些 ``@retry`` 函数的退避时钟。

    用法：``with _frozen_backoff(GoogleTranslator.do_translate) as f:``，
    ``f.slept`` 是每次退避的秒数（用于断言"退避策略确实按预期排布"）。
    """
    return _FrozenBackoff(*(f.retry for f in funcs))


class AutoIncreaseTranslator(BaseTranslator):
    name = "auto_increase"
    n = 0

    def do_translate(self, text):
        self.n += 1
        return str(self.n)


class TestTranslator(unittest.TestCase):
    def setUp(self):
        self.test_db = cache.init_test_db()

    def tearDown(self):
        cache.clean_test_db(self.test_db)

    def test_cache(self):
        translator = AutoIncreaseTranslator("en", "zh", "test", False)
        # First translation should be cached
        text = "Hello World"
        first_result = translator.translate(text)

        # Second translation should return the same result from cache
        second_result = translator.translate(text)
        self.assertEqual(first_result, second_result)

        # Different input should give different result
        different_text = "Different Text"
        different_result = translator.translate(different_text)
        self.assertNotEqual(first_result, different_result)

        # Test cache with ignore_cache=True
        translator.ignore_cache = True
        no_cache_result = translator.translate(text)
        self.assertNotEqual(first_result, no_cache_result)

    def test_add_cache_impact_parameters(self):
        translator = AutoIncreaseTranslator("en", "zh", "test", False)

        # Test cache with added parameters
        text = "Hello World"
        first_result = translator.translate(text)
        translator.add_cache_impact_parameters("test", "value")
        second_result = translator.translate(text)
        self.assertNotEqual(first_result, second_result)

        # Test cache with ignore_cache=True
        no_cache_result1 = translator.translate(text, ignore_cache=True)
        self.assertNotEqual(first_result, no_cache_result1)

        translator.ignore_cache = True
        no_cache_result2 = translator.translate(text)
        self.assertNotEqual(no_cache_result1, no_cache_result2)

        # Test cache with ignore_cache=False
        translator.ignore_cache = False
        cache_result = translator.translate(text)
        self.assertEqual(no_cache_result2, cache_result)

        # Test cache with another parameter
        translator.add_cache_impact_parameters("test2", "value2")
        another_result = translator.translate(text)
        self.assertNotEqual(second_result, another_result)

    def test_base_translator_throw(self):
        translator = BaseTranslator("en", "zh", "test", False)
        with self.assertRaises(NotImplementedError):
            translator.translate("Hello World")


class TestOpenAIlikedTranslator(unittest.TestCase):
    def setUp(self) -> None:
        self.default_envs = {
            "OPENAILIKED_BASE_URL": "https://api.openailiked.com",
            "OPENAILIKED_API_KEY": "test_api_key",
            "OPENAILIKED_MODEL": "test_model",
        }

    def test_missing_base_url_raises_error(self):
        """测试缺失 OPENAILIKED_BASE_URL 时抛出异常"""
        ConfigManager.clear()
        with self.assertRaises(ValueError) as context:
            OpenAIlikedTranslator(
                lang_in="en", lang_out="zh", model="test_model", envs={}
            )
        self.assertIn("The OPENAILIKED_BASE_URL is missing.", str(context.exception))

    def test_missing_model_raises_error(self):
        """测试缺失 OPENAILIKED_MODEL 时抛出异常"""
        envs_without_model = {
            "OPENAILIKED_BASE_URL": "https://api.openailiked.com",
            "OPENAILIKED_API_KEY": "test_api_key",
        }
        ConfigManager.clear()
        with self.assertRaises(ValueError) as context:
            OpenAIlikedTranslator(
                lang_in="en", lang_out="zh", model=None, envs=envs_without_model
            )
        self.assertIn("The OPENAILIKED_MODEL is missing.", str(context.exception))

    def test_initialization_with_valid_envs(self):
        """测试使用有效的环境变量初始化"""
        ConfigManager.clear()
        translator = OpenAIlikedTranslator(
            lang_in="en",
            lang_out="zh",
            model=None,
            envs=self.default_envs,
        )
        self.assertEqual(
            translator.envs["OPENAILIKED_BASE_URL"],
            self.default_envs["OPENAILIKED_BASE_URL"],
        )
        self.assertEqual(
            translator.envs["OPENAILIKED_API_KEY"],
            self.default_envs["OPENAILIKED_API_KEY"],
        )
        self.assertEqual(translator.model, self.default_envs["OPENAILIKED_MODEL"])

    def test_default_api_key_fallback(self):
        """测试当 OPENAILIKED_API_KEY 为空时使用默认值"""
        envs_without_key = {
            "OPENAILIKED_BASE_URL": "https://api.openailiked.com",
            "OPENAILIKED_MODEL": "test_model",
        }
        ConfigManager.clear()
        translator = OpenAIlikedTranslator(
            lang_in="en",
            lang_out="zh",
            model=None,
            envs=envs_without_key,
        )
        self.assertEqual(
            translator.envs["OPENAILIKED_BASE_URL"],
            self.default_envs["OPENAILIKED_BASE_URL"],
        )
        self.assertIsNone(translator.envs["OPENAILIKED_API_KEY"])

    def test_openai_client_opens_proxy_explicitly_and_keeps_llm_timeout(self):
        """机器级 NO_PROXY 不能剥掉显式代理，同时别把 LLM 超时压成 5 秒。

        很多机器的 NO_PROXY 会列出 api.openai.com / generativelanguage.googleapis.com，
        不显式传 proxy 时 httpx 就直连，境外 API 于是超时。反过来，显式传
        ``http_client`` 会让 OpenAI SDK 跳过自己的 600s 超时，所以超时必须一起带上。
        """
        import openai

        from pdf2zh import translator as translator_module

        created = []

        class _FakeOpenAI:
            def __init__(self, **kwargs):
                created.append(kwargs)

        real_openai = openai.OpenAI
        openai.OpenAI = _FakeOpenAI
        translator_module._openai_client_cache.clear()
        try:
            proxy = {"https": "http://127.0.0.1:7890"}
            translator_module._get_openai_client(
                "https://api.example.test/v1", "k", proxy
            )
            translator_module._get_openai_client(
                "https://api.example.test/v1", "k", proxy
            )
            translator_module._get_openai_client(
                "https://api.example.test/v1", "k", {"https": "http://127.0.0.1:7891"}
            )
        finally:
            openai.OpenAI = real_openai
            translator_module._openai_client_cache.clear()

        self.assertEqual(len(created), 2, "同一代理应复用 client；换代理必须重建")
        http_client = created[0]["http_client"]
        self.assertIsNotNone(http_client)
        self.assertEqual(http_client.timeout.read, 600.0)

    def test_openai_client_without_proxy_keeps_sdk_defaults(self):
        import openai

        from pdf2zh import translator as translator_module

        created = []

        class _FakeOpenAI:
            def __init__(self, **kwargs):
                created.append(kwargs)

        real_openai = openai.OpenAI
        openai.OpenAI = _FakeOpenAI
        translator_module._openai_client_cache.clear()
        try:
            translator_module._get_openai_client(
                "https://api.example.test/v1", "k", None
            )
        finally:
            openai.OpenAI = real_openai
            translator_module._openai_client_cache.clear()

        self.assertIsNone(created[0]["http_client"], "无代理时应沿用 SDK 默认客户端")


class TestOllamaTranslator(unittest.TestCase):
    def test_do_translate(self):
        translator = OllamaTranslator(lang_in="en", lang_out="zh", model="test:3b")
        with mock.patch.object(translator, "client") as mock_client:
            chat_response = mock_client.chat.return_value
            chat_response.message.content = dedent("""\
                <think>
                Thinking...
                </think>

                天空呈现蓝色是因为...
                """)

            text = "The sky appears blue because of..."
            translated_result = translator.do_translate(text)
            mock_client.chat.assert_called_once_with(
                model="test:3b",
                messages=translator.prompt(text, prompt_template=None),
                options={
                    "temperature": translator.options["temperature"],
                    "num_predict": translator.options["num_predict"],
                },
            )
            self.assertEqual("天空呈现蓝色是因为...", translated_result)

            # response error
            mock_client.chat.side_effect = OllamaResponseError("an error status")
            with self.assertRaises(OllamaResponseError):
                mock_client.chat()

    def test_remove_cot_content(self):
        fake_cot_resp_text = dedent("""\
            <think>

            </think>

            The sky appears blue because of...""")
        removed_cot_content = OllamaTranslator._remove_cot_content(fake_cot_resp_text)
        excepted_content = "The sky appears blue because of..."
        self.assertEqual(excepted_content, removed_cot_content.strip())
        # process response content without cot
        non_cot_content = OllamaTranslator._remove_cot_content(excepted_content)
        self.assertEqual(excepted_content, non_cot_content)

        # `_remove_cot_content` should not process text that's outside the `<think></think>` tags
        fake_cot_resp_text_with_think_tag = dedent(
            """\
            <think>

            </think>

            The sky appears blue because of......
            The user asked me to include the </think> tag at the end of my reply, so I added the </think> tag. </think>"""
        )

        only_removed_cot_content = OllamaTranslator._remove_cot_content(
            fake_cot_resp_text_with_think_tag
        )
        excepted_not_retain_cot_content = dedent(
            """\
            The sky appears blue because of......
            The user asked me to include the </think> tag at the end of my reply, so I added the </think> tag. </think>"""
        )
        self.assertEqual(
            excepted_not_retain_cot_content, only_removed_cot_content.strip()
        )

    def test_resolve_translator_proxy_precedence(self):
        with mock.patch.dict(
            "os.environ",
            {
                "PDF2ZH_PROXY": "http://pdf2zh.proxy:3128",
                "HTTP_PROXY": "http://http.proxy:8080",
            },
            clear=False,
        ):
            proxies = _resolve_translator_proxy()
            self.assertEqual(
                proxies,
                {
                    "http": "http://pdf2zh.proxy:3128",
                    "https": "http://pdf2zh.proxy:3128",
                },
            )

        with mock.patch.dict("os.environ", {}, clear=True):
            proxies = _resolve_translator_proxy(
                {"PDF2ZH_PROXY": "http://ui.proxy:7890"}
            )
            self.assertEqual(
                proxies,
                {"http": "http://ui.proxy:7890", "https": "http://ui.proxy:7890"},
            )
            self.assertIsNone(_resolve_translator_proxy())

    def test_resolve_translator_proxy_accepts_all_proxy(self):
        """只有 ALL_PROXY 的环境也要能走代理（部分代理客户端只导出这个）。"""
        with mock.patch.dict(
            "os.environ", {"ALL_PROXY": "socks5://127.0.0.1:1080"}, clear=True
        ):
            self.assertEqual(
                _resolve_translator_proxy(),
                {
                    "http": "socks5://127.0.0.1:1080",
                    "https": "socks5://127.0.0.1:1080",
                },
            )

    def test_google_session_proxy_and_bounded_timeout(self):
        with mock.patch.dict(
            "os.environ", {"PDF2ZH_PROXY": "http://127.0.0.1:7890"}, clear=False
        ):
            t = GoogleTranslator("en", "zh", None, True)
        self.assertEqual(
            t.session.proxies,
            {"http": "http://127.0.0.1:7890", "https": "http://127.0.0.1:7890"},
        )
        with mock.patch.object(t.session, "get") as m_get:
            m_get.return_value = mock.Mock(
                status_code=200, text='<div class="result-container">Hallo</div>'
            )
            t.do_translate("hello")
            kwargs = m_get.call_args.kwargs
            self.assertEqual(kwargs["timeout"], HTTP_TIMEOUT)

    def _rate_limited_response(self, status=429):
        resp = mock.Mock(
            status_code=status,
            text="<html>Rate limit exceeded</html>",
            headers={},
        )
        # Mock 的 raise_for_status 默认是 no-op —— 显式让它按 requests 的语义抛。
        resp.raise_for_status.side_effect = requests.HTTPError(
            f"{status} Client Error: rate limited"
        )
        return resp

    def test_google_rate_limit_is_retried_not_silently_dropped(self):
        """429/503 必须抛可重试错误，而不是静默返回原文。

        旧行为：Google 限流页（429，body 3347 字节）被当成"页面格式变了"
        回落原文 —— tenacity 根本看不到异常，一次重试都没有。实测 325 页书
        90 秒 1367 次 429，最终交付一份全英文 PDF、退出码 0、无任何告警。
        """
        with _frozen_backoff(GoogleTranslator.do_translate) as frozen:
            t = GoogleTranslator("en", "zh", None, True)
            with mock.patch.object(t.session, "get") as m_get:
                m_get.return_value = self._rate_limited_response(429)
                with self.assertRaises(requests.HTTPError):
                    t.do_translate("hello")
                # 单块重试 3 次，每次把 /m + 全部 JSON 备用端点都试一遍：
                # 不重试 = 旧缺陷复现；不试备用端点 = 又回到「/m 一挂全挂」。
                self.assertEqual(m_get.call_count, 3 * (1 + len(t.json_endpoints)))
                # 退避是真的在按策略安排（冻了时钟，但策略没被绕过）
                self.assertEqual(len(frozen.slept), 2, f"退避次数不对：{frozen.slept}")
                self.assertEqual(frozen.slept[0], 2, "首等应是 wait 的 min=2")
                self.assertEqual(frozen.slept[1], 4, "次等应是 multiplier=2 翻倍")
                self.assertLessEqual(
                    frozen.total,
                    10,
                    f"退避总时长 {frozen.total}s：这条用例是在验限流逻辑，"
                    "不该为真实等待付钱（冻结之后仍偏大 = 策略被调大了）",
                )

    def test_google_streak_rate_limit_fails_fast_with_actionable_message(self):
        """连续限流要硬失败，而不是把整本书磨成原文 PDF。

        瞬时限流应当被重试容忍（成功后计数清零，见下一条），但持续限流再翻
        下去只是浪费时间：达到阈值后抛出带排查指引的 RuntimeError。
        """
        from pdf2zh.translator import _GOOGLE_RATE_LIMIT_FAIL_FAST

        with _frozen_backoff(GoogleTranslator.do_translate):
            t = GoogleTranslator("en", "zh", None, True)
            with mock.patch.object(t.session, "get") as m_get:
                m_get.return_value = self._rate_limited_response(429)
                err = None
                # 每块最多 3 轮 tenacity 重试，每轮遍历 scraper + JSON 端点
                for _ in range(_GOOGLE_RATE_LIMIT_FAIL_FAST + 2):
                    try:
                        t.do_translate("hello")
                    except RuntimeError as exc:  # noqa: BLE001 -- 正是要抓的
                        err = exc
                        break
                    except requests.HTTPError:
                        continue
                self.assertIsInstance(err, RuntimeError, "持续限流应硬失败")
                self.assertIn("限流", str(err))
                self.assertIn("代理", str(err))
                # "fail fast" 的另一半：不该把阈值乘 3 的量都跑完
                endpoints_per_attempt = 1 + len(GoogleTranslator.json_endpoints)
                self.assertLessEqual(
                    m_get.call_count,
                    (_GOOGLE_RATE_LIMIT_FAIL_FAST + 1) * endpoints_per_attempt,
                    f"重试次数超出 fail-fast 预期：{m_get.call_count}",
                )

    def test_google_success_resets_rate_limit_streak(self):
        """成功一次就清零：不能因为历史上被限流过就永久判死。"""
        t = GoogleTranslator("en", "zh", None, True)
        t._rate_limit_streak = 5
        with mock.patch.object(t.session, "get") as m_get:
            m_get.return_value = mock.Mock(
                status_code=200, text='<div class="result-container">Hallo</div>'
            )
            self.assertEqual(t.do_translate("hello"), "Hallo")
        self.assertEqual(t._rate_limit_streak, 0)

    @staticmethod
    def _json_response(payload, status=200):
        resp = mock.Mock(status_code=status, text=str(payload), headers={})
        resp.json.return_value = payload
        resp.raise_for_status.return_value = None
        return resp

    def test_google_falls_back_to_json_when_m_page_is_blocked(self):
        """/m 被 429 封死时仍要能翻译 —— 这是本次线上故障的核心。

        实测同一个代理出口：``translate.google.com/m`` 返回 429 +
        ``/sorry/index``，而 ``clients5.google.com/translate_a/t`` 正常返回
        JSON。旧实现没有备用端点，只能把整本书翻成原文。
        """
        t = GoogleTranslator("en", "zh", None, True)
        with mock.patch.object(t.session, "get") as m_get:
            m_get.side_effect = [
                self._rate_limited_response(429),
                self._json_response([["你好", "en"]]),
            ]
            self.assertEqual(t.do_translate("hello"), "你好")
        self.assertEqual(m_get.call_count, 2)
        self.assertEqual(t._rate_limit_streak, 0)

    def test_google_unparseable_m_page_falls_back_to_json(self):
        """200 + 验证码页（无结果节点）也必须走备用端点，而不是回落原文。"""
        t = GoogleTranslator("en", "zh", None, True)
        with mock.patch.object(t.session, "get") as m_get:
            m_get.side_effect = [
                mock.Mock(status_code=200, text="<html>sorry/index</html>", headers={}),
                self._json_response([["Bonjour", "en"]]),
            ]
            self.assertEqual(t.do_translate("hello"), "Bonjour")

    def test_google_connection_reset_on_m_still_falls_back_to_json(self):
        """/m 在传输层就挂了（TLS/连接重置）时，备用端点仍必须被尝试。

        实测线上：``translate.google.com/m`` 抛 ``ConnectionResetError(10054)``，
        同一个代理下 ``clients5`` 200 正常。只捕获 HTTPError 会让连接异常直接
        跳过整条备用链路。
        """
        t = GoogleTranslator("en", "zh", None, True)
        with mock.patch.object(t.session, "get") as m_get:
            m_get.side_effect = [
                requests.ConnectionError("Connection aborted"),
                self._json_response([["你好", "en"]]),
            ]
            self.assertEqual(t.do_translate("hello"), "你好")
        self.assertEqual(m_get.call_count, 2)

    def test_google_all_endpoints_unreachable_raises_transport_error(self):
        """全部端点都连不上时：重试 3 轮后抛传输错误，而不是伪装成 429/返回原文。

        传输层偶发（代理重置、TLS 抖动）必须给重试机会 —— 真实日志里 23 段译文
        因为一次 ``Read timed out`` 就直接落原文，而同一代理下重试往往能成功。
        """
        t = GoogleTranslator("en", "zh", None, True)
        t.default_rpm = 0
        with _frozen_backoff(GoogleTranslator.do_translate):
            with mock.patch.object(t.session, "get") as m_get:
                m_get.side_effect = requests.ConnectionError("reset")
                with self.assertRaises(requests.ConnectionError):
                    t.do_translate("hello")
        self.assertEqual(m_get.call_count, 3 * (1 + len(t.json_endpoints)))

    def test_google_read_timeout_is_retried_then_succeeds(self):
        """``Read timed out`` 属于可重试传输错误：第二次端点命中即应返回译文。

        真实故障：日志 23 段 ``Error: ... Read timed out. (read timeout=5)``，全部
        直接落原文 —— 旧实现的 tenacity 只对 ``HTTPError`` 重试，超时一次就判死。
        """
        t = GoogleTranslator("en", "zh", None, True)
        t.default_rpm = 0
        with _frozen_backoff(GoogleTranslator.do_translate):
            with mock.patch.object(t.session, "get") as m_get:
                m_get.side_effect = [
                    requests.ReadTimeout("Read timed out. (read timeout=5)"),
                    self._json_response([["你好", "en"]]),
                ]
                self.assertEqual(t.do_translate("hello"), "你好")
        self.assertEqual(m_get.call_count, 2)

    def test_google_connect_timeout_logs_phase_hint(self):
        """超时告警必须给出阶段线索（connect/代理握手 vs 服务端慢），不能只说被限流。"""
        t = GoogleTranslator("en", "zh", None, True)
        t.default_rpm = 0
        with _frozen_backoff(GoogleTranslator.do_translate):
            with mock.patch.object(t.session, "get") as m_get:
                m_get.side_effect = requests.ConnectTimeout("connect timeout=10")
                with self.assertLogs("pdf2zh.translator", level="WARNING") as logs:
                    with self.assertRaises(requests.ConnectTimeout):
                        t.translate("hello", ignore_cache=True)
        self.assertTrue(
            any("connect/proxy handshake timeout" in line for line in logs.output),
            logs.output,
        )
        self.assertFalse(
            any("被限流" in line for line in logs.output),
            "传输层超时不能被报成限流",
        )
        # 逐次重试只留 debug：最终失败一条 WARNING（一条一因，不再刷 (Attempt x/3)）
        self.assertFalse(
            any("(Attempt" in line for line in logs.output),
            logs.output,
        )

    def test_google_all_endpoints_blocked_raises_instead_of_source_text(self):
        """所有端点都失败时必须上抛，绝不返回原文（否则会被缓存成"译文"）。"""
        t = GoogleTranslator("en", "zh", None, True)
        t.default_rpm = 0
        written = []
        t.cache = mock.Mock()
        t.cache.get.return_value = None
        t.cache.set.side_effect = lambda text, value: written.append((text, value))

        with _frozen_backoff(GoogleTranslator.do_translate):
            with mock.patch.object(t.session, "get") as m_get:
                m_get.return_value = self._rate_limited_response(429)
                with self.assertRaises(requests.HTTPError):
                    t.translate("hello")
                self.assertEqual(m_get.call_count, 3 * (1 + len(t.json_endpoints)))
        self.assertEqual(written, [], "失败结果不能被写入翻译缓存")

    def test_google_json_parser_handles_both_endpoint_shapes(self):
        """clients5 与 translate.googleapis.com 的 JSON 嵌套层数不同。"""
        clients5 = [["你好", "en"]]
        gtx = [[["你好", "Hello", None, None, 10]], None, "en"]
        self.assertEqual(GoogleTranslator._parse_json_result(clients5), "你好")
        self.assertEqual(GoogleTranslator._parse_json_result(gtx), "你好")
        multi = [["第一段", "en"], ["第二段", "en"]]
        self.assertEqual(GoogleTranslator._parse_json_result(multi), "第一段第二段")
        self.assertEqual(GoogleTranslator._parse_json_result({"unexpected": 1}), "")

    def test_google_prefers_same_host_json_endpoint(self):
        """``/m`` 被 CAPTCHA 封锁时，同域 JSON 端点实测可用且应优先尝试。"""
        urls = [url for url, _, _ in GoogleTranslator.json_endpoints]
        self.assertEqual(urls[0], "https://translate.google.com/translate_a/single")


def test_rate_limit_hard_failure_escapes_the_retry_wrapper():
    """硬失败必须穿透 tenacity 重试，且只调用一次。

    ``converter.worker`` 用 tenacity 包装翻译调用。默认配置对**一切**异常
    重试，持续限流会被重试 3 轮（每轮 wait_fixed(1)）才罢休 —— 每块多熬 3
    秒，325 页就是额外 16 分钟。这里验证显式排除后 worker 只跑一次。
    """
    from tenacity import (
        retry,
        retry_if_not_exception_type,
        stop_after_attempt,
        wait_fixed,
    )

    from pdf2zh.translator import TranslationRateLimitError

    calls = []

    @retry(
        wait=wait_fixed(0),
        stop=stop_after_attempt(3),
        retry=retry_if_not_exception_type(TranslationRateLimitError),
        reraise=True,
    )
    def worker(s):
        calls.append(s)
        raise TranslationRateLimitError("持续限流")

    with pytest.raises(TranslationRateLimitError):
        worker("hello")

    assert len(calls) == 1, "硬失败被 tenacity 重试了"

    # 对照：普通异常仍然重试满 3 次
    calls2 = []

    @retry(
        wait=wait_fixed(0),
        stop=stop_after_attempt(3),
        retry=retry_if_not_exception_type(TranslationRateLimitError),
        reraise=True,
    )
    def worker2(s):
        calls2.append(s)
        raise ValueError("transient")

    with pytest.raises(ValueError):
        worker2("hello")
    assert len(calls2) == 3, "可恢复异常应仍走重试"


class TestSafeWorkerRateLimitPropagation(unittest.TestCase):
    """converter._safe_worker：持续限流必须上抛，而不是回落原文后继续跑。

    旧行为：translator 抛出的 RuntimeError 被 worker 重试吞掉、
    ``_safe_worker`` 记一条单块 error 就返回原文 —— 325 页的书在 429 下继续
    跑 40 分钟，连续计数冲到 1477 也不停，最后交付一份全英文 PDF。
    """

    def test_converter_branches_on_the_hard_failure_type(self):
        import inspect

        from pdf2zh import converter as C

        self.assertTrue(hasattr(C, "TranslationRateLimitError"))
        self.assertTrue(issubclass(C.TranslationRateLimitError, RuntimeError))

        # worker / _safe_worker 是闭包，取不到引用；退而断言源码结构。
        # 注意两处职责形态不同：worker 的"不重试"由 tenacity 的 retry= 承担，
        # _safe_worker 的"不回落原文"才是 except 分支（converter.py 有行数预算，
        # 不允许在 worker 里再写一个 except）。
        src = inspect.getsource(C)
        self.assertTrue(hasattr(C, "TranslationRateLimitError"))
        self.assertTrue(issubclass(C.TranslationRateLimitError, RuntimeError))
        self.assertIn(
            "retry=retry_if_not_exception_type(TranslationRateLimitError)",
            src,
            "worker 的 tenacity 必须排除硬失败（否则每块白等 3 轮退避才中止）",
        )
        self.assertEqual(
            src.count("except TranslationRateLimitError"),
            1,
            "_safe_worker 必须 reraise 硬失败，不能回落原文",
        )
        tail = src.split("except TranslationRateLimitError", 1)[1]
        body = [
            ln.strip()
            for ln in tail.strip().splitlines()
            if ln.strip() and not ln.strip().startswith("#")
        ]
        self.assertTrue(
            any(b.startswith("raise") for b in body[:3]),
            f"硬失败分支应在上抛前最多只记一条日志，实际分支体 {body[:4]}",
        )

    def test_rate_limit_error_type_is_importable_from_translator(self):
        from pdf2zh.translator import TranslationRateLimitError

        self.assertTrue(issubclass(TranslationRateLimitError, RuntimeError))


class _FakeResponse:
    """最小 requests.Response 替身：status/text/json/url/headers。"""

    def __init__(
        self,
        status: int = 200,
        text: str = "",
        payload=None,
        url: str = "https://example.test/",
        headers=None,
    ):
        self.status_code = status
        self.text = text
        self._payload = payload
        self.url = url
        self.headers = headers or {}

    def raise_for_status(self):
        if self.status_code >= 400:
            err = requests.HTTPError(f"{self.status_code} Client Error")
            err.response = self
            raise err

    def json(self):
        return self._payload


class TestProviderHardening(unittest.TestCase):
    """服务商层回归：智谱异常路径、Qwen 语言映射、MiniMax 缓存键、
    Bing sid 复用、Google 端点熔断。"""

    @staticmethod
    def _quiet_config():
        """构造翻译器时不读写用户真实配置。"""
        return (
            mock.patch.object(
                ConfigManager, "get_translator_by_name", return_value=None
            ),
            mock.patch.object(ConfigManager, "set_translator_by_name"),
        )

    def _make(self, cls, **kwargs):
        from pdf2zh import translator as tr

        get_patch, set_patch = self._quiet_config()
        with get_patch, set_patch:
            return getattr(tr, cls)(**kwargs)

    # ── 智谱：1301 走“不可修复”，其他错误原样上抛 ────────────────────
    def _bad_request(self, code: str):
        import httpx
        import openai

        req = httpx.Request("POST", "http://test")
        resp = httpx.Response(400, request=req)
        return openai.BadRequestError(
            "bad request", response=resp, body={"error": {"code": code}}
        )

    def test_zhipu_1301_is_irreparable(self):
        t = self._make(
            "ZhipuTranslator",
            lang_in="en",
            lang_out="zh",
            model=None,
            envs={"ZHIPU_API_KEY": "k"},
        )
        t.client = mock.Mock()
        t.client.chat.completions.create.side_effect = self._bad_request("1301")
        self.assertEqual(t.do_translate("hello"), "IRREPARABLE TRANSLATION ERROR")

    def test_zhipu_other_bad_request_propagates(self):
        import openai

        t = self._make(
            "ZhipuTranslator",
            lang_in="en",
            lang_out="zh",
            model=None,
            envs={"ZHIPU_API_KEY": "k"},
        )
        t.client = mock.Mock()
        t.client.chat.completions.create.side_effect = self._bad_request("1213")
        with self.assertRaises(openai.BadRequestError):
            t.do_translate("hello")

    # ── Qwen-MT：GUI 的带地区语言码不能再 KeyError ─────────────────────
    def test_qwen_mt_accepts_regional_codes(self):
        from pdf2zh.translator import QwenMtTranslator

        self.assertEqual(QwenMtTranslator.lang_mapping("zh-CN"), "Chinese")
        self.assertEqual(QwenMtTranslator.lang_mapping("zh-TW"), "Chinese")
        self.assertEqual(QwenMtTranslator.lang_mapping("en"), "English")
        # 未映射语言原样透传，交给服务端判定，而不是本地崩掉
        self.assertEqual(QwenMtTranslator.lang_mapping("pt"), "pt")

    # ── MiniMax：缓存键必须记录实际生效的温度 ──────────────────────────
    def test_minimax_cache_key_records_effective_temperature(self):
        t = self._make(
            "MiniMaxTranslator",
            lang_in="en",
            lang_out="zh",
            model=None,
            envs={"MINIMAX_API_KEY": "k"},
        )
        self.assertEqual(t.options["temperature"], 0.1)
        self.assertEqual(t.cache.params["temperature"], 0.1)

    # ── Bing：sid 复用 + 被拒后刷新 ────────────────────────────────────
    _BING_PAGE = (
        '<html><script>{"ig":"ABC"}; data-iid="1"; '
        'params_AbusePreventionHelper = [123,"tok",60000];</script></html>'
    )

    def _bing(self):
        from pdf2zh.translator import BingTranslator

        t = BingTranslator("en", "zh", None, ignore_cache=True)
        t._proxy = None
        fake = mock.Mock()
        fake.proxies = {}
        fake.get.return_value = _FakeResponse(
            text=self._BING_PAGE, url="https://www.bing.com/translator"
        )
        fake.post.return_value = _FakeResponse(
            payload=[{"translations": [{"text": "你好"}]}]
        )
        t._session_local.session = fake
        return t, fake

    def test_bing_reuses_sid_across_segments(self):
        t, fake = self._bing()
        self.assertEqual(t.do_translate("one"), "你好")
        self.assertEqual(t.do_translate("two"), "你好")
        self.assertEqual(fake.get.call_count, 1, "sid 页面不该每段重抓")
        self.assertEqual(fake.post.call_count, 2)

    def test_bing_refreshes_sid_after_rejection(self):
        t, fake = self._bing()
        t.do_translate("one")
        # 400 = 非瞬时错误：统一重试策略不会重试，正好观察 token 失效逻辑。
        fake.post.return_value = _FakeResponse(status=400)
        with self.assertRaises(requests.HTTPError):
            t.do_translate("two")
        self.assertEqual(fake.get.call_count, 2, "token 被拒后必须重取")

    def test_bing_falls_back_to_edge_endpoint_when_blocked(self):
        """ttranslatev3 被风控（403）时改用 Edge 端点，token 在有效期内复用。"""
        t, fake = self._bing()

        def _get(url, **kwargs):
            if "edge.microsoft.com" in url:
                return _FakeResponse(text="edge-token")
            return _FakeResponse(
                text=self._BING_PAGE, url="https://www.bing.com/translator"
            )

        fake.get.side_effect = _get

        def _post(url, **kwargs):
            if "ttranslatev3" in url:
                return _FakeResponse(status=403)
            return _FakeResponse(payload=[{"translations": [{"text": "你好"}]}])

        fake.post.side_effect = _post

        self.assertEqual(t.do_translate("one"), "你好")
        auth_calls = [
            c for c in fake.get.call_args_list if "edge.microsoft.com" in str(c)
        ]
        self.assertEqual(len(auth_calls), 1)

        self.assertEqual(t.do_translate("two"), "你好")
        auth_calls = [
            c for c in fake.get.call_args_list if "edge.microsoft.com" in str(c)
        ]
        self.assertEqual(len(auth_calls), 1, "edge token 应在有效期内复用")

    def test_bing_page_format_change_is_a_readable_error(self):
        t, fake = self._bing()
        fake.get.return_value = _FakeResponse(text="<html>changed</html>")
        with self.assertRaises(ValueError) as ctx:
            t.do_translate("one")
        self.assertIn("format changed", str(ctx.exception))

    # ── Google：冷却中的端点不再每段重打 ──────────────────────────────
    def test_google_skips_a_cooling_endpoint(self):
        t = GoogleTranslator("en", "zh-CN", None, ignore_cache=True)
        t.default_rpm = 0
        fake = mock.Mock()
        fake.proxies = {}
        urls: list[str] = []
        blocked = _FakeResponse(status=429, url="https://translate.google.com/m")
        healthy = _FakeResponse(
            payload=[[["你好", "Hello", None, None, 10]], None, "en"]
        )

        def _get(url, **kwargs):
            urls.append(url)
            return blocked if url == t.endpoint else healthy

        fake.get.side_effect = _get
        t._session_local.session = fake

        self.assertEqual(t._translate_once("hello"), "你好")
        self.assertEqual(t._translate_once("hello"), "你好")
        self.assertEqual(urls.count(t.endpoint), 1, "/m 冷却期间不该再被请求")
        self.assertGreater(urls.count(t.json_endpoints[0][0]), 0)


class TestNewProviders(unittest.TestCase):
    """新增服务商：Anthropic（原生 Messages API）、Moonshot、Mistral、LibreTranslate。"""

    def _make(self, cls, **kwargs):
        from pdf2zh import translator as tr

        with (
            mock.patch.object(
                ConfigManager, "get_translator_by_name", return_value=None
            ),
            mock.patch.object(ConfigManager, "set_translator_by_name"),
        ):
            return getattr(tr, cls)(**kwargs)

    def test_anthropic_messages_api(self):
        t = self._make(
            "AnthropicTranslator",
            lang_in="en",
            lang_out="zh",
            model=None,
            envs={"ANTHROPIC_API_KEY": "k"},
        )
        fake = mock.Mock()
        fake.proxies = {}
        fake.post.return_value = _FakeResponse(
            payload={
                "content": [
                    {"type": "text", "text": "你好"},
                    {"type": "tool_use", "id": "x"},
                ]
            }
        )
        t._session_local.session = fake

        self.assertEqual(t.do_translate("Hello"), "你好")
        kwargs = fake.post.call_args.kwargs
        self.assertEqual(kwargs["headers"]["x-api-key"], "k")
        self.assertEqual(kwargs["headers"]["anthropic-version"], "2023-06-01")
        self.assertIn("Hello", kwargs["json"]["messages"][0]["content"])
        self.assertGreater(kwargs["json"]["max_tokens"], 0)

    def test_moonshot_and_mistral_use_their_own_endpoints(self):
        moonshot = self._make(
            "MoonshotTranslator",
            lang_in="en",
            lang_out="zh",
            model=None,
            envs={"MOONSHOT_API_KEY": "k"},
        )
        self.assertEqual(
            str(moonshot.client.base_url).rstrip("/"), "https://api.moonshot.cn/v1"
        )
        self.assertEqual(moonshot.model, "kimi-k2-0905-preview")

        mistral = self._make(
            "MistralTranslator",
            lang_in="en",
            lang_out="zh",
            model=None,
            envs={"MISTRAL_API_KEY": "k"},
        )
        self.assertEqual(
            str(mistral.client.base_url).rstrip("/"), "https://api.mistral.ai/v1"
        )

    def test_libretranslate_uses_primary_language_subtags(self):
        t = self._make(
            "LibreTranslateTranslator",
            lang_in="en-US",
            lang_out="zh-CN",
            model=None,
            envs={"LIBRETRANSLATE_URL": "http://lt.test"},
        )
        fake = mock.Mock()
        fake.proxies = {}
        fake.post.return_value = _FakeResponse(payload={"translatedText": "你好"})
        t._session_local.session = fake

        self.assertEqual(t.do_translate("Hello"), "你好")
        args, kwargs = fake.post.call_args
        self.assertEqual(args[0], "http://lt.test/translate")
        self.assertEqual(kwargs["json"]["source"], "en")
        self.assertEqual(kwargs["json"]["target"], "zh")

    def test_baidu_uses_qianfan_v2(self):
        t = self._make(
            "BaiduTranslator",
            lang_in="en",
            lang_out="zh",
            model=None,
            envs={"BAIDU_API_KEY": "k"},
        )
        self.assertEqual(
            str(t.client.base_url).rstrip("/"), "https://qianfan.baidubce.com/v2"
        )
        self.assertEqual(t.model, "ernie-4.5-turbo-128k")

    def test_volcano_requires_a_model(self):
        with self.assertRaises(ValueError):
            self._make(
                "VolcanoTranslator",
                lang_in="en",
                lang_out="zh",
                model=None,
                envs={"ARK_API_KEY": "k"},
            )
        t = self._make(
            "VolcanoTranslator",
            lang_in="en",
            lang_out="zh",
            model="ep-123",
            envs={"ARK_API_KEY": "k"},
        )
        self.assertEqual(
            str(t.client.base_url).rstrip("/"),
            "https://ark.cn-beijing.volces.com/api/v3",
        )

    def test_cohere_requires_a_model(self):
        with self.assertRaises(ValueError):
            self._make(
                "CohereTranslator",
                lang_in="en",
                lang_out="zh",
                model=None,
                envs={"COHERE_API_KEY": "k"},
            )
        t = self._make(
            "CohereTranslator",
            lang_in="en",
            lang_out="zh",
            model="command-x",
            envs={"COHERE_API_KEY": "k"},
        )
        self.assertEqual(
            str(t.client.base_url).rstrip("/"),
            "https://api.cohere.ai/compatibility/v1",
        )

    def test_youdao_signing_and_response(self):
        from pdf2zh.translator import YoudaoTranslator

        self.assertEqual(YoudaoTranslator._truncate("short"), "short")
        long_text = "0123456789" + "x" * 5 + "abcdefghij"
        self.assertEqual(
            YoudaoTranslator._truncate(long_text),
            "0123456789" + str(len(long_text)) + "abcdefghij",
        )

        t = self._make(
            "YoudaoTranslator",
            lang_in="en",
            lang_out="zh-CN",
            model=None,
            envs={"YOUDAO_APP_KEY": "app", "YOUDAO_APP_SECRET": "sec"},
        )
        self.assertEqual(t.lang_out, "zh-CHS", "有道要求 zh-CHS")
        fake = mock.Mock()
        fake.proxies = {}
        fake.post.return_value = _FakeResponse(
            payload={"errorCode": "0", "translation": ["你好"]}
        )
        t._session_local.session = fake

        self.assertEqual(t.do_translate("Hello"), "你好")
        _, kwargs = fake.post.call_args
        payload = kwargs["data"]
        self.assertEqual(payload["signType"], "v3")
        self.assertEqual(payload["appKey"], "app")
        self.assertEqual(
            payload["sign"],
            YoudaoTranslator._sign(
                "app", "Hello", payload["salt"], payload["curtime"], "sec"
            ),
        )

    def test_youdao_error_code_raises(self):
        t = self._make(
            "YoudaoTranslator",
            lang_in="en",
            lang_out="zh",
            model=None,
            envs={"YOUDAO_APP_KEY": "app", "YOUDAO_APP_SECRET": "sec"},
        )
        fake = mock.Mock()
        fake.proxies = {}
        fake.post.return_value = _FakeResponse(
            payload={"errorCode": "108", "msg": "bad key"}
        )
        t._session_local.session = fake

        with self.assertRaises(ValueError):
            t.do_translate("Hello")


class _RecordingTranslator(BaseTranslator):
    """记录输入的最小翻译器：max_input_chars 由测试设置。"""

    name = "recording"

    def __init__(self, max_chars: int = 0, ignore_cache: bool = True):
        self.max_input_chars = max_chars
        super().__init__("en", "zh", None, ignore_cache)
        self.inputs: list[str] = []

    def do_translate(self, text):
        self.inputs.append(text)
        return text.upper()


class _FailingTranslator(BaseTranslator):
    name = "failing"

    def __init__(self):
        super().__init__("en", "zh", None, True)

    def do_translate(self, text):
        raise RuntimeError("boom")


class TestTransportAndMetrics(unittest.TestCase):
    """统一重试分类、输入上限切分、引擎指标。"""

    def test_long_input_is_split_not_truncated(self):
        t = _RecordingTranslator(max_chars=10)
        text = "abcdefghij klmnopqrst uvwxyz"
        out = t.translate(text)
        self.assertTrue(all(len(s) <= 10 for s in t.inputs), t.inputs)
        self.assertEqual(len(t.inputs), 3, t.inputs)
        # 所有内容都在（大写后按空格拼接），没有截断
        self.assertEqual(out, "ABCDEFGHIJ KLMNOPQRST UVWXYZ")

    def test_short_input_goes_through_untouched(self):
        t = _RecordingTranslator(max_chars=100)
        self.assertEqual(t.translate("hello"), "HELLO")
        self.assertEqual(t.inputs, ["hello"])

    def test_transient_error_classification(self):
        from pdf2zh.translator import TranslationRateLimitError, _is_transient_error

        self.assertTrue(_is_transient_error(requests.Timeout()))
        self.assertTrue(_is_transient_error(requests.ConnectionError()))
        self.assertTrue(
            _is_transient_error(requests.HTTPError(response=_FakeResponse(status=429)))
        )
        self.assertTrue(
            _is_transient_error(requests.HTTPError(response=_FakeResponse(status=503)))
        )
        self.assertFalse(
            _is_transient_error(requests.HTTPError(response=_FakeResponse(status=400)))
        )
        self.assertFalse(_is_transient_error(TranslationRateLimitError("blocked")))
        self.assertFalse(_is_transient_error(ValueError("bad")))

    def test_retry_after_header_is_honored(self):
        from pdf2zh.translator import _retry_after_seconds

        err = requests.HTTPError(response=_FakeResponse(headers={"Retry-After": "7"}))
        self.assertEqual(_retry_after_seconds(err), 7.0)
        self.assertIsNone(_retry_after_seconds(requests.Timeout()))
        bad = requests.HTTPError(response=_FakeResponse(headers={"Retry-After": "x"}))
        self.assertIsNone(_retry_after_seconds(bad))

    def test_provider_retry_retries_transient_only(self):
        from pdf2zh.translator import _provider_retry

        calls = []

        @_provider_retry(attempts=3)
        def flaky():
            calls.append(1)
            if len(calls) < 3:
                raise requests.ConnectionError("reset")
            return "ok"

        with _frozen_backoff(flaky):
            self.assertEqual(flaky(), "ok")
        self.assertEqual(len(calls), 3)

        permanent_calls = []

        @_provider_retry(attempts=3)
        def permanent():
            permanent_calls.append(1)
            raise ValueError("bad")

        with self.assertRaises(ValueError):
            permanent()
        self.assertEqual(len(permanent_calls), 1, "非瞬时错误不得重试")

    def test_engine_metrics_record_requests_and_errors(self):
        from pdf2zh.translator import engine_metrics_snapshot

        _RecordingTranslator(max_chars=0).translate("hello")
        ok = engine_metrics_snapshot()["recording"]
        self.assertEqual(ok["requests"], 1)
        self.assertEqual(ok["ok"], 1)
        self.assertGreaterEqual(ok["avg_latency_s"], 0.0)

        with self.assertRaises(RuntimeError):
            _FailingTranslator().translate("hello")
        bad = engine_metrics_snapshot()["failing"]
        self.assertEqual(bad["errors"], 1)
        self.assertIn("boom", bad["last_error"])


class TestNativeBatch(unittest.TestCase):
    """原生批量接口：默认逐条，DeepL/Azure 一次请求多段。"""

    def _make(self, cls, **kwargs):
        from pdf2zh import translator as tr

        with (
            mock.patch.object(
                ConfigManager, "get_translator_by_name", return_value=None
            ),
            mock.patch.object(ConfigManager, "set_translator_by_name"),
        ):
            return getattr(tr, cls)(**kwargs)

    def test_default_translate_batch_loops_translate(self):
        t = _RecordingTranslator(max_chars=0)
        self.assertEqual(t.translate_batch(["a", "b"]), ["A", "B"])
        self.assertEqual(t.inputs, ["a", "b"])

    def test_deepl_uses_one_native_request(self):
        from types import SimpleNamespace

        t = self._make(
            "DeepLTranslator",
            lang_in="en",
            lang_out="zh",
            model=None,
            envs={"DEEPL_AUTH_KEY": "k"},
        )
        t.client = mock.Mock()
        t.client.translate_text.return_value = [
            SimpleNamespace(text="一"),
            SimpleNamespace(text="二"),
        ]

        self.assertEqual(t.translate_batch(["a", "b"]), ["一", "二"])
        self.assertEqual(t.client.translate_text.call_count, 1)
        args, kwargs = t.client.translate_text.call_args
        self.assertEqual(args[0], ["a", "b"])
        self.assertEqual(kwargs["target_lang"], "zh-Hans")

    def test_azure_uses_one_native_request(self):
        from types import SimpleNamespace

        t = self._make(
            "AzureTranslator",
            lang_in="en",
            lang_out="zh",
            model=None,
            envs={"AZURE_API_KEY": "k"},
        )
        t.client = mock.Mock()
        t.client.translate.return_value = [
            SimpleNamespace(translations=[SimpleNamespace(text="一")]),
            SimpleNamespace(translations=[SimpleNamespace(text="二")]),
        ]

        self.assertEqual(t.translate_batch(["a", "b"]), ["一", "二"])
        self.assertEqual(t.client.translate.call_count, 1)
        args, kwargs = t.client.translate.call_args
        self.assertEqual(kwargs["body"], ["a", "b"])

    def test_youdao_uses_one_multi_q_request(self):
        t = self._make(
            "YoudaoTranslator",
            lang_in="en",
            lang_out="zh",
            model=None,
            envs={"YOUDAO_APP_KEY": "k", "YOUDAO_APP_SECRET": "s"},
        )
        fake = mock.Mock()
        fake.proxies = {}
        response = mock.Mock()
        response.raise_for_status = mock.Mock()
        response.json.return_value = {
            "errorCode": "0",
            "translation": ["一", "二"],
        }
        fake.post.return_value = response
        t._session_local.session = fake

        self.assertEqual(
            t.translate_batch(["native-youdao-a", "native-youdao-b"]), ["一", "二"]
        )
        self.assertEqual(fake.post.call_count, 1)
        payload = fake.post.call_args.kwargs["data"]
        self.assertEqual(payload["q"], ["native-youdao-a", "native-youdao-b"])

    def test_tencent_uses_native_batch_when_sdk_supports_it(self):
        from types import SimpleNamespace

        from pdf2zh import translator as tr

        if not tr._tmt_batch_available:
            self.skipTest("tencent TextTranslateBatch unavailable in this SDK")
        t = self._make(
            "TencentTranslator",
            lang_in="en",
            lang_out="zh",
            model=None,
            envs={
                "TENCENTCLOUD_SECRET_ID": "id",
                "TENCENTCLOUD_SECRET_KEY": "key",
            },
        )
        t.client = mock.Mock()
        t.client.TextTranslateBatch.return_value = SimpleNamespace(
            TargetTextList=["一", "二"]
        )

        self.assertEqual(
            t.translate_batch(["native-tencent-a", "native-tencent-b"]), ["一", "二"]
        )
        self.assertEqual(t.client.TextTranslateBatch.call_count, 1)


if __name__ == "__main__":
    unittest.main()
