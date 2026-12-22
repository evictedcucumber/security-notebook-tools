import hashlib
import logging
import logging.config
import os
import re
import stat
import sys
import time
import types
from datetime import UTC, datetime, timedelta

import pytest

from security_notebook_tools import _log
from security_notebook_tools._log import (
    SafeText,
    dependency_call,
    describe_exception,
    describe_timespan,
    fingerprint,
    format_fields,
    log_file_path,
    mask_id,
    mask_name,
    project_root,
    redact,
    redact_exception_text,
)

child = logging.getLogger("security_notebook_tools.test")

LINE = re.compile(
    r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z (INFO|WARNING|ERROR) "
    r"security_notebook_tools\.test: .+$"
)


def test_project_root_git_marker(tmp_path):
    (tmp_path / ".git").mkdir()
    assert project_root(tmp_path) == tmp_path.resolve()


def test_project_root_pyproject_marker(tmp_path):
    (tmp_path / "pyproject.toml").write_text("")
    assert project_root(tmp_path) == tmp_path.resolve()


def test_project_root_nested_finds_parent(tmp_path):
    (tmp_path / ".git").mkdir()
    sub = tmp_path / "a" / "b"
    sub.mkdir(parents=True)
    assert project_root(sub) == tmp_path.resolve()


def test_project_root_falls_back_to_start(tmp_path, monkeypatch):
    sub = tmp_path / "x"
    sub.mkdir()
    monkeypatch.setattr(_log, "_has_marker", lambda directory: False)
    assert project_root(sub) == sub.resolve()


def test_project_root_defaults_to_cwd(tmp_path, monkeypatch):
    (tmp_path / "pyproject.toml").write_text("")
    sub = tmp_path / "nb"
    sub.mkdir()
    monkeypatch.chdir(sub)
    assert project_root() == tmp_path.resolve()


def test_log_file_path_real(tmp_path, monkeypatch):  # the imported name is not conftest's patch
    (tmp_path / ".git").mkdir()
    monkeypatch.chdir(tmp_path)
    assert log_file_path() == tmp_path.resolve() / "notebooks.log"


def test_info_and_above_appended_debug_excluded(_log_file):
    child.debug("hidden")
    child.info("one")
    child.warning("two")
    child.error("three")
    lines = _log_file.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 3
    assert [line.split(" ", 2)[1] for line in lines] == ["INFO", "WARNING", "ERROR"]
    assert "hidden" not in "".join(lines)


def test_appends_without_truncating(_log_file):
    _log_file.write_text("existing\n", encoding="utf-8")
    child.info("new")
    _log.close_log_file()
    child.info("newer")
    lines = _log_file.read_text(encoding="utf-8").splitlines()
    assert lines[0] == "existing"
    assert lines[1].endswith("new")
    assert lines[2].endswith("newer")


def test_format(_log_file):
    child.info("Running %s", "query")
    child.warning("Careful")
    lines = _log_file.read_text(encoding="utf-8").splitlines()
    assert all(LINE.match(line) for line in lines), lines
    assert lines[0].endswith("security_notebook_tools.test: Running query")


def test_exception_traceback_follows(_log_file):
    try:
        raise ValueError("boom")
    except ValueError:
        child.error("failed", exc_info=True)
    text = _log_file.read_text(encoding="utf-8")
    assert "ERROR security_notebook_tools.test: failed\nTraceback" in text
    assert "ValueError: boom" in text


def test_nothing_printed(capsys, _log_file):
    child.info("quiet")
    child.error("still quiet")
    out = capsys.readouterr()
    assert out.out == ""
    assert out.err == ""


def test_no_file_until_logged(_log_file):
    child.debug("not written")
    assert not _log_file.exists()


def test_follows_path_change(tmp_path, monkeypatch):
    first, second = tmp_path / "1.log", tmp_path / "2.log"
    monkeypatch.setattr(_log, "log_file_path", lambda: first)
    child.info("a")
    monkeypatch.setattr(_log, "log_file_path", lambda: second)
    child.info("b")
    assert first.read_text().count("\n") == 1
    assert second.read_text().count("\n") == 1


def test_unwritable_path_is_silent(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(_log, "log_file_path", lambda: tmp_path / "missing" / "n.log")
    with pytest.warns(RuntimeWarning):
        child.info("dropped")
    out = capsys.readouterr()
    assert out.out == out.err == ""


# --- redact -------------------------------------------------------------------------------------

JWT = "eyJhbGciOiJSUzI1NiJ9.eyJzdWIiOiIxMjM0NTYifQ.c2lnbmF0dXJlLWJ5dGVz"
GUID = "1a2b3c4d-5e6f-7a8b-9c0d-112233445566"


@pytest.mark.parametrize(
    ("text", "secret", "expected"),
    [
        (f"token {JWT} rejected", JWT, "token <token> rejected"),
        ("Authorization: Bearer abc.def-123", "abc.def-123", "Authorization: <redacted>"),
        ("{'Authorization': 'Bearer xyz987'}", "xyz987", "'Authorization': <redacted>"),
        ("sent Bearer q1w2e3r4t5y6 to arm", "q1w2e3r4t5y6", "Bearer <redacted> to arm"),
        ("SharedAccessSignature sr=a&sig=b", "sig=b", "SharedAccessSignature <redacted>"),
        (
            "GET https://acct.blob.core.windows.net/c/b?sv=1&sig=ZZZ%2F&se=2 failed",
            "ZZZ",
            "https://acct.blob.core.windows.net/c/b?<redacted> failed",
        ),
        (
            "next https://h.example/p?$skiptoken=SECRET#frag",
            "SECRET",
            "https://h.example/p?<redacted>",
        ),
        ("https://user:hunter2@host.example/x", "hunter2", "https://<redacted>@host.example/x"),
        (
            "management.azure.com/subscriptions/x?api-version=1",
            "api-version",
            "/subscriptions/<name>?<redacted>",
        ),
        ("failed: sig=abc123", "abc123", "sig=<redacted>"),
        ("code=AUTHCODE9", "AUTHCODE9", "code=<redacted>"),
        ("token=tok_123 and access_token=at_456", "tok_123", "token=<redacted>"),
        ("client_secret: s3cr3t!", "s3cr3t", "client_secret: <redacted>"),
        ("password='my pass phrase'", "pass phrase", "password=<redacted>"),
        ("AccountKey=aGVsbG8gd29ybGQ=;EndpointSuffix=x", "aGVsbG8", "AccountKey=<redacted>"),
        ("key=abc", "abc", "key=<redacted>"),
        ("mail bob.smith+x@contoso.co.uk now", "bob.smith", "<email>"),
        ("from 10.20.30.40 port 443", "10.20.30.40", "from <ip> port"),
        ("peer 2001:db8::8a2e:370:7334 up", "2001:db8", "peer <ip> up"),
        ("loopback ::1 and ::ffff:192.168.1.5", "192.168.1.5", "<ip> and <ip>"),
        (f"workspace {GUID} ok", GUID, "workspace 1a2b… ok"),
        (
            f"/subscriptions/{GUID}/resourceGroups/Prod-RG/providers/x",
            "Prod-RG",
            "/resourceGroups/<name>",
        ),
        ('File "/home/alice/proj/x.py", line 1', "alice", "/home/<user>/proj/x.py"),
        ("C:\\Users\\Bob Smith\\x", "Bob", "Users\\<user>"),
        ("C:\\\\Users\\\\carol\\\\x", "carol", "<user>"),
        ("/Users/dave/x", "dave", "/Users/<user>/x"),
        ("key: AbCdEfGh1234AbCdEfGh1234AbCdEfGh1234", "AbCdEfGh1234", "<secret>"),
    ],
)
def test_redact_masks(text, secret, expected):
    out = redact(text)
    assert secret not in out
    assert expected in out
    assert redact(out) == out  # safe to apply twice


@pytest.mark.parametrize(
    "text",
    [
        "Time range: last 1 day, 0:00:00 (default)",
        "2026-10-23T14:02:11.402Z INFO x: started at 14:02:11",
        "elapsed 0:00:01.5 and 12:34:56",
        "Python 3.14.0 and pandas 2.3.1 and version 1.2.3",
        "ordinary words: authorization failed; the code is fine; a token of thanks",
        "error code: BadRequest_SyntaxError (service error code: SyntaxError)",
        "status=403 status_code=403 rows=10 columns=3 kql=hmac:1a2b3c4d5e6f len=812",
        "Result cache miss; running the query on Sentinel",
        "Foo::Bar and std::vector and a :: b",
        "sentinel-ws pages=2 tables=120 SigninLogs",
        "10.0.19045.1234 is a build, 999.1.1.1 is not an address",
    ],
)
def test_redact_leaves_ordinary_text(text):
    assert redact(text) == text


def test_redact_exception_text_strips_quoted_literals_and_shortens():
    exc = ValueError("Failed near 'where Email == \"bob@x.com\"' and \"it's\"; didn't work\nmore")
    out = redact_exception_text(exc)
    assert out == "Failed near '…' and \"…\"; didn't work more"
    long = redact_exception_text("x" * 500, limit=50)
    assert len(long) == 50
    assert long.endswith("…")
    assert redact_exception_text(RuntimeError()) == ""


def test_redact_exception_text_redacts_what_is_left():
    out = redact_exception_text(f"workspace {GUID} for bob@contoso.com via https://h/p?sig=1")
    assert out == "workspace 1a2b… for <email> via https://h/p?<redacted>"


def test_describe_exception():
    assert describe_exception(KeyError("k")) == "KeyError: '…'"
    assert describe_exception(RuntimeError()) == "RuntimeError"


def test_fingerprint_hides_the_text():
    fp = fingerprint("T | where Email == 'bob@x.com'")
    assert re.fullmatch(r"hmac:[0-9a-f]{12} len=\d+", fp)
    assert "bob" not in fp
    assert fingerprint("a") == fingerprint("a") != fingerprint("b")
    assert fingerprint(None) == "<NoneType>"


def test_mask_id():
    assert mask_id(GUID) == "1a2b…"
    assert mask_id("contoso.onmicrosoft.com") == "<id>"
    assert mask_id(None) == "none"


# --- the file formatter ------------------------------------------------------------------------


def test_file_lines_are_redacted(_log_file):
    child.info("Calling %s with token=%s for %s", "arm", "tok-1", "bob@contoso.com")
    child.warning("see https://h.example/p?code=abc from 10.1.2.3")
    text = _log_file.read_text(encoding="utf-8")
    for leaked in ("tok-1", "bob@", "code=abc", "10.1.2.3"):
        assert leaked not in text
    assert "<email>" in text


def test_traceback_is_redacted_and_messages_lose_quoted_text(_log_file):
    try:
        try:
            raise OSError("cause: Bearer abcdef123456 for 'select secret_kql'")
        except OSError as inner:
            raise ValueError(f"outer {GUID} bob@contoso.com password=hunter2") from inner
    except ValueError:
        child.error("failed", exc_info=True)
    text = _log_file.read_text(encoding="utf-8")
    for leaked in ("abcdef123456", "secret_kql", "bob@", "hunter2", GUID):
        assert leaked not in text
    assert "OSError" in text
    assert "ValueError: outer 1a2b… <email> password=<redacted>" in text
    assert "The above exception was the direct cause of the following exception:" in text
    assert "Traceback (most recent call last):" in text
    assert "/home/<user>/" in text or "/home/" not in text


def test_formatter_does_not_change_the_record(_log_file):
    try:
        raise ValueError("secret 'x'")
    except ValueError:
        child.error("failed", exc_info=True)
    handler = _log.file_handler
    record = logging.LogRecord("n", logging.ERROR, "f", 1, "m", None, None)
    assert handler.format(record).endswith("n: m")
    assert record.exc_text is None


def test_cached_exc_text_from_another_handler_is_not_reused(_log_file):
    record = child.makeRecord(
        child.name, logging.ERROR, "f", 1, "boom", (), (ValueError, ValueError("v"), None)
    )
    record.exc_text = "Traceback: password=hunter2 leaked"
    line = _log.file_handler.format(record)
    assert "hunter2" not in line
    assert record.exc_text == "Traceback: password=hunter2 leaked"


# --- the azure loggers --------------------------------------------------------------------------


def test_azure_warnings_and_errors_reach_the_file_but_not_info(_log_file):
    sdk = logging.getLogger("azure.core.pipeline.policies.test")
    old = sdk.level
    sdk.setLevel(logging.DEBUG)
    try:
        sdk.debug("debug chatter")
        sdk.info("info chatter Authorization: Bearer abcdefgh1234")
        sdk.warning("retrying after 10.0.0.1 failed token=abc")
        sdk.error("gave up")
    finally:
        sdk.setLevel(old)
    text = _log_file.read_text(encoding="utf-8")
    assert "chatter" not in text
    assert (
        "WARNING azure.core.pipeline.policies.test: retrying after <ip> failed token=<redacted>"
        in text
    )
    assert "ERROR azure.core.pipeline.policies.test: gave up" in text


def test_other_loggers_are_not_written(_log_file):
    logging.getLogger("somethingelse").warning("not ours")
    assert not _log_file.exists()


def test_handlers_are_not_duplicated(_log_file):
    def ours(name):
        return [h for h in logging.getLogger(name).handlers if getattr(h, "snt_file_handler", 0)]

    names = (_log.PACKAGE_LOGGER, *_log.THIRD_PARTY_LOGGERS)
    assert "azure" in names
    original = _log.file_handler
    try:
        _log._install(original)
        _log._install(original)
        assert all(ours(n) == [original] for n in names)
        replacement = _log._ProjectFileHandler()
        _log._install(replacement)  # what a reload of the module does
        assert all(ours(n) == [replacement] for n in names)
    finally:
        _log._install(original)
    assert all(ours(n) == [original] for n in names)


# --- dependency_call ----------------------------------------------------------------------------


def test_dependency_call_logs_start_success_and_result(caplog):
    caplog.set_level(logging.DEBUG, logger="security_notebook_tools.test")
    with dependency_call(child, "Thing", host="h.example", token=None) as call:
        call["rows"] = 3
    debug, info = caplog.records
    assert (debug.levelno, info.levelno) == (logging.DEBUG, logging.INFO)
    assert debug.getMessage() == "Thing: calling host=h.example"
    assert re.fullmatch(r"Thing: done in \d+\.\d\ds host=h\.example rows=3", info.getMessage())


def test_dependency_call_level_for_success(caplog):
    caplog.set_level(logging.DEBUG, logger="security_notebook_tools.test")
    with dependency_call(child, "Thing", level=logging.DEBUG):
        pass
    assert [r.levelno for r in caplog.records] == [logging.DEBUG, logging.DEBUG]


def test_dependency_call_failure_is_one_warning_with_redacted_text(caplog):
    caplog.set_level(logging.INFO, logger="security_notebook_tools.test")
    boom = OSError("cannot reach 'select secret' at https://h/p?sig=1 from 10.0.0.9")
    with pytest.raises(OSError) as info, dependency_call(child, "Thing", a=1):
        raise boom
    assert info.value is boom
    (record,) = caplog.records
    assert record.levelno == logging.WARNING
    assert record.exc_info is None
    message = record.getMessage()
    assert re.fullmatch(
        r"Thing: failed after \d+\.\d\ds a=1: "
        r"OSError: cannot reach '…' at https://h/p\?<redacted> from <ip>",
        message,
    )


def test_dependency_call_nested_failure_is_reported_once(caplog):
    caplog.set_level(logging.DEBUG, logger="security_notebook_tools.test")
    boom = RuntimeError("x")
    for _ in range(2):  # the same instance twice: each failure is reported on its own
        with (
            pytest.raises(RuntimeError),
            dependency_call(child, "outer"),
            dependency_call(child, "inner"),
        ):
            raise boom
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert [r.getMessage().split(":")[0] for r in warnings] == ["inner", "inner"]


def test_dependency_call_interrupt_is_logged_and_propagates(caplog):
    caplog.set_level(logging.INFO, logger="security_notebook_tools.test")
    with pytest.raises(KeyboardInterrupt), dependency_call(child, "Thing"):
        raise KeyboardInterrupt
    assert caplog.records[0].levelno == logging.WARNING


# --- redact: more patterns, quoting, limits, values, files ----------------------------------------


@pytest.mark.parametrize(
    ("text", "secret"),
    [
        ('{"accessToken":"abc123"}', "abc123"),
        ("clientSecret=abc", "=abc"),
        ("DbPassword=hunter2", "hunter2"),
        ("secretKey=abc", "=abc"),
        ("refreshToken=x1y2", "x1y2"),
        ("MY_API_KEY: s3cr3t", "s3cr3t"),
        ('{"key":"AbC"}', "AbC"),
        ("{'code': 'ABC'}", "ABC"),
        ("Cookie: session=abcd; other=zz", "abcd"),
        ("Set-Cookie: sid=q9; Path=/", "q9"),
        ("Ocp-Apim-Subscription-Key: k3y", "k3y"),
        ("x-functions-key: k4y", "k4y"),
        ("Authorization: Foo a=b, c=d", "c=d"),
        ("range 10.0.0.1-10.0.0.9 end", "10.0.0.9"),
        ("host-10.0.0.1 up", "10.0.0.1"),
        ("access_token%3Dabc123 next", "abc123"),
        ("/workspaces/contoso-prod/tables", "contoso-prod"),
        ("/subscriptions/mysub/resourceGroups/myrg/x", "myrg"),
    ],
)
def test_redact_more_shapes(text, secret):
    out = redact(text)
    assert secret not in out, out
    assert redact(out) == out


def test_redact_keeps_weak_keys_out_of_prose():
    for text in ("the key: to success", "error code: 12", "status_code=403", "keys=3 monkeys"):
        assert redact(text) == text


@pytest.mark.parametrize(
    ("text", "gone"),
    [
        ("bad b'alice-prod-db'", "alice"),
        ("near h'hunter2'", "hunter2"),
        ("'user's name'", "user"),
        ("ran `select secret` today", "secret"),
        ("unbalanced 'tail with secrets and more", "secrets"),
        ('r"C:\\path\\x" and @"verbatim"', "verbatim"),
    ],
)
def test_quoted_literals_are_stripped_in_all_forms(text, gone):
    out = redact_exception_text(text)
    assert gone not in out
    assert "…" in out


def test_apostrophes_in_words_are_kept():
    assert redact_exception_text("it doesn't work, Bob's data") == "it doesn't work, Bob's data"


def test_redact_is_bounded_on_adversarial_input():
    texts = ("a-" * 100_000, "password=" * 25_000, "'" * 200_000, "a." * 100_000, "x" * 200_000)
    start = time.perf_counter()
    for text in texts:
        assert len(redact(text)) <= _log._MAX_INPUT + 1
        assert len(redact_exception_text(text, 10_000)) <= _log._MAX_INPUT + 1
    assert time.perf_counter() - start < 5  # a backtracking regex would take minutes


def test_message_line_breaks_cannot_forge_records(_log_file):
    child.info("first\nsecond 2026-10-23T00:00:00.000Z ERROR fake: boom\r\nthird")
    lines = _log_file.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    assert "first\\nsecond" in lines[0]


def test_handler_filter_calls_the_base_filter(_log_file):
    class Veto(logging.Filter):
        def filter(self, record):
            return False

    veto = Veto()
    _log.file_handler.addFilter(veto)
    try:
        child.info("dropped")
    finally:
        _log.file_handler.removeFilter(veto)
    assert not _log_file.exists()


class Frame:
    def __repr__(self):
        return "secret contents"


def test_format_fields_writes_only_plain_values():
    class Boom:
        def __str__(self):
            raise RuntimeError("no")

    out = format_fields(
        {
            "a": 1,
            "b": 2.5,
            "c": True,
            "d": None,
            "e": timedelta(days=1),
            "f": datetime(2026, 1, 2, tzinfo=UTC),
            "g": "ok-name_1.x",
            "h": "has space\nnewline",
            "i": SafeText("masked value"),
            "j": ["a", "b c", 1],
            "k": list(range(30)),
            "l": {"x": 1},
            "m": Boom(),
            "n": Frame(),
        }
    )
    assert out.startswith(" a=1 b=2.5 c=True e=1 day, 0:00:00 f=2026-01-02T00:00:00+00:00")
    assert " g=ok-name_1.x h=<str> i=masked value " in out
    assert "j=['a', <str>, 1]" in out
    assert out.count("…") == 1 and " k=[0, 1," in out
    assert "l=<dict> m=<Boom> n=<Frame>" in out
    assert "\n" not in out and " d=" not in out


def test_describe_timespan_never_logs_values():
    start = datetime(2026, 1, 1, tzinfo=UTC)
    assert describe_timespan(None) == "none"
    assert describe_timespan(timedelta(days=2)) == "2 days, 0:00:00"
    assert describe_timespan((start, timedelta(hours=1))) == "(2026-01-01T00:00:00+00:00, 1:00:00)"
    assert describe_timespan(("bob@contoso.com", 1)) == "(<str>, 1)"
    assert describe_timespan({"secret": 1}) == "<dict>"
    assert describe_timespan(Frame()) == "<Frame>"


def test_mask_name():
    assert mask_name("contoso-prod") == "co…(len 12)"
    assert mask_name(None) == "none"
    assert mask_name("\n=") == "??…(len 2)"


def test_fingerprint_is_keyed_per_process():
    text = "T | take 1"
    assert hashlib.sha256(text.encode()).hexdigest()[:12] not in fingerprint(text)
    assert fingerprint(text).startswith("hmac:")


def _umask():
    mask = os.umask(0)
    os.umask(mask)
    return mask


def test_log_file_is_created_private_and_refuses_foreign_files(tmp_path):
    path = tmp_path / "n.log"
    stream = _log._open_log(path)
    stream.close()
    if os.name == "posix":
        assert stat.S_IMODE(path.stat().st_mode) == 0o600 & ~_umask()
    target = tmp_path / "real.log"
    target.write_text("")
    if hasattr(os, "symlink") and os.name == "posix":
        link = tmp_path / "link.log"
        link.symlink_to(target)
        with pytest.raises(OSError):
            _log._open_log(link)
        hard = tmp_path / "hard.log"
        os.link(target, hard)
        with pytest.raises(OSError):
            _log._open_log(hard)
    with pytest.raises(OSError):
        _log._open_log(tmp_path)  # a directory


def test_handler_drops_records_for_a_symlinked_log(tmp_path, monkeypatch):
    if os.name != "posix":
        pytest.skip("symlinks")
    target = tmp_path / "victim.txt"
    target.write_text("keep\n")
    link = tmp_path / "notebooks.log"
    link.symlink_to(target)
    monkeypatch.setattr(_log, "log_file_path", lambda: link)
    with pytest.warns(RuntimeWarning):
        child.info("must not be written")
    assert target.read_text() == "keep\n"


def test_project_root_stops_at_home(tmp_path, monkeypatch):
    home = tmp_path / "home" / "me"
    work = home / "notes" / "deep"
    work.mkdir(parents=True)
    (tmp_path / "home" / ".git").mkdir()  # above home: must not be found
    monkeypatch.setattr(_log, "_home", lambda: home.resolve())
    assert project_root(work) == work.resolve()
    (home / "pyproject.toml").write_text("")
    assert project_root(work) == home.resolve()  # home itself is checked


def test_project_root_is_cached_per_working_directory(tmp_path, monkeypatch):
    (tmp_path / ".git").mkdir()
    sub = tmp_path / "a"
    sub.mkdir()
    monkeypatch.chdir(sub)
    first = project_root()
    calls = []
    monkeypatch.setattr(_log, "_has_marker", lambda directory: calls.append(directory) or False)
    assert project_root() == first
    assert not calls


class _Shell:
    def __init__(self, user_ns):
        self.user_ns = user_ns


@pytest.fixture
def shell(monkeypatch):
    """A fake running IPython shell whose namespace the test fills in."""
    user_ns: dict[str, object] = {}
    module = types.SimpleNamespace(get_ipython=lambda: _Shell(user_ns))
    monkeypatch.setitem(sys.modules, "IPython", module)
    return user_ns


def test_notebook_name_unknown_outside_a_notebook(_log_file):
    assert _log.notebook_name() is None
    child.info("plain")
    assert _log_file.read_text().split(" ", 2)[2] == "security_notebook_tools.test: plain\n"


def test_notebook_name_from_vscode(shell, _log_file):
    shell["__vsc_ipynb_file__"] = "/home/alice/hunts/Hunt 2026.ipynb"
    assert _log.notebook_name() == "Hunt 2026.ipynb"
    child.info("hello")
    line = _log_file.read_text()
    assert " INFO security_notebook_tools.test [Hunt 2026.ipynb]: hello" in line
    assert "alice" not in line


def test_notebook_name_from_session_then_env(shell, monkeypatch):
    monkeypatch.setenv("JPY_SESSION_NAME", "C:\\work\\env.ipynb")
    assert _log.notebook_name() == "env.ipynb"
    shell["__session__"] = "notebooks/session.ipynb"
    assert _log.notebook_name() == "session.ipynb"
    shell["__vsc_ipynb_file__"] = "vsc.ipynb"
    assert _log.notebook_name() == "vsc.ipynb"


def test_notebook_name_is_sanitised(shell):
    shell["__vsc_ipynb_file__"] = "/x/a]b\n[c: d.ipynb"
    assert _log.notebook_name() == "a?b??c? d.ipynb"
    shell["__vsc_ipynb_file__"] = "n" * 100
    name = _log.notebook_name()
    assert name is not None and len(name) == 64 and name.endswith("…")


@pytest.mark.parametrize("value", [None, 42, "", "  ", "/dir/"])
def test_notebook_name_ignores_unusable_values(shell, value):
    shell["__vsc_ipynb_file__"] = value
    assert _log.notebook_name() is None


def test_notebook_name_never_raises(monkeypatch):
    def boom():
        raise RuntimeError("no shell")

    module = types.SimpleNamespace(get_ipython=boom)
    monkeypatch.setitem(sys.modules, "IPython", module)
    assert _log.notebook_name() is None


def test_cell_output_shows_the_notebook_too(shell, capsys):
    shell["__vsc_ipynb_file__"] = "cell.ipynb"
    with _log.debug_scope(True):
        child.debug("detail")
    assert "DEBUG security_notebook_tools.test [cell.ipynb]: detail" in capsys.readouterr().out


def test_open_log_tightens_a_loose_existing_file(tmp_path):
    if os.name != "posix":
        pytest.skip("posix modes")
    path = tmp_path / "loose.log"
    path.write_text("old\n")
    path.chmod(0o644)
    _log._open_log(path).close()
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert path.read_text() == "old\n"


def test_file_output_escapes_control_and_bidi_characters(tmp_path, monkeypatch):
    path = tmp_path / "ctl.log"
    monkeypatch.setattr(_log, "log_file_path", lambda: path)
    child.info("esc \x1b]0;pwn\x07 c1 \x9b31m del \x7f bidi ‮ ⁦ tab\tok nul \x00")
    _log.close_log_file()
    text = path.read_text()
    for raw in ("\x1b", "\x07", "\x9b", "\x7f", "‮", "⁦", "\x00"):
        assert raw not in text
    for shown in ("\\x1b]0;pwn\\x07", "\\x9b31m", "\\x7f", "\\u202e", "\\u2066", "\\x00"):
        assert shown in text
    assert "tab\tok" in text
    assert text.count("\n") == 1


def test_control_characters_in_a_traceback_are_escaped(tmp_path, monkeypatch):
    path = tmp_path / "tb.log"
    monkeypatch.setattr(_log, "log_file_path", lambda: path)
    try:
        raise RuntimeError("boom \x1b[2J")
    except RuntimeError:
        child.exception("failed")
    _log.close_log_file()
    assert "\x1b" not in path.read_text()


def test_lone_surrogate_does_not_drop_the_record(_log_file):
    child.warning("bad \ud800 text")
    text = _log_file.read_text(encoding="utf-8")
    assert "bad \\ud800 text" in text


def test_project_root_outside_home_ignores_unowned_ancestors(tmp_path, monkeypatch):
    (tmp_path / ".git").mkdir()
    sub = tmp_path / "a"
    sub.mkdir()
    monkeypatch.setattr(_log, "_home", lambda: None)
    monkeypatch.setattr(_log, "_owned", lambda d: d != tmp_path.resolve())
    assert project_root(sub) == sub.resolve()


def test_project_root_outside_home_keeps_owned_ancestors(tmp_path, monkeypatch):
    (tmp_path / ".git").mkdir()
    sub = tmp_path / "a"
    sub.mkdir()
    monkeypatch.setattr(_log, "_home", lambda: None)
    assert project_root(sub) == tmp_path.resolve()


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="needs FIFOs")
def test_fifo_log_file_does_not_block(tmp_path):
    fifo = tmp_path / "fifo.log"
    os.mkfifo(fifo)
    with pytest.raises(OSError):
        _log._open_log(fifo)


def test_log_file_is_reopened_after_deletion(_log_file):
    child.info("one")
    _log_file.unlink()
    child.info("two")
    assert _log_file.read_text(encoding="utf-8").count("\n") == 1
    assert "two" in _log_file.read_text(encoding="utf-8")


def test_log_file_is_reopened_after_rotation(_log_file):
    child.info("one")
    _log_file.rename(_log_file.with_name("old.log"))
    child.info("two")
    assert "two" in _log_file.read_text(encoding="utf-8")
    assert "two" not in _log_file.with_name("old.log").read_text(encoding="utf-8")


def test_unopenable_log_file_warns_once_per_path(_log_file):
    _log_file.mkdir()  # a directory cannot be opened for appending
    with pytest.warns(RuntimeWarning, match="cannot write its log file") as seen:
        child.info("one")
        child.info("two")
    assert len(seen) == 1


def test_zero_width_and_bom_characters_are_escaped(_log_file):
    child.info("a\u200bb\u200fc\u061cd\ufeffe")
    text = _log_file.read_text(encoding="utf-8")
    assert "\\u200b" in text
    assert "\\u200f" in text
    assert "\\u061c" in text
    assert "\\ufeff" in text
    assert not any(c in text for c in "\u200b\u200f\u061c\ufeff")


def test_azure_warning_loses_quoted_text(_log_file):
    logging.getLogger("azure.core").warning("bad query 'SecurityEvent | where x' failed")
    text = _log_file.read_text(encoding="utf-8")
    assert "SecurityEvent" not in text
    assert "failed" not in text or "…" in text


def test_unprintable_exception_does_not_raise():
    class Bad(Exception):
        def __str__(self):
            raise RuntimeError("no")

    assert describe_exception(Bad()) == "Bad: <unprintable>"


def test_warning_escapes_control_characters_in_the_path(tmp_path, monkeypatch):
    bad = tmp_path / "dir\x1b[31m" / "n.log"
    monkeypatch.setattr(_log, "log_file_path", lambda: bad)
    with pytest.warns(RuntimeWarning) as seen:
        child.info("dropped")
    message = str(seen[0].message)
    assert "\x1b" not in message
    assert "\\x1b" in message


def _age_file(path, days):
    old = path.stat().st_mtime - days * 86400
    os.utime(path, (old, old))


def test_file_from_yesterday_is_truncated_before_the_next_record(_log_file):
    child.info("old record")
    _log.close_log_file()
    _age_file(_log_file, 1)
    child.info("new record")
    text = _log_file.read_text(encoding="utf-8")
    assert "old record" not in text
    assert "new record" in text
    assert text.count("\n") == 1
    assert [p.name for p in _log_file.parent.iterdir() if "log" in p.name] == [_log_file.name]


def test_file_from_today_is_kept(_log_file, monkeypatch):
    child.info("one")
    written = datetime.fromtimestamp(_log_file.stat().st_mtime, UTC).date()
    monkeypatch.setattr(_log, "_utc_today", lambda: written)
    _log.close_log_file()
    child.info("two")
    text = _log_file.read_text(encoding="utf-8")
    assert "one" in text
    assert "two" in text


def test_rotation_happens_in_a_running_process(_log_file, monkeypatch):
    child.info("day one")
    today = _log._utc_today()
    monkeypatch.setattr(_log, "_utc_today", lambda: today + timedelta(days=1))
    child.info("day two")
    child.info("day two again")
    text = _log_file.read_text(encoding="utf-8")
    assert "day one" not in text
    assert "day two" in text
    assert "day two again" in text


def test_rotation_keeps_the_file_identity_and_mode(_log_file):
    child.info("old")
    inode = _log_file.stat().st_ino
    _age_file(_log_file, 2)
    child.info("new")
    assert _log_file.stat().st_ino == inode
    if os.name == "posix":
        assert stat.S_IMODE(_log_file.stat().st_mode) == 0o600


@pytest.mark.skipif(not hasattr(os, "link"), reason="needs hard links")
def test_stale_hard_linked_file_is_not_truncated(_log_file):
    _log_file.write_text("precious\n")
    other = _log_file.with_name("other")
    os.link(_log_file, other)
    _age_file(_log_file, 1)
    with pytest.warns(RuntimeWarning, match="cannot write its log file"):
        child.info("dropped")
    assert other.read_text() == "precious\n"


@pytest.mark.skipif(not hasattr(os, "symlink"), reason="needs symlinks")
def test_stale_symlink_target_is_not_truncated(_log_file, tmp_path):
    target = tmp_path / "target"
    target.write_text("precious\n")
    _age_file(target, 1)
    _log_file.symlink_to(target)
    with pytest.warns(RuntimeWarning, match="cannot write its log file"):
        child.info("dropped")
    assert target.read_text() == "precious\n"


def test_stale_loose_file_is_tightened_and_truncated(_log_file):
    if os.name != "posix":
        pytest.skip("posix modes")
    _log_file.write_text("old\n")
    _log_file.chmod(0o644)
    _age_file(_log_file, 1)
    child.info("new")
    assert stat.S_IMODE(_log_file.stat().st_mode) == 0o600
    assert "old" not in _log_file.read_text(encoding="utf-8")


def test_file_over_the_size_cap_starts_over_within_the_day(_log_file, monkeypatch):
    monkeypatch.setattr(_log, "_MAX_LOG_BYTES", 200)
    child.info("first " + "x" * 300)
    child.info("second")
    text = _log_file.read_text(encoding="utf-8")
    assert "first" not in text
    assert "second" in text


def test_missing_working_directory_warns_once(monkeypatch):
    monkeypatch.setattr(_log, "log_file_path", log_file_path)  # the real one, not conftest's
    _log.clear_root_cache()

    def gone():
        raise FileNotFoundError

    monkeypatch.setattr(os, "getcwd", gone)
    with pytest.warns(RuntimeWarning, match="working directory is gone") as seen:
        child.info("one")
        child.info("two")
    assert len(seen) == 1


def test_clear_root_cache_finds_a_marker_created_later(tmp_path, monkeypatch):
    sub = tmp_path / "a"
    sub.mkdir()
    monkeypatch.chdir(sub)
    monkeypatch.setattr(_log, "_home", lambda: tmp_path.resolve())
    assert project_root() == sub.resolve()
    (tmp_path / ".git").mkdir()
    assert project_root() == sub.resolve()  # still cached
    _log.clear_root_cache()
    assert project_root() == tmp_path.resolve()


def test_revive_loggers_undoes_dictconfig_disabling(_log_file):
    logging.config.dictConfig({"version": 1})  # disable_existing_loggers defaults to True
    assert child.disabled
    _log.revive_loggers()
    assert not child.disabled
    assert not _log.logger.disabled
    child.info("back")
    assert "back" in _log_file.read_text(encoding="utf-8")


@pytest.mark.parametrize(
    "text",
    [
        "assertion=PHNhbWw+abc",
        "client_assertion: abc123def",
        "session_id=abc123",
        "sessionid=abc123",
        "session=abc123",
        "cookie=abc123",
        "auth_cookie: abc123",
        "jwt=abc123",
        "id_jwt: abc123",
    ],
)
def test_redact_masks_more_credential_keys(text):
    assert "abc123" not in redact(text) and "PHNhbWw" not in redact(text)


@pytest.mark.parametrize(
    "text",
    ["the session: started", "session expired", "assertions=3 passed", "obsessive sessions=2"],
)
def test_redact_leaves_session_prose(text):
    assert redact(text) == text


@pytest.mark.parametrize(
    "token",
    ["a1b2c3d4e5f6g7h8i9j0k1l2m3n4o5p6q7", "A1B2C3D4E5F6G7H8I9J0K1L2M3N4O5P6Q7"],
)
def test_redact_masks_single_case_opaque_tokens(token):
    assert token not in redact(f"value {token} end")


@pytest.mark.parametrize(
    "text",
    [
        "security_notebook_tools_exec_query_batch_runner",
        "azure-monitor-query-logs-client-version-one",
        "abcdefghijklmnopqrstuvwxyzabcdefghij",
        "2026-01-02T03:04:05.678+00:00-extra-text",
    ],
)
def test_redact_keeps_long_words_without_digits_or_with_separators(text):
    assert redact(text) == text


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("a 'b", "a '…"),  # unclosed: the rest is cut off
        ("'abc\\", "'…"),  # a trailing escape runs past the end
        ('say "a\\"b" z', 'say "…" z'),  # an escaped quote does not close
        ("b'x' r\"y\"", "'…' \"…\""),  # one prefix letter is part of the literal
        ("rb'x'", "'…'"),  # two prefix letters
        ("@'x'", "'…'"),
        ("rrb'x'", "rrb'x'"),  # three letters: a word, so the quote is an apostrophe
        ("xb'x'", "xb'x'"),
        ("it doesn't 'x'", "it doesn't '…'"),
        ("'a'b c' d", "'…' d"),  # a quote followed by a word character does not close
        ("'a''b'", "'…''…'"),
        ("`q` t", "`…` t"),
    ],
)
def test_strip_quoted_exact_output(text, expected):
    assert _log._strip_quoted(text) == expected
