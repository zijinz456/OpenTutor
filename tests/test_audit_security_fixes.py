"""Regressions for audit items 2, 3, 17, 20, 21, 24, 25, and 26."""

import asyncio
import os
import socket
import sys
import uuid
import zipfile
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from config import settings
from libs.exceptions import PermissionDeniedError, ValidationError

_ENV_KEYS = (
    "LLM_PROVIDER",
    "LLM_MODEL",
    "LLM_REQUIRED",
    "OPENAI_API_KEY",
    "ANTHROPIC_API_KEY",
    "DEEPSEEK_API_KEY",
    "OPENROUTER_API_KEY",
    "GEMINI_API_KEY",
    "GROQ_API_KEY",
    "OLLAMA_BASE_URL",
    "VLLM_BASE_URL",
    "LMSTUDIO_BASE_URL",
)


@pytest.fixture(autouse=True)
def restore_runtime_settings(monkeypatch):
    """Runtime-config writes must not leak fake keys into later test modules."""
    for name in type(settings).model_fields:
        monkeypatch.setattr(settings, name, getattr(settings, name))
    for key in _ENV_KEYS:
        if key in os.environ:
            monkeypatch.setenv(key, os.environ[key])
        else:
            monkeypatch.delenv(key, raising=False)


def _public_dns(address="8.8.8.8"):
    async def dns(host, port, **kwargs):
        return [
            (
                socket.AF_INET,
                socket.SOCK_STREAM,
                socket.IPPROTO_TCP,
                "",
                (address, port or 443),
            )
        ]

    return dns


def _mock_transport(handler):
    return lambda **kwargs: httpx.MockTransport(handler)


@pytest.fixture
def env_file(monkeypatch, tmp_path):
    path = tmp_path / ".env"
    path.write_text("", encoding="utf-8")
    monkeypatch.setattr("services.llm.local_config._env_path", lambda: path)
    return path


def test_llm_runtime_config_quotes_values_and_hides_key_material(env_file, monkeypatch):
    from dotenv import dotenv_values

    from services.llm.local_config import (
        get_llm_runtime_config,
        update_llm_runtime_config,
    )

    monkeypatch.setattr(settings, "deployment_mode", "single_user")
    config = update_llm_runtime_config(
        {"provider": "openai", "provider_keys": {"openai": "sk-o'brien\\secret"}}
    )
    status = next(item for item in config["providers"] if item["provider"] == "openai")
    assert status["masked_key"] == "********"
    assert "brien" not in status["masked_key"]
    stored = dotenv_values(env_file)["OPENAI_API_KEY"]
    assert stored == "sk-o'brien\\secret"
    assert "OPENAI_API_KEY='sk-o" in env_file.read_text(encoding="utf-8")
    again = get_llm_runtime_config()
    assert (
        next(item for item in again["providers"] if item["provider"] == "openai")[
            "masked_key"
        ]
        == "********"
    )


def test_llm_runtime_config_rejects_newlines_and_multi_user(env_file, monkeypatch):
    from services.llm.local_config import (
        get_llm_runtime_config,
        update_llm_runtime_config,
    )

    monkeypatch.setattr(settings, "deployment_mode", "single_user")
    with pytest.raises(ValidationError):
        update_llm_runtime_config({"provider_keys": {"openai": "sk-good\nEVIL=1"}})
    with pytest.raises(ValidationError):
        update_llm_runtime_config(
            {"provider": "ollama", "base_url": "http://127.0.0.1:11434\r\nEVIL=1"}
        )
    assert "EVIL" not in env_file.read_text(encoding="utf-8")

    monkeypatch.setattr(settings, "deployment_mode", "multi_user")
    with pytest.raises(PermissionDeniedError):
        get_llm_runtime_config()
    with pytest.raises(PermissionDeniedError):
        update_llm_runtime_config({"provider": "openai"})


@pytest.mark.asyncio
async def test_fetch_public_text_checks_every_hop_and_pins_dns(monkeypatch):
    from libs.url_validation import fetch_public_text

    calls = []

    async def network(request):
        assert request.url.host == "8.8.8.8"
        assert request.headers["host"] == "public.example"
        assert request.extensions["sni_hostname"] == "public.example"
        calls.append(str(request.url.copy_with(host="public.example")))
        return httpx.Response(302, headers={"location": "http://127.0.0.1/secret"})

    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", _public_dns())
    monkeypatch.setattr(httpx, "AsyncHTTPTransport", _mock_transport(network))
    with pytest.raises(ValidationError, match="Internal"):
        await fetch_public_text("https://public.example/start")
    assert calls == ["https://public.example/start"]


@pytest.mark.asyncio
async def test_fetch_public_text_rejects_dns_rebinding(monkeypatch):
    from libs.url_validation import fetch_public_text

    resolutions = []

    async def dns(host, port, **kwargs):
        resolutions.append(host)
        address = "8.8.8.8" if len(resolutions) == 1 else "127.0.0.1"
        return [
            (
                socket.AF_INET,
                socket.SOCK_STREAM,
                socket.IPPROTO_TCP,
                "",
                (address, port or 443),
            )
        ]

    async def network(request):
        pytest.fail(f"connected to {request.url.host}")

    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", dns)
    monkeypatch.setattr(httpx, "AsyncHTTPTransport", _mock_transport(network))
    with pytest.raises(httpx.ConnectError, match="Non-public"):
        await fetch_public_text("https://public.example/rebind")
    assert resolutions[0] == "public.example"
    assert len(resolutions) >= 2


@pytest.mark.asyncio
async def test_fetch_public_text_ignores_env_proxy(monkeypatch):
    from libs import url_validation

    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:9")
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:9")
    seen = []
    real = httpx.AsyncClient

    class Spy(real):
        def __init__(self, *args, **kwargs):
            seen.append(kwargs)
            super().__init__(*args, **kwargs)

    async def network(request):
        return httpx.Response(200, text="lesson " * 20)

    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", _public_dns())
    monkeypatch.setattr(httpx, "AsyncHTTPTransport", _mock_transport(network))
    monkeypatch.setattr(url_validation.httpx, "AsyncClient", Spy)
    status, text = await url_validation.fetch_public_text("https://public.example/page")
    assert status == 200
    assert "lesson" in text
    assert seen[0]["trust_env"] is False
    assert seen[0]["follow_redirects"] is False


@pytest.mark.asyncio
async def test_fetch_public_text_keeps_path_query_and_port(monkeypatch):
    from libs.url_validation import fetch_public_text

    seen = {}

    async def network(request):
        seen["url"] = str(request.url)
        seen["host"] = request.headers["host"]
        seen["sni"] = request.extensions["sni_hostname"]
        return httpx.Response(200, text="ok")

    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", _public_dns())
    monkeypatch.setattr(httpx, "AsyncHTTPTransport", _mock_transport(network))
    status, text = await fetch_public_text("https://public.example:8443/a/b?q=1&x=2")
    assert status == 200
    assert text == "ok"
    assert seen["url"] == "https://8.8.8.8:8443/a/b?q=1&x=2"
    assert seen["host"] == "public.example:8443"
    assert seen["sni"] == "public.example"


@pytest.mark.asyncio
async def test_crawl4ai_and_trafilatura_parse_prefetched_html(monkeypatch):
    from services.ingestion import document_loader_extractors as extractors

    captured = {}

    class Crawler:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def arun(self, url, config=None):
            captured["url"] = url
            return SimpleNamespace(
                success=True,
                markdown="word " * 40,
                metadata={"title": "Lesson"},
            )

    monkeypatch.setitem(
        sys.modules,
        "crawl4ai",
        SimpleNamespace(
            AsyncWebCrawler=lambda: Crawler(), CrawlerRunConfig=lambda **kwargs: None
        ),
    )
    monkeypatch.setattr(extractors, "_build_crawl4ai_config", lambda query: None)
    monkeypatch.setattr(
        extractors,
        "_fetch_public_html",
        AsyncMock(
            return_value="<html><title>Lesson</title><body>"
            + ("word " * 40)
            + "</body></html>"
        ),
    )
    title, text = await extractors._try_crawl4ai_url("https://public.example/lesson")
    assert title == "Lesson"
    assert captured["url"].startswith("raw:")
    assert "public.example" not in captured["url"]
    assert "word" in text

    monkeypatch.setitem(
        sys.modules,
        "trafilatura",
        SimpleNamespace(
            extract=lambda downloaded, **kwargs: "parsed " * 30,
            extract_metadata=lambda downloaded: SimpleNamespace(title="Parsed"),
        ),
    )
    parsed = await extractors._try_trafilatura_url("https://public.example/lesson")
    assert parsed[0] == "Parsed"
    assert "parsed" in parsed[1]


def test_canvas_keepalive_scopes_cookies_and_rejects_foreign_check_url():
    from services.scheduler.engine_jobs_maintenance import (
        canvas_keepalive_cookies,
        canvas_keepalive_target,
    )

    assert (
        canvas_keepalive_target("canvas.example.edu", "https://evil.test/steal") is None
    )
    assert (
        canvas_keepalive_target(
            "canvas.example.edu",
            "https://canvas.example.edu.evil.test/api/v1/users/self",
        )
        is None
    )
    assert (
        canvas_keepalive_target(
            "canvas.example.edu", "https://canvas.example.edu/courses/1"
        )
        == "https://canvas.example.edu/courses/1/api/v1/users/self"
    )

    jar = canvas_keepalive_cookies(
        [
            {
                "name": "session",
                "value": "secret",
                "domain": ".canvas.example.edu",
                "path": "/",
            },
            {"name": "other", "value": "nope", "domain": "evil.test", "path": "/"},
            {"name": "loose", "value": "domainless"},
        ],
        "canvas.example.edu",
    )
    names = [cookie.name for cookie in jar.jar]
    assert names == ["session"]


@pytest.mark.asyncio
async def test_canvas_keepalive_does_not_follow_redirects_or_send_foreign_cookies(
    monkeypatch, tmp_path
):
    from services.scheduler import engine_jobs_maintenance as jobs

    captured = {}

    class Response:
        status_code = 302
        is_redirect = True
        headers = {"location": "https://evil.test/login"}
        cookies = httpx.Cookies()

    class Client:
        def __init__(self, **kwargs):
            captured["kwargs"] = kwargs

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def get(self, url):
            captured["url"] = url
            return Response()

    session = SimpleNamespace(
        domain="canvas.example.edu",
        check_url="https://canvas.example.edu/courses/1",
        session_name="school",
        is_valid=True,
        last_validated_at=None,
    )
    state_path = tmp_path / "school_state.json"
    state_path.write_text("{}", encoding="utf-8")

    class Result:
        def scalars(self):
            return self

        def all(self):
            return [session]

    class DB:
        def __init__(self):
            self.committed = False

        async def execute(self, *args, **kwargs):
            return Result()

        async def commit(self):
            self.committed = True

    db = DB()

    class SessionCM:
        async def __aenter__(self):
            return db

        async def __aexit__(self, *args):
            return False

    monkeypatch.setattr(jobs, "async_session", lambda: SessionCM())
    monkeypatch.setattr(
        "services.browser.session_manager.SessionManager.state_file",
        staticmethod(lambda name: state_path),
    )
    monkeypatch.setattr(
        "services.browser.session_manager.SessionManager._load_state_json",
        staticmethod(
            lambda path: {
                "cookies": [
                    {
                        "name": "session",
                        "value": "secret",
                        "domain": ".canvas.example.edu",
                        "path": "/",
                    },
                    {
                        "name": "other",
                        "value": "nope",
                        "domain": "evil.test",
                        "path": "/",
                    },
                ]
            }
        ),
    )

    # httpx is imported inside the job, so patch the module attribute it binds.
    import httpx as httpx_mod

    monkeypatch.setattr(httpx_mod, "AsyncClient", Client)
    await jobs.canvas_session_keepalive_job()

    assert captured["url"] == "https://canvas.example.edu/courses/1/api/v1/users/self"
    assert captured["kwargs"]["follow_redirects"] is False
    assert captured["kwargs"]["trust_env"] is False
    sent = [cookie.name for cookie in captured["kwargs"]["cookies"].jar]
    assert sent == ["session"]
    assert session.is_valid is False
    assert db.committed is True


@pytest.mark.asyncio
async def test_ollama_models_ignore_client_url_outside_single_user_and_pin_transport(
    monkeypatch,
):
    from services.llm.local_config import get_ollama_models

    seen = []

    async def network(request):
        seen.append(request.url.host)
        return httpx.Response(
            200, json={"models": [{"name": "llama3", "size": 1, "modified_at": ""}]}
        )

    monkeypatch.setattr(httpx, "AsyncHTTPTransport", _mock_transport(network))
    monkeypatch.setattr(settings, "deployment_mode", "multi_user")
    monkeypatch.setattr(settings, "ollama_base_url", "http://10.1.2.3:11434")
    models = await get_ollama_models("http://169.254.169.254/latest")
    assert models[0]["name"] == "llama3"
    assert seen == ["10.1.2.3"]

    monkeypatch.setattr(settings, "deployment_mode", "single_user")

    async def dns(host, port, **kwargs):
        assert host == "example.com"
        return [
            (
                socket.AF_INET,
                socket.SOCK_STREAM,
                socket.IPPROTO_TCP,
                "",
                ("127.0.0.1", port or 80),
            )
        ]

    async def forbidden(request):
        pytest.fail(f"connected to {request.url.host}")

    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", dns)
    monkeypatch.setattr(httpx, "AsyncHTTPTransport", _mock_transport(forbidden))
    with pytest.raises(httpx.ConnectError, match="Non-public"):
        await get_ollama_models("https://example.com")

    async def redirect(request):
        return httpx.Response(302, headers={"location": "http://127.0.0.1/secret"})

    monkeypatch.setattr(httpx, "AsyncHTTPTransport", _mock_transport(redirect))
    with pytest.raises(ValueError, match="redirect"):
        await get_ollama_models("http://127.0.0.1:11434")


def test_office_archives_reject_zip_bombs_and_still_read_small_files(
    tmp_path, monkeypatch
):
    from services.ingestion import document_loader_formats as formats

    safe = tmp_path / "notes.docx"
    with zipfile.ZipFile(safe, "w") as archive:
        archive.writestr("word/document.xml", "<p>Hello lecture</p>")
    formats.assert_office_archive_safe(str(safe))

    try:
        from docx import Document
    except ImportError:
        pass
    else:
        real = tmp_path / "lecture.docx"
        document = Document()
        document.add_paragraph("Hello lecture")
        document.save(real)
        title, text = formats._extract_docx_fallback(str(real))
        assert title == "lecture"
        assert "Hello lecture" in text

    bomb = tmp_path / "bomb.docx"
    with zipfile.ZipFile(bomb, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("word/document.xml", "A" * 200_000)
    with pytest.raises(ValueError, match="ratio"):
        formats.assert_office_archive_safe(str(bomb))
    assert formats._extract_docx_fallback(str(bomb)) == ("bomb", "")

    many = tmp_path / "many.docx"
    with zipfile.ZipFile(many, "w") as archive:
        for index in range(4):
            archive.writestr(f"word/{index}.xml", "x")
    monkeypatch.setattr(formats, "MAX_OFFICE_ZIP_ENTRIES", 3)
    with pytest.raises(ValueError, match="too many"):
        formats.assert_office_archive_safe(str(many))

    huge = tmp_path / "huge.docx"
    with zipfile.ZipFile(huge, "w", compression=zipfile.ZIP_STORED) as archive:
        archive.writestr("word/document.xml", "B" * 4096)
    monkeypatch.setattr(formats, "MAX_OFFICE_UNCOMPRESSED_BYTES", 1024)
    with pytest.raises(ValueError, match="uncompressed"):
        formats.assert_office_archive_safe(str(huge))


@pytest.mark.asyncio
async def test_save_preference_upserts_one_row_for_null_course_and_scene(tmp_path):
    import models  # noqa: F401
    from database import Base
    from models.preference import UserPreference
    from models.user import User
    from services.preference.engine import save_preference

    engine = create_async_engine(
        f"sqlite+aiosqlite:///{tmp_path / 'prefs.db'}",
        connect_args={"timeout": 5},
    )
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    Session = async_sessionmaker(engine, expire_on_commit=False)
    async with Session() as db:
        user = User(name="Learner", is_active=True)
        db.add(user)
        await db.commit()
        await db.refresh(user)
        first = await save_preference(db, user.id, "language", "en", scope="global")
        await db.commit()
        second = await save_preference(db, user.id, "language", "zh", scope="global")
        await db.commit()
        count = await db.scalar(sa.select(sa.func.count()).select_from(UserPreference))
        assert first.id == second.id
        assert second.value == "zh"
        assert count == 1

        async def write(value):
            async with Session() as other:
                await save_preference(
                    other, user.id, "detail_level", value, scope="global"
                )
                await other.commit()

        await asyncio.gather(write("concise"), write("detailed"))
        db.expire_all()
        stored = (
            (
                await db.execute(
                    sa.select(UserPreference).where(
                        UserPreference.dimension == "detail_level"
                    )
                )
            )
            .scalars()
            .all()
        )
        assert len(stored) == 1
        assert stored[0].value in {"concise", "detailed"}
    await engine.dispose()


@pytest.mark.asyncio
async def test_sqlite_upgrade_dedupes_preferences_and_adds_generated_key(tmp_path):
    import models  # noqa: F401
    from database import Base
    from services.sqlite_migrations import upgrade_sqlite

    path = tmp_path / "legacy.db"
    sync = sa.create_engine(f"sqlite:///{path}")
    user_id = str(uuid.uuid4())
    with sync.begin() as connection:
        Base.metadata.create_all(connection)
        connection.execute(
            Base.metadata.tables["users"]
            .insert()
            .values(id=user_id, name="Learner", is_active=True)
        )
        connection.exec_driver_sql("DROP TABLE user_preferences")
        connection.exec_driver_sql(
            "CREATE TABLE user_preferences ("
            "id VARCHAR(36) PRIMARY KEY, user_id VARCHAR(36) NOT NULL, "
            "course_id VARCHAR(36), scope VARCHAR(20), scene_type VARCHAR(50), "
            "dimension VARCHAR(50), value TEXT, source VARCHAR(20), confidence FLOAT, "
            "dismissed_at DATETIME, dismissal_reason TEXT, created_at DATETIME, "
            "updated_at DATETIME)"
        )
        for value, stamp in (("en", "2020-01-01"), ("zh", "2024-01-01")):
            connection.exec_driver_sql(
                "INSERT INTO user_preferences "
                "(id, user_id, scope, dimension, value, source, confidence, "
                "created_at, updated_at) "
                "VALUES (?, ?, 'global', 'language', ?, 'behavior', 0.5, ?, ?)",
                (str(uuid.uuid4()), user_id, value, stamp, stamp),
            )
    sync.dispose()

    engine = create_async_engine(f"sqlite+aiosqlite:///{path}")
    backup = await upgrade_sqlite(engine)
    assert backup
    async with engine.connect() as connection:
        rows = (
            await connection.exec_driver_sql(
                "SELECT value, course_key, scene_key FROM user_preferences"
            )
        ).all()
        assert rows == [("zh", "", "")]
        unique = await connection.run_sync(
            lambda conn: sa.inspect(conn).get_unique_constraints("user_preferences")
        )
        assert any(
            item["name"] == "uq_user_preference_identity"
            and tuple(item["column_names"])
            == ("user_id", "dimension", "scope", "course_key", "scene_key")
            for item in unique
        )
    assert await upgrade_sqlite(engine) is None
    await engine.dispose()


@pytest.mark.asyncio
async def test_litellm_completion_uses_shared_read_timeout(monkeypatch):
    calls = []

    class Usage:
        prompt_tokens = 3
        completion_tokens = 4

    class Response:
        usage = Usage()
        choices = [SimpleNamespace(message=SimpleNamespace(content="OK"))]

    class FakeLiteLLM:
        suppress_debug_info = False

        async def acompletion(self, **kwargs):
            calls.append(kwargs)
            return Response()

    monkeypatch.setitem(sys.modules, "litellm", FakeLiteLLM())
    from services.llm.litellm_client import LiteLLMClient

    client = LiteLLMClient(
        "openai/gpt-4o-mini", api_base="http://llm.example/v1", api_key="secret"
    )
    text, usage = await client.chat("system", "hello")
    assert text == "OK"
    assert usage["input_tokens"] == 3
    timeout = calls[0]["timeout"]
    assert timeout.connect == 10
    assert timeout.read == 120
    assert timeout.write == 30
    assert timeout.pool == 10
    assert calls[0]["api_base"] == "http://llm.example/v1"
    assert calls[0]["api_key"] == "secret"


def test_process_sandbox_blocks_escape_and_runs_lesson_code(tmp_path):
    from services.agent.code_execution import (
        CodeExecutionAgent,
        pop_sandbox_backend_override,
        push_sandbox_backend_override,
    )

    agent = CodeExecutionAgent()
    assert (
        agent._validate_code("print(operator.attrgetter('__class__')(1))")[0] is False
    )
    assert agent._validate_code("print(().__class__.__base__)")[0] is False
    assert (
        agent._validate_code("print((lambda: 0).__getattribute__('__globals__'))")[0]
        is False
    )
    assert agent._validate_code("from operator import attrgetter")[0] is False
    assert agent._validate_code("import math\nprint(math.sqrt(4))")[0] is True
    assert (
        agent._validate_code(
            "class Box:\n"
            "    def add(self, value):\n"
            "        return value + 1\n"
            "print(Box().add(1))"
        )[0]
        is True
    )

    marker = tmp_path / "pwned.txt"
    escape = (
        "cw = [c for c in ().__class__.__base__.__subclasses__() "
        "if c.__name__ == 'catch_warnings'][0]\n"
        "mod = cw()._module\n"
        "os = mod.__builtins__['__import__']('os')\n"
        f"os.system('echo pwned > {marker}')\n"
        "print('done')\n"
    )
    token = push_sandbox_backend_override("process")
    try:
        blocked = agent._execute_safe(escape)
        lesson = agent._execute_safe("import math\nprint(math.sqrt(4))")
        boxed = agent._execute_safe(
            "class Box:\n"
            "    def add(self, value):\n"
            "        return value + 1\n"
            "print(Box().add(1))"
        )
    finally:
        pop_sandbox_backend_override(token)

    assert blocked["success"] is False
    assert marker.exists() is False
    assert lesson["success"] is True
    assert lesson["output"].strip() == "2.0"
    assert boxed["success"] is True
    assert boxed["output"].strip() == "2"
