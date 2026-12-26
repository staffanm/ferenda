"""Tests for the shared HTTP helpers (`ferenda.lib.net`): the failed-response
description and the raising wrapper `request()` and every direct caller use.

The responses are REAL `requests`/`httpx` objects, built offline. That matters
here more than usual: `raise_for_status` claims to read only what both transports
expose, and a hand-rolled stand-in with the convenient attributes would assert
that claim without testing it -- a real `httpx.Response` has neither `ok` nor
`reason`, and reaches `url` through its bound request."""

import datetime
import http.server
import threading
import warnings
from unittest import mock

import httpx
import pytest
import requests
import urllib3
from cryptography import x509
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from ferenda.lib import net

OVER_CONTEXT = ('{"error":{"code":400,"message":"request (98435 tokens) exceeds '
                'the available context size (65536 tokens), try increasing it"}}')


def requests_response(status, reason, url, body, headers=None):
    resp = requests.Response()
    resp.status_code = status
    resp.reason = reason
    resp.url = url
    resp._content = body.encode()
    resp.headers.update(headers or {})
    return resp


def httpx_response(status, url, body="", headers=None):
    return httpx.Response(status, headers=headers or {}, text=body,
                          request=httpx.Request("GET", url))


def test_raise_for_status_quotes_the_body_the_endpoint_sent():
    # the endpoint's own diagnosis is the whole point: a bare requests error says
    # only "400 Client Error: Bad Request for url: ..." and throws this away
    resp = requests_response(400, "Bad Request",
                             "http://127.0.0.1:8123/v1/chat/completions",
                             OVER_CONTEXT)
    with pytest.raises(requests.HTTPError) as exc:
        net.raise_for_status(resp)
    assert "exceeds the available context size" in str(exc.value)
    assert "HTTP 400 Bad Request" in str(exc.value)
    assert "127.0.0.1:8123" in str(exc.value)


def test_raise_for_status_reads_only_what_both_transports_expose():
    # a real httpx.Response: no `ok`, no `reason`. `request()` retries over either
    # transport, so touching a requests-only attribute would surface as an
    # AttributeError inside the retry loop instead of the real HTTP error.
    resp = httpx_response(429, "https://dg.example/sitemap.xml",
                          headers={"Retry-After": "60", "CF-Ray": "deadbeef"})
    assert not hasattr(resp, "ok") and not hasattr(resp, "reason")
    with pytest.raises(requests.HTTPError) as exc:
        net.raise_for_status(resp)
    assert "HTTP 429 Too Many Requests" in str(exc.value)
    # a throttle states itself in the headers and may send no body at all --
    # quoting only the body would lose the entire diagnosis
    assert "Retry-After: 60" in str(exc.value)
    assert "CF-Ray: deadbeef" in str(exc.value)


def test_a_cookie_value_never_reaches_the_raised_message():
    # this description travels into an exception that `runlog` persists and the
    # ops dashboard renders, so a session cookie would leave stderr for a file
    # and a served page. The cookie's *name* is the diagnostic signal (a WAF
    # challenge sets one); its value is not.
    resp = requests_response(
        403, "Forbidden", "https://gov.example/doc", "",
        {"Set-Cookie": "session=super-secret-value; Path=/; HttpOnly"})
    with pytest.raises(requests.HTTPError) as exc:
        net.raise_for_status(resp)
    assert "super-secret-value" not in str(exc.value)
    assert "session" in str(exc.value)          # the name still identifies it


def test_raise_for_status_passes_a_success_through():
    assert net.raise_for_status(
        requests_response(200, "OK", "https://x/", "{}")) is None
    assert net.raise_for_status(
        requests_response(302, "Found", "https://x/", "")) is None


def test_raise_for_status_attaches_the_response():
    # callers branch on the status (net's own 404 check, the RETRY_STATUS
    # branch), so the response must ride along on the exception
    resp = requests_response(500, "Server Error", "https://x/", "boom")
    with pytest.raises(requests.HTTPError) as exc:
        net.raise_for_status(resp)
    assert exc.value.response is resp


def test_describe_response_truncates_a_gateway_html_page():
    # a gateway in front of the endpoint can answer with a whole HTML page, which
    # must not swamp the traceback the description exists to clarify
    resp = requests_response(502, "Bad Gateway", "https://gateway.example/",
                             "<html>" + "x" * 9000 + "</html>")
    described = net.describe_response(resp, body_chars=600)
    assert len(described) < 600 + 300
    assert "more chars]" in described


# --------------------------------------------------------------------------
# AIA chain completion (`mount_aia_chain`) -- what makes it safe
# --------------------------------------------------------------------------

def selfsigned(common_name):
    """A self-signed CA -- what an attacker who controls the plain-HTTP
    caIssuers fetch would substitute for the real intermediate."""
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, common_name)])
    now = datetime.datetime.now(datetime.UTC)
    return key, (x509.CertificateBuilder()
                 .subject_name(name).issuer_name(name)
                 .public_key(key.public_key()).serial_number(1)
                 .not_valid_before(now)
                 .not_valid_after(now + datetime.timedelta(days=1))
                 .add_extension(x509.BasicConstraints(ca=True, path_length=None),
                                critical=True)
                 .sign(key, hashes.SHA256()))


def issued_by(issuer_key, issuer_cert, common_name):
    key = ec.generate_private_key(ec.SECP256R1())
    now = datetime.datetime.now(datetime.UTC)
    return key, (x509.CertificateBuilder()
                 .subject_name(x509.Name(
                     [x509.NameAttribute(NameOID.COMMON_NAME, common_name)]))
                 .issuer_name(issuer_cert.subject)
                 .public_key(key.public_key()).serial_number(2)
                 .not_valid_before(now)
                 .not_valid_after(now + datetime.timedelta(days=1))
                 .sign(issuer_key, hashes.SHA256()))


def test_anchored_rejects_a_certificate_no_trusted_root_signed():
    """The terminator check. A `cafile` entry is a *trust anchor*, so appending
    an unverified AIA-fetched certificate to certifi's bundle would trust it
    outright -- an attacker's self-signed CA included. `_anchored` is what stops
    the walk only on a certificate a real root demonstrably signed."""
    _key, evil = selfsigned("EVIL-CA")
    assert net._anchored(evil) is False


def test_the_trusted_roots_leave_out_a_root_cryptography_refuses():
    # certifi carries six roots with serial number 0; loading them must not
    # warn (a later cryptography raises instead), and ISRG Root X1 -- where
    # lifos's chain ends -- is still a terminator
    net._trusted_roots.cache_clear()
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        roots = net._trusted_roots()
    names = {name.rfc4514_string() for name in roots}
    assert "CN=ISRG Root X1,O=Internet Security Research Group,C=US" in names
    assert not any("Go Daddy Root Certificate Authority - G2" in n for n in names)
    assert all(r.serial_number > 0 for group in roots.values() for r in group)


def serves(certificate):
    """A session answering every request with `certificate` -- the plain-HTTP
    caIssuers fetch, with the bytes an attacker on that path would choose."""
    class _Session:
        def request(self, _method, _url, **_kwargs):
            resp = requests.Response()
            resp.status_code = 200
            resp._content = certificate.public_bytes(serialization.Encoding.DER)
            resp.url = "http://evil.example/ca"
            return resp
    return _Session()


def test_omitted_chain_refuses_an_issuer_naming_itself_the_real_one():
    """The signature check, which is the one that matters.

    The caIssuers URL is named by a certificate read over a deliberately
    unverified connection and is fetched over plain HTTP, so an attacker on that
    path chooses the bytes -- and chooses the *name* on them too. A forgery
    carrying the real issuer's DN gets past every name comparison and is stopped
    only by the signature not verifying against its key."""
    real_key, real = selfsigned("Real Intermediate")
    _leaf_key, leaf = issued_by(real_key, real, "victim.example")
    # same subject name as the issuer the leaf really has, a different key
    _evil_key, evil = selfsigned("Real Intermediate")
    assert evil.subject == leaf.issuer          # the name check would pass ...
    with mock.patch.object(net, "_ca_issuers_url",
                           return_value="http://evil.example/ca"), \
            mock.patch.object(net, "_aia_target", side_effect=lambda url: url), \
            pytest.raises(InvalidSignature):    # ... the signature does not
        net._omitted_chain(leaf, serves(evil), 5)


def test_omitted_chain_refuses_an_issuer_for_another_certificate_entirely():
    """The cheaper half of the same check: a substituted certificate that does
    not even claim to be the leaf's issuer."""
    _evil_key, evil = selfsigned("EVIL-CA")
    _leaf_key, leaf = selfsigned("victim.example")
    with mock.patch.object(net, "_ca_issuers_url",
                           return_value="http://evil.example/ca"), \
            mock.patch.object(net, "_aia_target", side_effect=lambda url: url), \
            pytest.raises(ValueError):
        net._omitted_chain(leaf, serves(evil), 5)


def test_omitted_chain_gives_up_rather_than_following_a_loop():
    """A self-issued certificate served at its own caIssuers URL would otherwise
    be walked forever; the bound is what stops a malicious or looping AIA
    graph."""
    key, ca = selfsigned("LOOP-CA")
    _leaf_key, leaf = issued_by(key, ca, "victim.example")
    with mock.patch.object(net, "_ca_issuers_url",
                           return_value="http://loop.example/ca"), \
            mock.patch.object(net, "_aia_target", side_effect=lambda url: url), \
            pytest.raises(ValueError, match="does not reach a trusted root"):
        net._omitted_chain(leaf, serves(ca), 5)


def test_omitted_chain_stops_at_an_anchored_certificate():
    """A leaf whose issuer is already a trust anchor needs no completion at all,
    and must not send a request to find that out."""
    class _Refuses:
        def request(self, *_a, **_kw):
            raise AssertionError("fetched an issuer for an anchored leaf")

    _key, leaf = selfsigned("anchored.example")
    with mock.patch.object(net, "_anchored", return_value=True):
        assert net._omitted_chain(leaf, _Refuses(), 5) == []


# --------------------------------------------------------------------------
# robots.txt Crawl-delay
# --------------------------------------------------------------------------

ROBOTS = """\
User-agent: *
Disallow: /search
Crawl-delay: 10

User-agent: BadBot
Disallow: /
"""


def test_crawl_delay_reads_the_star_group():
    assert net.parse_crawl_delay(ROBOTS, net.HARVESTER_UA) == 10.0


def test_a_group_naming_us_outranks_the_star_group():
    """A host that asks 10 seconds of everyone and 1 of us means 1."""
    robots = ("User-agent: *\nCrawl-delay: 10\n\n"
              "User-agent: lagen.nu\nCrawl-delay: 1\n")
    assert net.parse_crawl_delay(robots, net.HARVESTER_UA) == 1.0
    # ... and a group naming somebody else does not apply to us
    other = ("User-agent: *\nCrawl-delay: 10\n\n"
             "User-agent: Googlebot\nCrawl-delay: 1\n")
    assert net.parse_crawl_delay(other, net.HARVESTER_UA) == 10.0


def test_several_agents_share_one_group():
    robots = "User-agent: A\nUser-agent: lagen.nu\nCrawl-delay: 3\n"
    assert net.parse_crawl_delay(robots, net.HARVESTER_UA) == 3.0


def test_no_crawl_delay_is_no_delay():
    """Absent, malformed and commented-out all mean the host asked for
    nothing -- we do not invent a rate it never stated."""
    assert net.parse_crawl_delay("User-agent: *\nDisallow: /x\n", "x") is None
    assert net.parse_crawl_delay("User-agent: *\nCrawl-delay: soon\n", "x") is None
    assert net.parse_crawl_delay("# Crawl-delay: 10\n", "x") is None
    assert net.parse_crawl_delay("", "x") is None


def test_crawl_delay_paces_requests_to_one_host(monkeypatch):
    """The host's rate is a floor on the source's own delay, applied on the
    request itself -- some thirty sync functions thread their own `delay` down
    to their own sleep, and a rule added to any of them is one the next
    harvester forgets."""
    slept = []
    monkeypatch.setattr(net.time, "sleep", slept.append)
    clock = iter([0.0, 0.0, 0.0, 0.0, 0.0, 0.0])
    monkeypatch.setattr(net.time, "monotonic", lambda: next(clock, 0.0))

    class Session:
        headers = {"User-Agent": net.HARVESTER_UA}
        seen = []

        def request(self, _method, url, **_kwargs):
            self.seen.append(url)
            resp = requests.Response()
            resp.status_code = 200
            resp._content = ROBOTS.encode() if url.endswith("robots.txt") else b"x"
            return resp

    session = Session()
    net.request(session, "GET", "https://example.invalid/a")
    net.request(session, "GET", "https://example.invalid/b")
    # robots.txt is read once for the host, not once per request
    assert session.seen.count("https://example.invalid/robots.txt") == 1
    # the first request pays nothing, the second waits out the host's 10 s
    assert slept == [10.0]


def test_a_host_asking_nothing_is_not_paced(monkeypatch):
    slept = []
    monkeypatch.setattr(net.time, "sleep", slept.append)

    class Session:
        headers = {"User-Agent": net.HARVESTER_UA}

        def request(self, _method, url, **_kwargs):
            resp = requests.Response()
            resp.status_code = 404 if url.endswith("robots.txt") else 200
            resp._content = b"x"
            return resp

    session = Session()
    net.request(session, "GET", "https://nothing.invalid/a")
    net.request(session, "GET", "https://nothing.invalid/b")
    assert slept == []


def test_an_unread_robots_txt_is_not_consent(monkeypatch):
    """A host we failed to ask is not a host that said yes. Recording the
    failure as "asks for nothing" let one connection blip on the first request
    of a long harvest drop the whole run back to the source's own delay."""
    slept = []
    monkeypatch.setattr(net.time, "sleep", slept.append)

    class Session:
        headers = {"User-Agent": net.HARVESTER_UA}

        def request(self, _method, url, **_kwargs):
            if url.endswith("robots.txt"):
                raise requests.ConnectionError("refused")
            resp = requests.Response()
            resp.status_code = 200
            resp._content = b"x"
            return resp

    session = Session()
    net.request(session, "GET", "https://unread.invalid/a")
    net.request(session, "GET", "https://unread.invalid/b")
    # the wait is measured against a real clock, so it is the delay less the
    # microseconds the first request took
    assert slept == [pytest.approx(net.UNREAD_ROBOTS_DELAY, abs=0.01)]
    # the failure is not remembered as an answer: the host is asked again, and
    # the run picks up the real rate the moment its robots.txt comes back
    assert "unread.invalid" not in net._CRAWL_DELAY
    session.answers = True
    assert net.crawl_delay(session, "https://unread.invalid/c") == \
        net.UNREAD_ROBOTS_DELAY


def test_pace_refuses_to_sleep_through_a_budgeted_deadline(monkeypatch):
    """`lib.harvest` sets a session deadline to bound what one blocked fetch can
    burn. A crawl-delay that reaches past it must stop the walk, not sleep
    through the budget and issue the request late."""
    monkeypatch.setattr(net.time, "sleep",
                        lambda _s: pytest.fail("slept past the deadline"))

    class Session:
        headers = {"User-Agent": net.HARVESTER_UA}
        deadline = net.time.monotonic() + 1.0

        def request(self, _method, url, **_kwargs):
            resp = requests.Response()
            resp.status_code = 200
            resp._content = ROBOTS.encode() if url.endswith("robots.txt") else b"x"
            return resp

    session = Session()
    net.request(session, "GET", "https://slow.invalid/a")      # the first is free
    with pytest.raises(net.BudgetExceeded, match="crawl-delay"):
        net.request(session, "GET", "https://slow.invalid/b")


def test_a_browser_user_agent_does_not_answer_to_chrome():
    """Several harvesters here send `BROWSER_UA`. A substring test over the
    whole header read a group named Chrome, Safari, Gecko or Linux as naming
    us, which is another crawler's terms."""
    robots = ("User-agent: *\nCrawl-delay: 10\n\n"
              "User-agent: Chrome\nCrawl-delay: 0.1\n")
    assert net.parse_crawl_delay(robots, net.BROWSER_UA) == 10.0
    # ... and the group that really does name that product still applies
    assert net.parse_crawl_delay(
        "User-agent: *\nCrawl-delay: 10\n\nUser-agent: Mozilla\nCrawl-delay: 1\n",
        net.BROWSER_UA) == 1.0


# --------------------------------------------------------------------------
# the non-standard throttle codes a WAF invents
# --------------------------------------------------------------------------

class _ThrottledSession:
    """A host whose robots.txt asks for nothing (a 404) and whose pages
    answer a rate-limited client with the WAF's own status."""
    headers = {"User-Agent": net.HARVESTER_UA}
    status = 466          # the one the Juridisk Publikation host answers with

    def __init__(self):
        self.calls = 0

    def request(self, _method, url, **_kwargs):
        self.calls += 1
        resp = requests.Response()
        if url.endswith("robots.txt"):
            resp.status_code = 404
        else:
            resp.status_code = self.status
        resp._content = b"x"
        return resp


def test_a_nonstandard_throttle_status_is_ridden_out(monkeypatch):
    """A WAF may answer a rate-limited client with a status no standard has,
    and the code for it belongs in the retry table like any other throttle:
    the fetch waits its backoff and goes back, and the source never needs its
    own local fetch wrapper to ride the block out."""
    slept = []
    monkeypatch.setattr(net.time, "sleep", slept.append)

    class Session(_ThrottledSession):
        status = 466

        def request(self, method, url, **kwargs):
            # the block lifts after the first attempt
            if url.endswith("robots.txt") or self.calls >= 1:
                resp = requests.Response()
                resp.status_code = 200
                resp._content = b"x"
                return resp
            return super().request(method, url, **kwargs)

    session = Session()
    resp = net.request(session, "GET", "https://wafed.invalid/a")
    assert resp.status_code == 200
    # the one blocked attempt waited its backoff (2 s, no Retry-After sent)
    assert slept == [2.0]


def test_a_nonstandard_throttle_that_outlives_the_retries_raises(monkeypatch):
    monkeypatch.setattr(net.time, "sleep", lambda _s: None)
    with pytest.raises(requests.exceptions.HTTPError):
        net.request(_ThrottledSession(), "GET",
                    "https://wafed.invalid/a", retries=2)


def test_a_declared_content_length_over_the_ceiling_is_refused_unread():
    class Response:
        status_code = 200
        url = "https://example.invalid/bulk"
        headers = {"content-length": str(64 * 1024 * 1024)}

        def close(self):
            pass

        def raise_for_status(self):
            raise AssertionError("the body must be refused before this")

    class Session:
        def request(self, method, url, **kwargs):
            return Response()

    with pytest.raises(net.ResponseTooLarge, match="declares"):
        net.request(Session(), "GET", "https://example.invalid/bulk",
                    max_bytes=1024)


def test_a_body_without_a_content_length_is_stopped_while_it_arrives():
    closed = []

    class Response:
        status_code = 200
        url = "https://example.invalid/endless"
        headers: dict[str, str] = {}

        def close(self):
            closed.append(True)

        def iter_content(self, chunk):
            while True:
                yield b"x" * chunk

        def raise_for_status(self):
            raise AssertionError("the body must be refused before this")

    with pytest.raises(net.ResponseTooLarge, match="more than"):
        net._enforce_size(Response(), 4096, True)
    assert closed


def test_an_aia_url_pointing_at_link_local_metadata_is_refused_unfetched():
    """The caIssuers URL comes out of an unverified certificate, so the server
    chooses it. A cloud metadata address, a loopback port or anything else off
    the public internet must be refused before the request goes out."""
    class _Refuses:
        def request(self, *_a, **_kw):
            raise AssertionError("made a request for a private AIA address")

    _key, leaf = selfsigned("victim.example")
    for url in ("http://169.254.169.254/latest/meta-data/",
                "http://127.0.0.1:8000/ca", "http://localhost/ca"):
        with mock.patch.object(net, "_ca_issuers_url", return_value=url), \
                pytest.raises(ValueError, match="not a public address"):
            net._omitted_chain(leaf, _Refuses(), 5)


def test_an_aia_url_with_a_non_http_scheme_is_refused():
    _key, leaf = selfsigned("victim.example")
    with mock.patch.object(net, "_ca_issuers_url",
                           return_value="file:///etc/ssl/cert.pem"), \
            pytest.raises(ValueError, match="not http"):
        net._omitted_chain(leaf, None, 5)


@pytest.mark.parametrize("value, seconds", [
    ("5", 5), ("0.000", 0), ("1.5", 1.5), ("-3", 0),
    ("soon", 0), ("inf", 0), ("nan", 0),      # not a time: back to the backoff
])
def test_a_retry_after_urllib3_would_refuse_is_read_or_ignored(value, seconds):
    assert net._RETRY.parse_retry_after(value) == seconds


@pytest.mark.parametrize("session", [net.make_session("test"),
                                     net.make_http2_session("test")])
def test_only_the_connection_wait_is_capped(session):
    """180 s is how long a large PDF may take to arrive, not how long a dead
    host gets to accept a connection."""
    timeout = net._transport_timeout(session, 180)
    if isinstance(timeout, httpx.Timeout):
        timeout = timeout.connect, timeout.read
    assert timeout == (net.CONNECT_TIMEOUT, 180)


def test_a_host_that_is_down_is_tried_once_per_attempt(monkeypatch):
    """The session's own retries used to multiply `request`'s: 5 x 6 tries of
    60 s each, 31 minutes for one request (kkvdomar, 2026-12-25)."""
    waits = []

    def dead(address, timeout, *args, **kwargs):
        waits.append(timeout)
        raise TimeoutError("timed out")
    monkeypatch.setattr(urllib3.util.connection, "create_connection", dead)
    monkeypatch.setattr(net, "pace", lambda session, url: None)
    monkeypatch.setattr(net.time, "sleep", lambda seconds: None)
    with pytest.raises(requests.exceptions.ConnectTimeout):
        net.request(net.make_session("test"), "POST", "http://down.example/",
                    timeout=60)
    assert waits == [net.CONNECT_TIMEOUT] * net.RETRIES


class _Upstream(http.server.BaseHTTPRequestHandler):
    """A host that answers once with 503 and `Retry-After: 0.000`, then with
    JSON; and a JSON endpoint that now redirects to an HTML page."""
    hits = []

    def do_GET(self):
        self.hits.append(self.path)
        if self.path == "/robots.txt":
            self.send_response(404)
            self.end_headers()
        elif self.path == "/api" and self.hits.count("/api") == 1:
            self.send_response(503)
            self.send_header("Retry-After", "0.000")
            self.end_headers()
        elif self.path == "/api":
            self._send(b'{"ok": true}', "application/json")
        elif self.path == "/moved":
            self.send_response(301)
            self.send_header("Location", "/portal")
            self.end_headers()
        else:
            self._send(b"<html>portal</html>", "text/html")

    def _send(self, body, content_type):
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


@pytest.fixture
def upstream():
    _Upstream.hits = []
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Upstream)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield "http://127.0.0.1:%d" % server.server_address[1]
    server.shutdown()


def test_a_decimal_retry_after_is_retried_not_raised(upstream):
    # retries=1: request()'s own loop cannot step in, so the transport's retry
    # has to read the header -- urllib3 alone raised InvalidHeader on it
    session = net.open_session(net.Transport())
    assert net.request(session, "GET", upstream + "/api", parse_json=True,
                       retries=1) == {"ok": True}
    assert _Upstream.hits.count("/api") == 2


def test_a_json_endpoint_redirected_to_a_page_fails_at_once_and_says_where(upstream):
    # the Council of Europe's treaty service did this from 2026-10-03: every
    # call answered 301 to the portal, and the downloader retried six times
    # before raising a JSON parse error that named neither
    session = net.open_session(net.Transport())
    with pytest.raises(net.UpstreamChanged, match=r"redirected \(301\) to .*/portal.*text/html"):
        net.request(session, "GET", upstream + "/moved", parse_json=True)
    assert _Upstream.hits.count("/moved") == 1
