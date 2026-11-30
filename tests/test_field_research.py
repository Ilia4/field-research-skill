"""Field-research core: memory, quote verification, shared contacts.

The ТЭЦ/ПМЭС run showed the failure these tests pin down: twenty objects were
"confirmed" with one operator switchboard number and one parent page. A contact
that several objects share is not an object's own contact.
"""
import contextlib
import datetime as dt_module
import importlib.util
import io
import os
import socket
import sqlite3
import struct
import threading
import urllib.error
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

SPEC = importlib.util.spec_from_file_location("fr", Path(__file__).resolve().parents[1] / "scripts" / "fr.py")
fr = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(fr)
ORIGINAL_FETCH = fr.fetch_page

CONTACTS = "Контакты ПАО Мосэнерго. Телефон: +7 495 957-19-57. Электронная почта: mosenergo@mosenergo.ru"
HPP8 = "ТЭЦ-8. Адрес: 109316, г. Москва, Остаповский пр-д, д. 1. Телефон станции: +7 495 123-45-67"
HPP9 = "ТЭЦ-9. Адрес: г. Москва, Шарикоподшипниковская ул., д. 1. Телефон станции: +7 495 765-43-21"
DIR1 = "ПМЭС Волго-Донское. Телефон: +7 (8442) 74-23-59. Сайт: vdpmes.ru"
DIR2 = "Волго-Донское предприятие МЭС тел. 8 (8442) 74-23-59"
PAGES = {
    "https://volgograd.kitabi.ru/firms/vdpmes": DIR1 + " " * 100 + "padding " * 20,
    "https://totadres.ru/volgograd/org/vdpmes": DIR2 + " " * 100 + "padding " * 20,
    "https://www.mosenergo.ru/contacts/": CONTACTS + " " * 100 + "padding " * 20,
    "https://www.mosenergo.ru/hpp-8/": HPP8 + " " * 100 + "padding " * 20,
    "https://www.mosenergo.ru/hpp-9/": HPP9 + " " * 100 + "padding " * 20,
    "https://other.example/about": "О компании Другая. Телефон +7 999 111-22-33 " * 5,
}


class Base(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        for name, value in (("DB", os.path.join(self.temp.name, "t.db")), ("EXPORTS", self.temp.name)):
            patcher = patch.object(fr, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = patch.object(fr, "fetch_page", lambda url: (url, PAGES[url], "http") if url in PAGES else (_ for _ in ()).throw(RuntimeError("404")))
        patcher.start()
        self.addCleanup(patcher.stop)

    def run_fr(self, *argv):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            try:
                fr.main([str(x) for x in argv])
            except SystemExit:
                pass
        return out.getvalue()

    def task_with_two_plants(self, *flags, required="name,type,phone,website"):
        self.run_fr("new", "10 ТЭЦ", "--target", 2, "--required", required, *flags)
        self.run_fr("add", 1, "ТЭЦ-8 Мосэнерго", "--type", "ТЭЦ", "--site", "https://www.mosenergo.ru")
        self.run_fr("add", 1, "ТЭЦ-9 Мосэнерго", "--type", "ТЭЦ", "--site", "https://www.mosenergo.ru")

    def fact(self, company, field, value, url, quote):
        return self.run_fr("fact", 1, company, "--field", field, "--value", value, "--url", url, "--quote", quote)

    def read(self, url, company=None):
        args = ["read", 1, url] + (["--company", company] if company else [])
        return self.run_fr(*args)


class PortabilityTests(Base):
    def test_skill_metadata_version_matches_cli(self):
        skill = Path(__file__).resolve().parents[1] / "SKILL.md"
        self.assertIn(f"version: {fr.VERSION}", skill.read_text(encoding="utf-8"))

    def test_agent_cli_is_found_outside_path(self):
        cli = os.path.join(self.temp.name, "opt", "hermes", ".venv", "bin", "hermes")
        os.makedirs(os.path.dirname(cli), exist_ok=True)
        Path(cli).write_text("#!/bin/sh\n", encoding="utf-8")
        os.chmod(cli, 0o700)
        with patch.object(fr.shutil, "which", return_value=None):
            self.assertEqual(fr.resolve_agent_cli("hermes", "", (cli,)), os.path.abspath(cli))

    def test_explicit_missing_agent_cli_is_not_silently_replaced(self):
        missing = os.path.join(self.temp.name, "missing-hermes")
        with patch.object(fr.shutil, "which", return_value=None):
            self.assertEqual(fr.resolve_agent_cli("hermes", missing, ()), os.path.abspath(missing))

    def test_doctor_checks_a_portable_install_without_touching_research_rows(self):
        home = os.path.join(self.temp.name, "portable")
        with patch.object(fr, "FR_HOME", home), patch.object(fr, "EXPORTS", os.path.join(home, "exports")), \
             patch.object(fr, "RUN_DIR", os.path.join(home, "runs")), patch.object(fr, "PLATFORM", "hermes"), \
             patch.object(fr, "HERMES", "/usr/bin/hermes"), patch.object(fr, "AGENT_BROWSER", ""), \
             patch.object(fr, "GOOGLE_SA_FILE", os.path.join(home, "missing.json")), \
             patch.object(fr, "executable_ready", lambda path: True):
            output = self.run_fr("doctor")
        self.assertIn("INFO platform: hermes", output)
        self.assertIn("READY", output)

    def test_openclaw_notification_sends_media_without_a_shell(self):
        with patch.object(fr, "PLATFORM", "openclaw"), patch.object(fr, "OPENCLAW", "/usr/bin/openclaw"), \
             patch.object(fr, "OPENCLAW_CHANNEL", "telegram"), patch.object(fr.subprocess, "run") as run:
            run.return_value.returncode = 0
            self.assertTrue(fr.notify("Готово\nMEDIA:/tmp/result.xlsx", "12345"))
        command = run.call_args.args[0]
        self.assertEqual(command[:3], ["/usr/bin/openclaw", "message", "send"])
        self.assertIn("Готово", command)
        self.assertIn("/tmp/result.xlsx", command)
        self.assertNotIn("shell", run.call_args.kwargs)

    def test_exact_type_targets_are_enforced_before_background_completion(self):
        self.run_fr("new", "2 A and 2 B", "--target", 4, "--required", "name,type",
                    "--type-targets", "A=2,B=2")
        for index, kind in enumerate(("A", "A", "A", "B"), 1):
            self.run_fr("add", 1, f"Object {index}", "--type", kind)
        _, done, finished = fr.snapshot(1)
        self.assertEqual((done, finished), (4, False))
        self.assertIn("B 1/2", self.run_fr("status", 1))
        self.run_fr("add", 1, "Object 5", "--type", "B")
        _, done, finished = fr.snapshot(1)
        self.assertEqual((done, finished), (5, True))

    def test_openclaw_background_batch_gets_a_fresh_skill_session(self):
        with patch.object(fr, "PLATFORM", "openclaw"), patch.object(fr, "OPENCLAW", "/usr/bin/openclaw"), \
             patch.object(fr, "OPENCLAW_AGENT", "research"), patch.object(fr.subprocess, "run") as run:
            run.return_value.stdout = "ok"
            run.return_value.returncode = 0
            fr.run_hermes("continue task", 30)
        command = run.call_args.args[0]
        self.assertEqual(command[:4], ["/usr/bin/openclaw", "agent", "--agent", "research"])
        self.assertIn("--session-key", command)
        self.assertEqual(command[-2:], ["--message-file", "-"])
        self.assertTrue(run.call_args.kwargs["input"].startswith("$field-research\n"))
        self.assertNotIn("shell", run.call_args.kwargs)


class SharedContactTests(Base):
    def give_shared_phone_and_site(self):
        self.read("https://www.mosenergo.ru/contacts/", 1)
        self.read("https://www.mosenergo.ru/contacts/", 2)
        for company in (1, 2):
            self.fact(company, "phone", "+7 495 957-19-57", "https://www.mosenergo.ru/contacts/", "Телефон: +7 495 957-19-57")
            self.fact(company, "website", "https://www.mosenergo.ru/contacts/", "https://www.mosenergo.ru/contacts/", "Контакты ПАО Мосэнерго")

    def test_same_phone_for_two_objects_is_flagged_and_does_not_finish_the_task(self):
        self.task_with_two_plants("--accept-shared")
        self.give_shared_phone_and_site()
        status = self.run_fr("status", 1)
        self.assertIn("SHARED-PENDING", status)
        self.assertIn("SHARED with", status)
        self.assertIn("CONTINUE", status)
        self.assertNotIn("STOP: target reached", status)

    def test_adding_the_shared_phone_warns_immediately(self):
        self.task_with_two_plants("--accept-shared")
        self.read("https://www.mosenergo.ru/contacts/", 1)
        self.fact(1, "phone", "+7 495 957-19-57", "https://www.mosenergo.ru/contacts/", "Телефон: +7 495 957-19-57")
        out = self.fact(2, "phone", "+7 495 957-19-57", "https://www.mosenergo.ru/contacts/", "Телефон: +7 495 957-19-57")
        self.assertIn("SHARED contact", out)

    def test_own_phones_confirm_and_finish(self):
        self.task_with_two_plants(required="name,type,phone")
        self.read("https://www.mosenergo.ru/hpp-8/", 1)
        self.read("https://www.mosenergo.ru/hpp-9/", 2)
        self.fact(1, "phone", "+7 495 123-45-67", "https://www.mosenergo.ru/hpp-8/", "Телефон станции: +7 495 123-45-67")
        self.fact(2, "phone", "+7 495 765-43-21", "https://www.mosenergo.ru/hpp-9/", "Телефон станции: +7 495 765-43-21")
        status = self.run_fr("status", 1)
        self.assertIn("confirmed 2/2 (own contacts 2, shared 0)", status)
        self.assertIn("STOP: target reached", status)

    def test_without_accept_shared_the_shared_number_never_counts(self):
        self.task_with_two_plants(required="name,type,phone")
        self.read("https://www.mosenergo.ru/contacts/", 1)
        for company in (1, 2):
            self.fact(company, "phone", "+7 495 957-19-57", "https://www.mosenergo.ru/contacts/", "Телефон: +7 495 957-19-57")
        status = self.run_fr("status", 1)
        self.assertIn("confirmed 0/2", status)
        self.assertIn("find the object's own", status)
        self.assertIn("not accepted", self.run_fr("summary", 1))

    def test_shared_is_accepted_after_enough_pages_and_marked_in_the_table(self):
        self.task_with_two_plants("--accept-shared", "--direct-tries", 2, required="name,type,phone")
        self.read("https://www.mosenergo.ru/contacts/", 1)
        self.read("https://www.mosenergo.ru/contacts/", 2)
        for company in (1, 2):
            self.fact(company, "phone", "+7 495 957-19-57", "https://www.mosenergo.ru/contacts/", "Телефон: +7 495 957-19-57")
        self.assertIn("SHARED-PENDING", self.run_fr("status", 1))  # one page each so far
        self.read("https://www.mosenergo.ru/hpp-8/", 1)
        self.read("https://www.mosenergo.ru/hpp-9/", 2)
        status = self.run_fr("status", 1)
        self.assertIn("CONFIRMED-SHARED", status)
        self.assertIn("shared 2", status)
        out = self.run_fr("export", 1)
        path = [line for line in out.splitlines() if line.startswith("MEDIA:")][0][6:]
        with zipfile.ZipFile(path) as z:
            sheet = z.read("xl/worksheets/sheet1.xml").decode()
        self.assertIn("общий контакт", sheet)
        self.assertNotIn("email", sheet)  # nobody asked for e-mail and none was found

    def test_settle_needs_a_task_that_allows_it_and_real_reading(self):
        self.task_with_two_plants(required="name,type,phone")
        self.assertIn("not accepted", self.run_fr("settle", 1, 1, "--reason", "x"))
        self.run_fr("new", "again", "--target", 1, "--accept-shared")
        self.run_fr("add", 2, "Company", "--type", "T")
        self.assertIn("read at least 2 pages", self.run_fr("settle", 2, 1, "--reason", "looked"))


class VerificationTests(Base):
    def test_website_must_live_on_that_site(self):
        self.task_with_two_plants()
        self.read("https://other.example/about", 1)
        out = self.fact(1, "website", "https://www.mosenergo.ru/", "https://other.example/about", "О компании Другая")
        self.assertIn("NOT verified", out)

    def test_website_quote_may_name_the_address(self):
        self.task_with_two_plants()
        self.read("https://other.example/about", 1)
        out = self.fact(1, "website", "https://other.example/", "https://other.example/about", "О компании Другая")
        self.assertIn("VERIFIED", out)

    def test_address_must_come_from_the_quote(self):
        self.task_with_two_plants(required="name,type,address")
        self.read("https://www.mosenergo.ru/hpp-8/", 1)
        bad = self.fact(1, "address", "г. Санкт-Петербург, Невский пр., 1", "https://www.mosenergo.ru/hpp-8/", "ТЭЦ-8.")
        good = self.fact(1, "address", "г. Москва, Остаповский пр-д, д. 1", "https://www.mosenergo.ru/hpp-8/", "Адрес: 109316, г. Москва, Остаповский пр-д, д. 1")
        self.assertIn("NOT verified", bad)
        self.assertIn("VERIFIED", good)

    def test_quote_must_be_on_the_page_and_phone_in_the_quote(self):
        self.task_with_two_plants(required="name,type,phone")
        self.read("https://www.mosenergo.ru/hpp-8/", 1)
        self.assertIn("NOT verified", self.fact(1, "phone", "+7 495 000-00-00", "https://www.mosenergo.ru/hpp-8/", "Телефон станции: +7 495 123-45-67"))
        self.assertIn("NOT verified", self.fact(1, "phone", "+7 495 123-45-67", "https://www.mosenergo.ru/hpp-8/", "выдуманная цитата +7 495 123-45-67"))


class DirectoryTests(Base):
    """The ПМЭС run: the agent put a catalogue page into --site, which made the catalogue 'official'."""
    def setUp(self):
        super().setUp()
        self.run_fr("new", "ПМЭС", "--target", 1, "--required", "name,type,phone,website")
        self.run_fr("add", 1, "Волго-Донское ПМЭС", "--type", "ПМЭС", "--site", "https://volgograd.kitabi.ru/firms/vdpmes")
        self.read("https://volgograd.kitabi.ru/firms/vdpmes", 1)

    def test_a_catalogue_is_not_an_official_site(self):
        self.fact(1, "phone", "+7 (8442) 74-23-59", "https://volgograd.kitabi.ru/firms/vdpmes", "Телефон: +7 (8442) 74-23-59")
        status = self.run_fr("status", 1)
        self.assertIn("confirmed 0/1", status)
        self.assertIn("not yet official", status)

    def test_two_independent_catalogues_with_the_same_phone_do_confirm_it(self):
        self.read("https://totadres.ru/volgograd/org/vdpmes", 1)
        self.fact(1, "phone", "+7 (8442) 74-23-59", "https://volgograd.kitabi.ru/firms/vdpmes", "Телефон: +7 (8442) 74-23-59")
        self.fact(1, "phone", "8 (8442) 74-23-59", "https://totadres.ru/volgograd/org/vdpmes", "тел. 8 (8442) 74-23-59")
        self.fact(1, "website", "https://vdpmes.ru/", "https://volgograd.kitabi.ru/firms/vdpmes", "Сайт: vdpmes.ru")
        self.assertIn("confirmed 1/1", self.run_fr("status", 1))

    def test_export_uses_the_contact_that_actually_passed_verification(self):
        self.fact(1, "phone", "+7 (8442) 74-23-59", "https://volgograd.kitabi.ru/firms/vdpmes",
                  "Телефон: +7 (8442) 74-23-59")
        # The identity-safe `add` command deliberately refuses to overwrite an
        # existing object's site. This test is about contact selection, so model
        # the already-confirmed official site directly in the fixture.
        conn = fr.connect()
        conn.execute("UPDATE companies SET site='https://other.example' WHERE id=1")
        conn.commit(); conn.close()
        self.read("https://other.example/about", 1)
        self.fact(1, "phone", "+7 999 111-22-33", "https://other.example/about", "+7 999 111-22-33")
        self.fact(1, "website", "https://other.example", "https://other.example/about", "О компании Другая")
        conn = fr.connect()
        self.addCleanup(conn.close)
        conn.execute("UPDATE facts SET ownership_verified=1 WHERE company_id=1 AND url='https://other.example/about' AND field='phone'")
        conn.commit()
        task = fr.task_row(conn, 1)
        company = conn.execute("SELECT * FROM companies WHERE id=1").fetchone()
        value, source = fr.best_fact(conn, task, company, "phone", fr.fact_groups(conn, 1))
        self.assertEqual((value, source), ("+7 999 111-22-33", "https://other.example/about"))

    def test_catalogue_page_cannot_be_recorded_as_the_website(self):
        out = self.fact(1, "website", "https://volgograd.kitabi.ru/firms/vdpmes", "https://volgograd.kitabi.ru/firms/vdpmes", "ПМЭС Волго-Донское")
        self.assertIn("NOT verified", out)
        self.assertIn("catalogue", out)

    def test_directory_detection(self):
        for url in ("https://spravinform.ru/b/3818289/", "https://tula.big-book-city.ru/company/1", "https://x.example/firms/a", "https://2gis.ru/x"):
            self.assertTrue(fr.is_directory(url), url)
        for url in ("https://uztec.ru/", "https://kuzneck-tec.ru/page3/firm/46/1512", "https://www.rosseti.ru/company/a/", "https://kras-tec.ru/contacts/"):
            self.assertFalse(fr.is_directory(url), url)


class FakeSocksBridge:
    """Accepts one SOCKS5 CONNECT, records the requested NAME, then answers like a web server."""
    def __init__(self, body=b"hello via bridge"):
        self.requested = None
        self.body = body
        self.server = socket.socket()
        self.server.bind(("127.0.0.1", 0))
        self.server.listen(1)
        self.port = self.server.getsockname()[1]
        threading.Thread(target=self.serve, daemon=True).start()

    def serve(self):
        conn, _ = self.server.accept()
        with conn:
            assert conn.recv(3) == b"\x05\x01\x00"
            conn.sendall(b"\x05\x00")
            head = conn.recv(4)
            assert head[:2] == b"\x05\x01" and head[3] == 3
            length = conn.recv(1)[0]
            self.requested = (conn.recv(length).decode(), struct.unpack("!H", conn.recv(2))[0])
            conn.sendall(b"\x05\x00\x00\x01\x00\x00\x00\x00\x00\x00")
            conn.recv(4096)
            conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: text/html; charset=utf-8\r\nContent-Length: %d\r\n\r\n" % len(self.body) + self.body)
        self.server.close()


class BridgeTests(Base):
    def setUp(self):
        super().setUp()
        real = socket.getaddrinfo

        def offline_dns(host, *args, **kwargs):
            if host in ("127.0.0.1", "localhost"):
                return real(host, *args, **kwargs)
            raise OSError("no dns in tests")
        patcher = patch.object(fr.socket, "getaddrinfo", offline_dns)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_scripts_and_styles_are_dropped_from_page_text(self):
        raw = "<html><title>T</title><script>var secret='+7 000 000-00-00';</script><style>.a{}</style><p>Нормальный текст</p></html>"
        with patch.object(fr, "fetch_html", lambda url: (raw, "utf-8", "direct")):
            title, text, method = fr.fetch_page_http("https://x.example/")
        self.assertIn("Нормальный текст", text)
        self.assertNotIn("secret", text)
        self.assertNotIn(".a{}", text)

    def test_the_bridge_receives_the_host_name_not_a_local_address(self):
        bridge = FakeSocksBridge("Страница через мост".encode())
        raw, charset = fr.fetch_via_proxy("http://blocked-here.example/contacts", ("127.0.0.1", bridge.port), timeout=5)
        self.assertEqual(raw, "Страница через мост")
        self.assertEqual(bridge.requested, ("blocked-here.example", 80))

    def test_unreachable_site_is_retried_through_the_bridge(self):
        bridge = FakeSocksBridge("Контакты через мост".encode())
        with patch.dict(os.environ, {"FR_PROXY": f"127.0.0.1:{bridge.port}"}), \
             patch.object(fr, "fetch_direct", side_effect=urllib.error.URLError("blocked")):
            raw, _, via = fr.fetch_html("http://blocked-here.example/")
        self.assertEqual((raw, via), ("Контакты через мост", "rf-bridge"))

    def test_a_403_is_retried_but_a_404_is_not(self):
        calls = []
        with patch.dict(os.environ, {"FR_PROXY": "127.0.0.1:9"}), \
             patch.object(fr, "fetch_via_proxy", lambda url, proxy: calls.append(url) or ("ok", "utf-8")):
            with patch.object(fr, "fetch_direct", side_effect=urllib.error.HTTPError("u", 403, "Forbidden", {}, None)):
                self.assertEqual(fr.fetch_html("http://x.example/")[2], "rf-bridge")
            with patch.object(fr, "fetch_direct", side_effect=urllib.error.HTTPError("u", 404, "Not found", {}, None)):
                with self.assertRaises(urllib.error.HTTPError):
                    fr.fetch_html("http://x.example/missing")
        self.assertEqual(len(calls), 1)

    def test_without_a_configured_bridge_the_original_error_stays(self):
        with patch.dict(os.environ, {"FR_PROXY": ""}), \
             patch.object(fr, "fetch_direct", side_effect=urllib.error.URLError("blocked")):
            with self.assertRaises(urllib.error.URLError):
                fr.fetch_html("http://x.example/")

    def test_internal_addresses_are_refused_everywhere(self):
        for url in ("http://127.0.0.1/", "http://localhost:3000/", "http://10.0.0.5/x", "http://192.168.1.1/", "http://[::1]/",
                    "http://169.254.169.254/latest/meta-data", "http://metadata.internal/", "http://intranet/", "ftp://x.example/",
                    "file:///etc/passwd", "http://172.22.0.1:18181/"):
            with self.assertRaises(ValueError, msg=url):
                fr.check_public_url(url)
        fr.check_public_url("https://www.rosseti.ru/contacts")

    def test_redirect_targets_are_checked_before_they_are_followed(self):
        with self.assertRaises(ValueError):
            fr.check_public_url(fr.urljoin("http://x.example/", "http://127.0.0.1:3000/admin"))

    def test_direct_fetch_validates_a_redirect_before_connecting_to_it(self):
        class Headers:
            def get_content_charset(self): return "utf-8"
        class Response:
            status, reason, headers = 302, "Moved", Headers()
            def getheader(self, name): return "http://127.0.0.1/admin" if name == "Location" else None
        class Connection:
            def __init__(self, *args): pass
            def request(self, *args, **kwargs): pass
            def getresponse(self): return Response()
            def close(self): pass
        checked = []
        def check(url):
            checked.append(url)
            if "127.0.0.1" in url:
                raise ValueError("non-public addresses are not allowed")
            return [fr.ipaddress.ip_address("93.184.216.34")]
        with patch.object(fr, "check_public_url", check), patch.object(fr, "_PinnedHTTP", Connection):
            with self.assertRaises(ValueError):
                fr.fetch_direct("http://example.com/")
        self.assertEqual(checked, ["http://example.com/", "http://127.0.0.1/admin"])

    def test_unrelated_multi_label_domains_are_not_the_same_site(self):
        self.assertFalse(fr.same_site("https://alpha.co.uk", "https://beta.co.uk"))

    def test_proxy_setting_parsing(self):
        with patch.dict(os.environ, {"FR_PROXY": "socks5://172.22.0.1:18181"}):
            self.assertEqual(fr.fetch_proxy(), ("172.22.0.1", 18181))
        with patch.dict(os.environ, {"FR_PROXY": ""}):
            self.assertIsNone(fr.fetch_proxy())
        with patch.dict(os.environ, {"FR_PROXY": "nonsense"}), self.assertRaises(ValueError):
            fr.fetch_proxy()


SHEET_URL = "https://docs.google.com/spreadsheets/d/1AbCdEfGhIjKlMnOpQrStUvWxYz0123456789/edit#gid=0"


class FakeResponse:
    def __init__(self, status=200, body=None):
        self.status_code = status
        self._body = body if body is not None else {}
        self.content = b"x" if body is not None else b""

    def json(self):
        return self._body


class FakeSheetsSession:
    """Records every call; answers like the Sheets API."""
    def __init__(self, fail_with=None):
        self.calls = []
        self.fail_with = fail_with
        self.next_sheet = 100

    def request(self, method, url, timeout=60, json=None):
        self.calls.append((method, url, json))
        if self.fail_with:
            return FakeResponse(self.fail_with, {"error": {"message": "denied"}})
        if method == "GET":
            return FakeResponse(200, {"properties": {"title": "Моя таблица"}})
        if json and "requests" in json and "addSheet" in json["requests"][0]:
            self.next_sheet += 1
            return FakeResponse(200, {"replies": [{"addSheet": {"properties": {"sheetId": self.next_sheet}}}]})
        return FakeResponse(200, {})


class OutputTests(Base):
    EMAIL = "bot@project.iam.gserviceaccount.com"

    def setUp(self):
        super().setUp()
        self.session = FakeSheetsSession()
        for target, value in (("google_available", lambda: True),
                              ("sheets_session", lambda: (self.session, self.EMAIL))):
            patcher = patch.object(fr, target, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.run_fr("new", "заводы", "--target", 2, "--required", "name,type,phone")
        self.run_fr("add", 1, "=SUM(1) Завод", "--type", "T", "--site", "https://www.mosenergo.ru")
        self.run_fr("add", 1, "Завод 2", "--type", "T", "--site", "https://www.mosenergo.ru")
        self.read("https://www.mosenergo.ru/hpp-8/", 1)
        self.fact(1, "phone", "+7 495 123-45-67", "https://www.mosenergo.ru/hpp-8/", "Телефон станции: +7 495 123-45-67")
        self.run_fr("read", 1, "https://www.mosenergo.ru/hpp-9/", "--company", 2)
        self.fact(2, "phone", "+7 495 765-43-21", "https://www.mosenergo.ru/hpp-9/", "Телефон станции: +7 495 765-43-21")
        # This class tests export transport/formula safety, not ownership. Mark
        # its deliberately synthetic names as bound to their fixture pages.
        conn = fr.connect()
        conn.execute("UPDATE facts SET ownership_verified=1 WHERE task_id=1 AND field='phone'")
        conn.commit(); conn.close()

    def test_csv_is_excel_friendly_and_formula_safe(self):
        out = self.run_fr("export", 1, "--format", "csv")
        paths = [line[6:] for line in out.splitlines() if line.startswith("MEDIA:")]
        self.assertTrue(paths[0].endswith(".csv") and paths[1].endswith("_evidence.csv"))
        raw = open(paths[0], "rb").read()
        self.assertTrue(raw.startswith(b"\xef\xbb\xbf"))  # BOM: Russian Excel reads UTF-8
        text = raw.decode("utf-8-sig")
        self.assertIn("Название;Тип;phone", text.splitlines()[0])
        self.assertIn("'=SUM(1) Завод", text)           # formula neutralised
        self.assertIn("+7 495 123-45-67", text)           # a phone is not mangled
        self.assertNotIn(";=SUM", text)

    def test_the_tasks_chosen_output_is_used_without_asking_again(self):
        self.run_fr("new", "ещё", "--target", 1, "--output", "csv")
        self.run_fr("add", 2, "Завод", "--type", "T")
        out = self.run_fr("export", 2)
        self.assertIn(".csv", out)
        self.assertNotIn(".xlsx", out)

    def test_sheets_output_needs_a_link(self):
        self.assertIn("--sheet-url", self.run_fr("new", "x", "--target", 1, "--output", "sheets"))
        self.assertIn("result goes to: sheets", self.run_fr("new", "x", "--target", 1, "--output", "sheets", "--sheet-url", SHEET_URL))

    def test_spreadsheet_id_is_taken_from_any_link_shape(self):
        sid = "1AbCdEfGhIjKlMnOpQrStUvWxYz0123456789"
        for url in (SHEET_URL, f"https://docs.google.com/spreadsheets/d/{sid}/", sid):
            self.assertEqual(fr.spreadsheet_id(url), sid)
        self.assertEqual(fr.spreadsheet_id("https://example.com/x"), "")

    def test_sheets_export_adds_new_tabs_as_plain_text_and_returns_the_link(self):
        out = self.run_fr("export", 1, "--format", "sheets", "--sheet-url", SHEET_URL)
        self.assertIn("GOOGLE SHEET written: https://docs.google.com/spreadsheets/d/1AbCdEfGhIjKlMnOpQrStUvWxYz0123456789/edit#gid=101", out)
        writes = [c for c in self.session.calls if c[1].endswith("/values:batchUpdate")]
        self.assertTrue(writes and all(c[2]["valueInputOption"] == "RAW" for c in writes))   # no formulas, phones stay text
        values = writes[0][2]["data"][0]["values"]
        self.assertEqual(values[0][:2], ["Название", "Тип"])
        self.assertEqual(values[1][0], "=SUM(1) Завод")
        added = [c[2]["requests"][0]["addSheet"]["properties"] for c in self.session.calls if c[2] and "addSheet" in str(c[2].get("requests", [""])[0])]
        self.assertTrue(all("#1 " in t["title"] for t in added))
        self.assertTrue(all(t["gridProperties"]["frozenRowCount"] == 1 for t in added))
        self.assertFalse([c for c in self.session.calls if "deleteSheet" in str(c[2])])       # nothing of the user's is removed

    def test_access_check_proves_edit_rights_and_leaves_no_trace(self):
        title, email = fr.sheets_check(SHEET_URL)
        self.assertEqual((title, email), ("Моя таблица", self.EMAIL))
        kinds = [list(c[2]["requests"][0])[0] for c in self.session.calls if c[2]]
        self.assertEqual(kinds, ["addSheet", "deleteSheet"])

    def test_a_missing_share_gives_a_clear_instruction(self):
        self.session.fail_with = 403
        out = self.run_fr("sheets-check", SHEET_URL)
        self.assertIn("SHEETS ACCESS PROBLEM", out)
        self.assertIn(self.EMAIL, out)
        self.assertIn("Редактор", out)

    def test_a_failed_sheets_write_falls_back_to_excel_and_says_why(self):
        self.session.fail_with = 404
        out = self.run_fr("export", 1, "--format", "sheets", "--sheet-url", SHEET_URL)
        self.assertIn("NOTE: В Google Таблицу записать не удалось", out)
        self.assertIn(self.EMAIL, out)
        self.assertIn(".xlsx", out)

    def task_count(self):
        conn = fr.connect()
        try:
            return conn.execute("SELECT count(*) FROM tasks").fetchone()[0]
        finally:
            conn.close()

    def test_no_task_is_created_until_the_table_can_be_written(self):
        before = self.task_count()
        self.session.fail_with = 403
        out = self.run_fr("new", "в таблицу", "--target", 5, "--output", "sheets", "--sheet-url", SHEET_URL)
        self.assertIn("SHEETS ACCESS PROBLEM", out)
        self.assertIn("NOT created", out)
        self.assertIn(self.EMAIL, out)
        self.assertEqual(self.task_count(), before)
        self.session.fail_with = None                       # the user shared the table; the same command now works
        out = self.run_fr("new", "в таблицу", "--target", 5, "--output", "sheets", "--sheet-url", SHEET_URL)
        self.assertIn("SHEETS OK", out)
        self.assertEqual(self.task_count(), before + 1)

    def test_a_background_run_is_not_started_when_access_was_lost(self):
        self.run_fr("new", "в таблицу", "--target", 5, "--output", "sheets", "--sheet-url", SHEET_URL)
        self.session.fail_with = 403
        with patch.object(fr.subprocess, "Popen") as popen:
            with patch.object(fr, "notify_target", lambda: "telegram:1"), \
                 patch.object(fr, "executable_ready", lambda path: True):
                out = self.run_fr("run", 2)
        self.assertIn("background run was NOT started", out)
        popen.assert_not_called()

    def test_excel_and_csv_tasks_never_touch_google(self):
        self.session.fail_with = 403
        for fmt in ("xlsx", "csv"):
            self.assertIn("created", self.run_fr("new", "файл", "--target", 1, "--output", fmt))
        self.assertEqual(self.session.calls, [])

    def test_the_google_interpreter_is_recognised_by_environment_not_by_executable(self):
        venv = os.path.join(self.temp.name, "venv")
        os.makedirs(os.path.join(venv, "bin"))
        interpreter = os.path.join(venv, "bin", "python3")
        open(interpreter, "w").close()
        with patch.object(fr, "VENV_PYTHON", interpreter):
            with patch.object(fr.sys, "prefix", "/usr/local"):
                self.assertFalse(fr.running_in_venv())          # the base python: must re-run itself with the venv one
            with patch.object(fr.sys, "prefix", venv):
                self.assertTrue(fr.running_in_venv())

    def test_the_command_reruns_itself_with_the_venv_python_when_libraries_are_missing(self):
        calls = []
        with patch.object(fr, "google_available", lambda: False), patch.object(fr, "running_in_venv", lambda: False),              patch.object(fr.os.path, "exists", lambda path: True),              patch.object(fr.subprocess, "run", lambda argv, env=None: calls.append(argv) or type("R", (), {"returncode": 0})()):
            with self.assertRaises(SystemExit):
                fr.reexec_with_google()
        self.assertEqual(calls[0][0], fr.VENV_PYTHON)

    def test_sheets_info_names_the_account(self):
        self.assertIn(f"SERVICE ACCOUNT: {self.EMAIL}", self.run_fr("sheets-info"))

    def test_background_run_delivers_to_the_chosen_target(self):
        self.run_fr("new", "фон", "--target", 1, "--required", "name,type", "--output", "sheets", "--sheet-url", SHEET_URL)
        sent = []
        with patch.object(fr, "notify", lambda text, target=None: sent.append(text) or True), \
             patch.object(fr, "run_hermes", lambda prompt, timeout: self.run_fr("add", 2, "Z", "--type", "T")):
            fr.drive(2, batch=1, max_batches=2)
        self.assertIn("Google Таблица", sent[-1])
        self.assertIn("gid=", sent[-1])
        self.assertNotIn("MEDIA:", sent[-1])


class ArchiveTests(Base):
    """A web.archive.org copy of the company's own site is a fair source for a phone, if the snapshot is recent."""
    def snapshot_url(self, days_old, original="https://vdpmes.ru/contacts/"):
        date = dt_module.date.today() - dt_module.timedelta(days=days_old)
        return f"https://web.archive.org/web/{date:%Y%m%d}120000/{original}"

    def setUp(self):
        super().setUp()
        self.recent = self.snapshot_url(120)
        self.old = self.snapshot_url(5 * 365)
        PAGES[self.recent] = "Контакты Волго-Донского ПМЭС. Телефон: +7 (8442) 74-23-59. " + "padding " * 30
        PAGES[self.old] = "Контакты. Телефон: +7 (8442) 11-11-11. " + "padding " * 30
        self.addCleanup(PAGES.pop, self.recent, None)
        self.addCleanup(PAGES.pop, self.old, None)
        self.run_fr("new", "ПМЭС", "--target", 1, "--required", "name,type,phone")
        self.run_fr("add", 1, "Волго-Донское ПМЭС", "--type", "ПМЭС", "--site", "https://vdpmes.ru")

    def test_unwrapping(self):
        original, date = fr.unwrap_archive("https://web.archive.org/web/20210420201949/https://vdpmes.ru/contacts/")
        self.assertEqual((original, str(date)), ("https://vdpmes.ru/contacts/", "2021-04-20"))
        self.assertEqual(fr.unwrap_archive("https://vdpmes.ru/"), ("https://vdpmes.ru/", None))
        self.assertFalse(fr.is_directory(self.recent))                                   # a copy of the official site
        self.assertTrue(fr.is_directory("https://web.archive.org/web/20210420201949/https://spravinform.ru/b/1/"))

    def test_a_recent_snapshot_of_the_official_site_confirms_the_phone_and_is_marked(self):
        self.read(self.recent, 1)
        self.assertIn("VERIFIED", self.fact(1, "phone", "+7 (8442) 74-23-59", self.recent, "Телефон: +7 (8442) 74-23-59"))
        self.assertIn("confirmed 1/1", self.run_fr("status", 1))
        out = self.run_fr("export", 1)
        path = [line for line in out.splitlines() if line.startswith("MEDIA:")][0][6:]
        with zipfile.ZipFile(path) as z:
            sheet = z.read("xl/worksheets/sheet1.xml").decode()
        self.assertIn("из веб-архива (снимок", sheet)

    def test_an_old_snapshot_is_not_trusted(self):
        self.read(self.old, 1)
        out = self.fact(1, "phone", "+7 (8442) 11-11-11", self.old, "Телефон: +7 (8442) 11-11-11")
        self.assertIn("NOT verified", out)
        self.assertIn("older than 3 years", out)

    def test_the_website_must_be_the_real_address_not_the_archive_copy(self):
        self.read(self.recent, 1)
        self.assertIn("NOT verified", self.fact(1, "website", self.recent, self.recent, "Контакты Волго-Донского ПМЭС"))
        self.assertIn("VERIFIED", self.fact(1, "website", "https://vdpmes.ru/", self.recent, "Контакты Волго-Донского ПМЭС"))


class DiscoveryTests(Base):
    def test_contact_links_are_found_on_the_same_site_only(self):
        raw = ('<a href="/contacts/">Контакты</a><a href="/products">Продукция</a>'
               '<a href="https://evil.example/contacts">Контакты</a><a href="mailto:a@b.ru">Связаться</a>'
               '<a href="/about/requisites">Реквизиты</a>')
        links = dict(fr.contact_links(raw, "https://site.example/"))
        self.assertEqual(set(links), {"https://site.example/contacts/", "https://site.example/about/requisites"})

    def test_read_attributes_the_page_to_the_only_company_of_that_site(self):
        self.run_fr("new", "t", "--target", 1)
        self.run_fr("add", 1, "Другая", "--type", "T", "--site", "https://other.example")
        self.assertNotIn("no --company", self.read("https://other.example/about"))
        conn = fr.connect()
        self.addCleanup(conn.close)
        self.assertEqual(conn.execute("SELECT company_id FROM pages").fetchone()[0], 1)


class BackgroundRunTests(Base):
    """A long request (100 objects) must not tie up the chat: batches run in the background, one file at the end."""
    def setUp(self):
        super().setUp()
        self.sent = []
        for name, value in (("RUN_DIR", os.path.join(self.temp.name, "runs")),):
            patcher = patch.object(fr, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = patch.object(fr, "notify", lambda text, target=None: self.sent.append(text) or True)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.run_fr("new", "100 производителей", "--target", 3, "--required", "name,type")

    def adder(self, per_batch):
        counter = {"n": 0}

        def fake(prompt, timeout):
            self.assertIn("ФОНОВАЯ ПОРЦИЯ", prompt)
            for _ in range(per_batch):
                counter["n"] += 1
                self.run_fr("add", 1, f"Завод {counter['n']}", "--type", "T")
            return "ok"
        return fake

    def test_batches_continue_until_the_target_then_one_file_is_sent(self):
        with patch.object(fr, "run_hermes", self.adder(2)):
            confirmed, finished = fr.drive(1, batch=2, max_batches=5)
        self.assertEqual((confirmed, finished), (4, True))
        self.assertTrue(self.sent[0].startswith("Принял задачу"))
        self.assertIn("Порция 1: подтверждено 2 из 3", self.sent[1])
        self.assertIn("Порция 2: подтверждено 4 из 3", self.sent[2])
        self.assertTrue(self.sent[-1].startswith("Готово") and "MEDIA:" in self.sent[-1])
        self.assertEqual(len([m for m in self.sent if "MEDIA:" in m]), 1)

    def test_a_stalled_search_stops_and_says_so(self):
        with patch.object(fr, "run_hermes", self.adder(0)):
            confirmed, finished = fr.drive(1, batch=2, max_batches=9)
        self.assertEqual((confirmed, finished), (0, False))
        self.assertEqual(len([m for m in self.sent if m.startswith("Порция")]), 2)
        self.assertIn("Остановился раньше цели", self.sent[-1])

    def test_batch_limit_scales_with_the_target(self):
        self.run_fr("new", "300 заводов", "--target", 300, "--required", "name,type")
        calls = []
        with patch.object(fr, "run_hermes", lambda prompt, timeout: calls.append(1) or "ok"):
            fr.drive(2, batch=20, stall_limit=99)
        self.assertEqual(len(calls), 30)

    def test_unwritable_export_folder_falls_back_and_a_failed_export_is_reported(self):
        blocked = os.path.join(self.temp.name, "blocked")
        open(blocked, "w").close()  # a file where a folder is needed
        with patch.object(fr, "EXPORTS", os.path.join(blocked, "x")):
            self.assertEqual(fr.writable_dir(fr.EXPORTS), os.path.join(self.temp.name, "exports"))
        with patch.object(fr, "run_hermes", self.adder(3)), patch.object(fr, "build_export", side_effect=OSError("denied")):
            with self.assertRaises(OSError):
                fr.drive(1, batch=3, max_batches=2)
        self.assertIn("выгрузить результат не удалось", self.sent[-1])

    def test_objects_waiting_for_an_own_contact_do_not_keep_a_finished_task_running(self):
        self.run_fr("new", "ждущие", "--target", 1, "--required", "name,type,phone")
        for number in (1, 2):
            self.run_fr("add", 2, f"Объект {number}", "--type", "T", "--site", "https://www.mosenergo.ru")
        self.run_fr("read", 2, "https://www.mosenergo.ru/contacts/", "--company", 1)
        self.fact_in(2, 1, "+7 495 957-19-57", "https://www.mosenergo.ru/contacts/")
        self.fact_in(2, 2, "+7 495 957-19-57", "https://www.mosenergo.ru/contacts/")  # shared with the first: both wait
        self.run_fr("add", 2, "ТЭЦ-8 Свой", "--type", "T", "--site", "https://www.mosenergo.ru")
        self.run_fr("read", 2, "https://www.mosenergo.ru/hpp-8/", "--company", 3)
        self.fact_in(2, 3, "+7 495 123-45-67", "https://www.mosenergo.ru/hpp-8/", "Телефон станции: +7 495 123-45-67")
        task, done, finished = fr.snapshot(2)
        self.assertEqual((done, finished), (1, True))

    def fact_in(self, task, company, phone, url, quote=None):
        return self.run_fr("fact", task, company, "--field", "phone", "--value", phone, "--url", url,
                           "--quote", quote or f"Телефон: {phone}")

    def test_run_is_refused_inside_a_background_batch(self):
        with patch.dict(os.environ, {"FR_WORKER": "1"}):
            self.assertIn("not available", self.run_fr("run", 1))


class FetchStrategyTests(Base):
    def setUp(self):
        super().setUp()
        self.calls = []
        patcher = patch.object(fr, "fetch_page", ORIGINAL_FETCH)
        patcher.start()
        self.addCleanup(patcher.stop)
        patcher = patch.object(fr, "AGENT_BROWSER", __file__)
        patcher.start()
        self.addCleanup(patcher.stop)
        patcher = patch.object(fr, "fetch_page_browser", lambda url: self.calls.append("browser") or ("T", "browser text " * 40, "browser"))
        patcher.start()
        self.addCleanup(patcher.stop)

    def http(self, text):
        return patch.object(fr, "fetch_page_http", lambda url: self.calls.append("http") or ("T", text, "http"))

    def test_a_normal_page_is_read_over_plain_http(self):
        with self.http("Обычная страница компании " * 30):
            self.assertEqual(fr.fetch_page("https://x.example/")[2], "http")
        self.assertEqual(self.calls, ["http"])

    def test_a_thin_page_goes_to_the_browser(self):
        with self.http("loading"):
            self.assertEqual(fr.fetch_page("https://x.example/")[2], "browser")
        self.assertEqual(self.calls, ["http", "browser"])

    def test_a_contacts_page_without_phones_goes_to_the_browser(self):
        with self.http("Контакты компании. Напишите нам. " * 30):
            self.assertEqual(fr.fetch_page("https://x.example/contacts")[2], "browser")

    def test_a_contacts_page_with_a_phone_stays_on_http(self):
        with self.http("Контакты компании. Телефон +7 495 123-45-67. " * 20):
            self.assertEqual(fr.fetch_page("https://x.example/contacts")[2], "http")


class ObjectBindingTests(Base):
    URL = "https://operator.example/branches"
    CARD13 = "Филиал №13. Адрес: Казань, улица Первая, 13. Телефон: +7 843 200-13-13."
    CARD26 = "Филиал №26. Адрес: Казань, улица Вторая, 26. E-mail: branch26@example.ru."

    def setUp(self):
        super().setUp()
        PAGES[self.URL] = self.CARD13 + " " + self.CARD26 + " Общий телефон оператора: +7 843 200-00-00. " + "padding " * 30
        self.addCleanup(PAGES.pop, self.URL, None)
        self.run_fr("new", "филиалы", "--target", 1, "--required", "name,type,phone", "--entity-mode", "branch")
        self.run_fr("add", 1, "Библиотека-филиал 13", "--type", "библиотека", "--site", "https://operator.example",
                    "--operator-id", "operator.example", "--address", "Казань, улица Первая, 13")
        self.read(self.URL, 1)
        self.run_fr("fact", 1, 1, "--field", "address", "--value", "Казань, улица Первая, 13",
                    "--url", self.URL, "--quote", "Адрес: Казань, улица Первая, 13")

    def contact(self, field, value, quote, fragment, scope="branch"):
        return self.run_fr("fact", 1, 1, "--field", field, "--value", value, "--url", self.URL,
                           "--quote", quote, "--fragment", fragment, "--scope", scope)

    def test_contact_is_bound_to_the_correct_card_not_a_neighbour_or_footer(self):
        good = self.contact("phone", "+7 843 200-13-13", "Телефон: +7 843 200-13-13", self.CARD13)
        neighbour = self.contact("email", "branch26@example.ru", "E-mail: branch26@example.ru", self.CARD26)
        footer = self.contact("phone", "+7 843 200-00-00", "Общий телефон оператора: +7 843 200-00-00",
                              "Общий телефон оператора: +7 843 200-00-00.", "footer")
        self.assertIn("VERIFIED quote and object binding", good)
        self.assertIn("ownership NOT verified", neighbour)
        self.assertIn("scope is footer", footer)

    def test_phone_digits_cannot_be_assembled_from_separate_numbers(self):
        bad_quote = "Код: +7 843. Номер заявки: 200-13-13"
        PAGES[self.URL] += " " + bad_quote
        self.run_fr("read", 1, self.URL, "--company", 1, "--refresh")
        out = self.contact("phone", "+7 843 200-13-13", bad_quote, self.CARD13 + " " + bad_quote)
        self.assertIn("one complete phone token", out)

    def test_review_pack_uses_saved_snapshot_and_shows_scope(self):
        self.contact("phone", "+7 843 200-13-13", "Телефон: +7 843 200-13-13", self.CARD13)
        out = self.run_fr("review-pack", 1, "--company", 1)
        self.assertIn("snapshot=", out)
        self.assertIn("sha256=", out)
        self.assertIn("scope=branch", out)
        self.assertIn("Филиал №13", out)


class SnapshotReuseAndIdentityTests(Base):
    URL = "https://reuse.example/card"

    def setUp(self):
        super().setUp()
        PAGES[self.URL] = "Карточка объекта. Телефон +7 999 111-22-33. " + "padding " * 30
        self.addCleanup(PAGES.pop, self.URL, None)

    def test_snapshot_is_reused_across_tasks_and_refresh_creates_a_new_version(self):
        calls = []
        original = fr.fetch_page
        with patch.object(fr, "fetch_page", lambda url: calls.append(url) or original(url)):
            self.run_fr("new", "one", "--target", 1)
            self.run_fr("read", 1, self.URL)
            self.run_fr("new", "two", "--target", 1)
            cached = self.run_fr("read", 2, self.URL)
            self.assertEqual(len(calls), 1)
            self.assertIn("cache:http", cached)
            conn = fr.connect()
            first = conn.execute("SELECT snapshot_id FROM pages WHERE task_id=1").fetchone()[0]
            second = conn.execute("SELECT snapshot_id FROM pages WHERE task_id=2").fetchone()[0]
            conn.close()
            self.assertEqual(first, second)
            PAGES[self.URL] += " Изменено."
            self.run_fr("read", 2, self.URL, "--refresh")
            conn = fr.connect()
            refreshed = conn.execute("SELECT snapshot_id FROM pages WHERE task_id=2").fetchone()[0]
            old = conn.execute("SELECT snapshot_id FROM pages WHERE task_id=1").fetchone()[0]
            conn.close()
        self.assertEqual(len(calls), 2)
        self.assertNotEqual(refreshed, old)

    def test_same_name_branches_are_separate_and_stable_keys_are_idempotent(self):
        self.run_fr("new", "branches", "--target", 2, "--entity-mode", "branch")
        self.run_fr("add", 1, "Филиал №13", "--type", "branch", "--site", "https://directory.example",
                    "--operator-id", "bank-a", "--address", "Казань, А, 1")
        self.run_fr("add", 1, "Филиал №13", "--type", "branch", "--site", "https://directory.example",
                    "--operator-id", "bank-b", "--address", "Казань, А, 1")
        self.run_fr("add", 1, "Филиал №13", "--type", "branch", "--site", "https://directory.example",
                    "--operator-id", "bank-a", "--address", "Казань, А, 1")
        self.run_fr("add", 1, "Импорт", "--entity-key", "feed:42")
        self.run_fr("add", 1, "Импорт", "--entity-key", "feed:42")
        self.run_fr("new", "second campaign", "--target", 1, "--entity-mode", "branch")
        reused = self.run_fr("add", 2, "Филиал №13", "--type", "branch", "--site", "https://bank-a.example",
                             "--operator-id", "bank-a", "--address", "Казань, А, 1")
        conn = fr.connect()
        self.assertEqual(conn.execute("SELECT count(*) FROM companies WHERE task_id=1").fetchone()[0], 3)
        operators = {row[0] for row in conn.execute("SELECT operator_id FROM companies WHERE task_id=1 AND operator_id<>''")}
        linked = conn.execute("SELECT count(DISTINCT entity_id) FROM companies WHERE operator_id='bank-a'").fetchone()[0]
        conn.close()
        self.assertEqual(operators, {"bank-a", "bank-b"})
        self.assertEqual(linked, 1)
        self.assertIn("KNOWN ENTITY", reused)

    def test_old_database_is_migrated_without_losing_published_evidence(self):
        conn = sqlite3.connect(fr.DB)
        conn.executescript("""
        CREATE TABLE tasks(id INTEGER PRIMARY KEY, text TEXT, target INTEGER, required TEXT, types TEXT,
            page_limit INTEGER, created_at TEXT);
        CREATE TABLE companies(id INTEGER PRIMARY KEY, task_id INTEGER, name TEXT, norm TEXT, type TEXT, site TEXT,
            status TEXT DEFAULT 'open', drop_reason TEXT, UNIQUE(task_id,norm));
        CREATE TABLE pages(task_id INTEGER, url TEXT, company_id INTEGER, title TEXT, text TEXT, method TEXT,
            problem TEXT, fetched_at TEXT, PRIMARY KEY(task_id,url));
        CREATE TABLE facts(id INTEGER PRIMARY KEY, task_id INTEGER, company_id INTEGER, field TEXT, value TEXT,
            url TEXT, quote TEXT, verified INTEGER, note TEXT, created_at TEXT);
        CREATE TABLE visits(task_id INTEGER, company_id INTEGER, url TEXT, PRIMARY KEY(task_id,company_id,url));
        INSERT INTO pages VALUES(1,'https://legacy.example',1,'T','Legacy phone +7 999 111-22-33','http','','2025-01-01');
        INSERT INTO facts VALUES(1,1,1,'phone','+7 999 111-22-33','https://legacy.example',
            'phone +7 999 111-22-33',1,'','2025-01-01');
        """)
        conn.commit(); conn.close()
        upgraded = fr.connect()
        fact = upgraded.execute("SELECT quote_verified,ownership_verified,scope,snapshot_id FROM facts").fetchone()
        page = upgraded.execute("SELECT snapshot_id FROM pages").fetchone()
        upgraded.close()
        self.assertEqual(tuple(fact[:3]), (1, 1, "legacy"))
        self.assertEqual(page[0], fact[3])


if __name__ == "__main__":
    unittest.main()
