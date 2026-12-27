import queue
import ssl
import threading
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import certifi
import pytest

from tvtester import recheck
from tvtester.catalog.entries import ST_BLOCKED, ST_DEAD, ST_DECOY, ST_ERROR, ST_OK
from tvtester.models import Kind
from tvtester.recheck import CheckItem, RecheckJob, _is_private_target, check_stream

SEEN = {"referers": [], "paths": []}
TS = b"\x47" + b"\x00" * 600


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, code, body=b"", ctype="application/vnd.apple.mpegurl", extra=None):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        SEEN["paths"].append(self.path)
        SEEN["referers"].append(self.headers.get("Referer"))
        p = self.path
        if p == "/ok/index.m3u8":
            self._send(200, b"#EXTM3U\n#EXTINF:4,\nseg1.ts\n#EXTINF:4,\nseg2.ts\n")
        elif p == "/master/index.m3u8":
            self._send(200, b"#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=1\nvar/low.m3u8\n")
        elif p == "/master/var/low.m3u8":
            self._send(200, b"#EXTM3U\n#EXTINF:4,\ns1.ts\n")
        elif p == "/missing.ts":
            self._send(404, b"")
        elif p.endswith(".ts"):
            self._send(200, TS, "video/mp2t")
        elif p == "/ref/index.m3u8":
            if self.headers.get("Referer") != "https://canale-tv.net/":
                self._send(403, b"no")
            else:
                self._send(200, b"#EXTM3U\n#EXTINF:4,\nseg.ts\n")
        elif p == "/404/index.m3u8":
            self._send(404, b"nu")
        elif p == "/html/index.m3u8":
            self._send(200, b"<html>blocked</html>", "text/html")
        elif p == "/empty/index.m3u8":
            self._send(200, b"#EXTM3U\n#EXT-X-VERSION:3\n")
        elif p == "/decoy/index.m3u8":
            self._send(200, b"#EXTM3U\n#EXTINF:4,\nhttps://v16.tiktokcdn.com/a.ts\n")
        elif p == "/noseg/index.m3u8":
            self._send(200, b"#EXTM3U\n#EXTINF:4,\n/missing.ts\n")
        elif p == "/internal/index.m3u8":
            self._send(200, b"#EXTM3U\n#EXTINF:4,\nhttp://169.254.169.254/latest/meta-data\n")
        elif p == "/redir/index.m3u8":
            self._send(302, b"", extra={"Location": "file:///etc/passwd"})
        elif p == "/slow/index.m3u8":
            import time
            time.sleep(3)
            self._send(200, b"#EXTM3U\n")
        else:
            self._send(404)


@pytest.fixture(scope="module")
def base():
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}"
    server.shutdown()


@pytest.mark.parametrize("path,status", [
    ("/ok/index.m3u8", ST_OK),
    ("/master/index.m3u8", ST_OK),
    ("/404/index.m3u8", ST_DEAD),
    ("/html/index.m3u8", ST_DEAD),
    ("/empty/index.m3u8", ST_DEAD),
    ("/decoy/index.m3u8", ST_DECOY),
    ("/noseg/index.m3u8", ST_DEAD),
])
def test_classification(base, path, status):
    assert check_stream(base + path, "", 5).status == status


def test_referer_required_then_sent(base):
    assert check_stream(base + "/ref/index.m3u8", "", 5).status == ST_BLOCKED
    ok = check_stream(base + "/ref/index.m3u8", "https://canale-tv.net/", 5)
    assert ok.status == ST_OK, ok
    assert "https://canale-tv.net/" in SEEN["referers"]


def test_internal_subrequest_is_not_followed(base):
    # manifestul e pe 127.0.0.1 (host "de încredere" al testului), dar segmentul arată spre metadata cloud
    res = check_stream(base + "/internal/index.m3u8", "", 5)
    assert res.status == ST_DEAD and "internă" in res.detail
    assert not any("169.254" in p for p in SEEN["paths"])


def test_non_http_redirect_refused(base):
    res = check_stream(base + "/redir/index.m3u8", "", 5)
    assert res.status in (ST_DEAD, ST_ERROR)


def test_timeout_and_bad_input(base):
    assert check_stream(base + "/slow/index.m3u8", "", 1).status == ST_ERROR
    assert check_stream("file:///etc/passwd").status == ST_DEAD
    assert check_stream("http://127.0.0.1:1/x.m3u8", "", 2).status == ST_ERROR  # conexiune refuzată


def test_private_target_detection():
    for h in ("localhost", "10.0.0.5", "192.168.1.1", "127.0.0.1", "169.254.169.254", "printer.local", "::1"):
        assert _is_private_target(h), h
    for h in ("cdn.example.com", "8.8.8.8", "xn--x2rv05jjkg.shop"):
        assert not _is_private_target(h), h


def test_parallel_job_reports_every_item_and_summary(base):
    events = queue.Queue()
    items = [CheckItem(f"k{i}", base + ("/ok/index.m3u8" if i % 2 else "/404/index.m3u8")) for i in range(10)]
    job = RecheckJob(items, events, workers=4, timeout=5)
    job.start()
    job._thread.join(timeout=20)
    got = []
    while not events.empty():
        got.append(events.get())
    progress = [e for e in got if e.kind == Kind.RECHECK_PROGRESS]
    done = [e for e in got if e.kind == Kind.RECHECK_DONE]
    assert len(progress) == 10 and len(done) == 1
    assert done[0].data["counts"] == {ST_OK: 5, ST_DEAD: 5} and not done[0].data["cancelled"]
    assert {e.data[0] for e in progress} == {f"k{i}" for i in range(10)}


def test_cancel_does_not_write_fake_results(base):
    events = queue.Queue()
    items = [CheckItem(f"k{i}", base + "/slow/index.m3u8") for i in range(12)]
    job = RecheckJob(items, events, workers=2, timeout=5)
    job.start()
    job.cancel()
    job._thread.join(timeout=30)
    got = []
    while not events.empty():
        got.append(events.get())
    done = [e for e in got if e.kind == Kind.RECHECK_DONE][0]
    progress = [e for e in got if e.kind == Kind.RECHECK_PROGRESS]
    assert done.data["cancelled"] is True
    assert len(progress) < 12          # cele neîncepute nu primesc statusuri inventate
    assert all(e.data[1].detail != "anulat" for e in progress)


# ------------------------------------------------------------
# TLS: bundle certifi, certificat și hostname verificate
# ------------------------------------------------------------

# PKI exclusiv de test (nu protejează nimic): CA propriu și certificat doar pentru
# `localhost`, fără SAN pentru 127.0.0.1.
TEST_CA = """-----BEGIN CERTIFICATE-----
MIIBnTCCAUOgAwIBAgIUec3Nsm3zZpokPh0p4fI766KZzpswCgYIKoZIzj0EAwIw
GzEZMBcGA1UEAwwQdHZ0ZXN0ZXIgdGVzdCBDQTAgFw0yNjEyMjcyMDQ0MDZaGA8y
MTI2MTIwMzIwNDQwNlowGzEZMBcGA1UEAwwQdHZ0ZXN0ZXIgdGVzdCBDQTBZMBMG
ByqGSM49AgEGCCqGSM49AwEHA0IABFPbLggL4QMC7q+wMRZUcwszCjvOurNPZN+I
kjHWdYSWfdKB9v+0wvbPSuaEo6Yk4dHceqi4MKVB6N27nT2ef6KjYzBhMB8GA1Ud
IwQYMBaAFL/iqgtMg1BpePrnXxEPYEpBs6SEMA8GA1UdEwEB/wQFMAMBAf8wDgYD
VR0PAQH/BAQDAgEGMB0GA1UdDgQWBBS/4qoLTINQaXj6518RD2BKQbOkhDAKBggq
hkjOPQQDAgNIADBFAiEA9OfGZmWB6//PW9HSZTcY195ifCA1kgretJjW8uiv0MEC
IHQbW3YwiU+v3mIScaHTCc+zUYZIj0REHSSYy4Mvw/S2
-----END CERTIFICATE-----
"""
TEST_CERT = """-----BEGIN CERTIFICATE-----
MIIBwDCCAWagAwIBAgIUbSraOb6LFxgJrrpT1wksl8KLCjQwCgYIKoZIzj0EAwIw
GzEZMBcGA1UEAwwQdHZ0ZXN0ZXIgdGVzdCBDQTAgFw0yNjEyMjcyMDQ0MDZaGA8y
MTI2MTIwMzIwNDQwNlowFDESMBAGA1UEAwwJbG9jYWxob3N0MFkwEwYHKoZIzj0C
AQYIKoZIzj0DAQcDQgAEwch0ir1Gr8380738WfxNNxyxc3jxJEQh7aDZW7An+SZZ
cM9UKU+yjrC1p4HiMvtTAgSrh+6HjLYEU3vqKWEBnqOBjDCBiTAMBgNVHRMBAf8E
AjAAMA4GA1UdDwEB/wQEAwIHgDATBgNVHSUEDDAKBggrBgEFBQcDATAUBgNVHREE
DTALgglsb2NhbGhvc3QwHQYDVR0OBBYEFG981oKhN7GU2VajU56mUNN1EX0UMB8G
A1UdIwQYMBaAFL/iqgtMg1BpePrnXxEPYEpBs6SEMAoGCCqGSM49BAMCA0gAMEUC
IDBgAbFnvp8elLlliz5g0gj9Qj7h1fChzvu1GIZsQ5LpAiEAx/1EmEqMAiZRiAYu
i0F5UNjUJjj05odqpHJMcKOfAiA=
-----END CERTIFICATE-----
"""
TEST_KEY = """-----BEGIN PRIVATE KEY-----
MIGHAgEAMBMGByqGSM49AgEGCCqGSM49AwEHBG0wawIBAQQgIe5BS2Ma4T2BnXpz
P0i3xv+6IVImcXCOFiQXSzlQ+v+hRANCAATByHSKvUavzfzTvfxZ/E03HLFzePEk
RCHtoNlbsCf5Jllwz1QpT7KOsLWngeIy+1MCBKuH7oeMtgRTe+opYQGe
-----END PRIVATE KEY-----
"""


def _https_context_of(opener):
    handlers = [h for h in opener.handlers if isinstance(h, urllib.request.HTTPSHandler)]
    assert len(handlers) == 1
    return handlers[0]._context


def test_opener_verifies_certificate_and_hostname():
    context = _https_context_of(recheck._OPENER)
    assert context.verify_mode == ssl.CERT_REQUIRED
    assert context.check_hostname is True
    assert any(isinstance(h, recheck._HttpOnlyRedirect) for h in recheck._OPENER.handlers)


def test_opener_loads_the_certifi_bundle(monkeypatch):
    used = []
    real = ssl.create_default_context

    def spy(*args, **kwargs):
        used.append(kwargs.get("cafile"))
        return real(*args, **kwargs)

    monkeypatch.setattr(recheck.ssl, "create_default_context", spy)
    context = _https_context_of(recheck._build_opener())
    assert used == [certifi.where()]
    expected = real(cafile=certifi.where()).get_ca_certs(binary_form=True)
    assert expected and sorted(context.get_ca_certs(binary_form=True)) == sorted(expected)


@pytest.fixture(scope="module")
def https_port(tmp_path_factory):
    folder = tmp_path_factory.mktemp("tls")
    (folder / "cert.pem").write_text(TEST_CERT, encoding="ascii")
    (folder / "key.pem").write_text(TEST_KEY, encoding="ascii")
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(folder / "cert.pem", folder / "key.pem")

    class TlsServer(ThreadingHTTPServer):
        def get_request(self):
            sock, address = super().get_request()
            return context.wrap_socket(sock, server_side=True, do_handshake_on_connect=False), address

        def handle_error(self, request, client_address):
            pass  # clientul întrerupe intenționat handshake-ul în testele negative

    server = TlsServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield server.server_port
    server.shutdown()
    server.server_close()


@pytest.fixture
def trust_test_ca(monkeypatch, tmp_path):
    """Bundle-ul `certifi` este înlocuit cu CA-ul de test."""
    bundle = tmp_path / "ca.pem"
    bundle.write_text(TEST_CA, encoding="ascii")
    monkeypatch.setattr(recheck.certifi, "where", lambda: str(bundle))
    monkeypatch.setattr(recheck, "_OPENER", recheck._build_opener())


def test_https_with_ca_from_bundle_is_accepted(https_port, trust_test_ca):
    result = check_stream(f"https://localhost:{https_port}/ok/index.m3u8", "", 10)
    assert result.status == ST_OK, result


def test_https_hostname_mismatch_is_rejected(https_port, trust_test_ca):
    result = check_stream(f"https://127.0.0.1:{https_port}/ok/index.m3u8", "", 10)
    assert result.status == ST_ERROR
    assert "CERTIFICATE_VERIFY_FAILED" in result.detail


def test_https_untrusted_certificate_is_rejected(https_port):
    result = check_stream(f"https://localhost:{https_port}/ok/index.m3u8", "", 10)
    assert result.status == ST_ERROR
    assert "CERTIFICATE_VERIFY_FAILED" in result.detail