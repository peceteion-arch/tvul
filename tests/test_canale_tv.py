"""Citirea listei de canale care se populează progresiv."""

import asyncio
from types import SimpleNamespace

from playwright.async_api import Error as PlaywrightError
from playwright.async_api import async_playwright

from tvtester.js import JS_READ_CHANNELS
from tvtester.models import Kind
from tvtester.sources import canale_tv

PAGE_URL = "https://site.example/lista"


def rows(count):
    return [{"name": f"Canal {n}", "url": f"https://site.example/embed/{n}"} for n in range(count)]


class Clock:
    """Timp simulat: `sleep` doar avansează ceasul."""

    def __init__(self):
        self.now = 0.0

    def monotonic(self):
        return self.now

    async def sleep(self, seconds):
        self.now += seconds


class Rows:
    """Locator fals: `size(t)` spune câte elemente are pagina la momentul `t`."""

    def __init__(self, clock, size, items=None):
        self.clock, self.size, self.items = clock, size, items
        self.reads = []     # momentele la care s-a citit lista

    @property
    def first(self):
        return self

    async def wait_for(self, **kwargs):
        if not self.size(self.clock.now):
            raise PlaywrightError("timeout")

    async def count(self):
        return self.size(self.clock.now)

    async def evaluate_all(self, script):
        assert script == JS_READ_CHANNELS
        self.reads.append(self.clock.now)
        return self.items if self.items is not None else rows(self.size(self.clock.now))


class Engine(canale_tv.CanaleTvMixin):
    def __init__(self, page):
        self.page, self.events = page, []

    async def _ensure_page(self):
        return self.page

    def _emit(self, kind, message="", data=None):
        self.events.append((kind, message, data))

    def messages(self, kind):
        return [message for k, message, _ in self.events if k == kind]


def read(monkeypatch, size, items=None):
    clock = Clock()
    monkeypatch.setattr(canale_tv, "time", clock)
    monkeypatch.setattr(canale_tv, "asyncio", SimpleNamespace(sleep=clock.sleep))
    locator = Rows(clock, size, items)
    engine = Engine(SimpleNamespace(url=PAGE_URL, locator=lambda selector: locator))
    channels = asyncio.run(engine._read_channels())
    return channels, engine, locator


def test_progressive_list_is_read_completely(monkeypatch):
    def size(t):
        return 30 if t < 0.6 else 65 if t < 1.2 else 89 if t < 2.9 else 105

    channels, engine, locator = read(monkeypatch, size)
    assert len(channels) == 105
    assert locator.reads == [5.0]       # o singură citire, la 2 s după ultima creștere (3,0 s)
    assert not engine.messages(Kind.WARNING)
    assert engine.messages(Kind.STATUS)[-1] == "Canale găsite: 105"


def test_stable_list_is_read_after_the_stability_window(monkeypatch):
    channels, engine, locator = read(monkeypatch, lambda t: 40)
    assert len(channels) == 40 and locator.reads == [2.0]
    assert not engine.messages(Kind.WARNING)


def test_no_artificial_limit_at_105(monkeypatch):
    channels, _, _ = read(monkeypatch, lambda t: 105 if t < 1 else 260)
    assert len(channels) == 260


def test_duplicates_and_invalid_urls_are_counted(monkeypatch):
    urls = ["https://a.example/1", "https://a.example/1", " https://a.example/1 ",
            "http://a.example/2", "", "javascript:alert(1)", "ftp://a.example/3", "/relativ"]
    items = [{"name": "", "url": url} for url in urls]
    channels, engine, _ = read(monkeypatch, lambda t: len(items), items)
    assert [c.url for c in channels] == ["https://a.example/1", "http://a.example/2"]
    assert [c.name for c in channels] == ["1", "2"]
    assert engine.messages(Kind.INFO) == [
        "Lista de canale: elemente HTML=8, URL valide=4, duplicate=2, "
        "URL invalide=4, canale emise=2"
    ]


def test_timeout_reads_what_is_available_and_reports_it(monkeypatch):
    channels, engine, locator = read(monkeypatch, lambda t: 10 + int(t))     # crește mereu
    limit = canale_tv.EMBED_WAIT_MS / 1000
    assert locator.reads == [limit]
    assert len(channels) == 10 + int(limit)
    assert "nu s-a stabilizat" in engine.messages(Kind.WARNING)[0]


def test_missing_list_behaves_as_before(monkeypatch):
    channels, engine, locator = read(monkeypatch, lambda t: 0)
    assert channels == [] and locator.reads == []
    assert "Nu am găsit" in engine.messages(Kind.WARNING)[0]
    assert [data for k, _, data in engine.events if k == Kind.CHANNELS] == [[]]


PROGRESSIVE = """<table id=t></table><script>
let n = 0;
function fill(total) {
  for (; n < total; n++) t.insertRow().innerHTML =
    '<td>Canal ' + n + '</td><td><input class="embed-field" value="https://e.example/' + n + '"></td>';
}
fill(30);
setTimeout(() => fill(65), 500);
setTimeout(() => fill(89), 1000);
setTimeout(() => fill(105), 1500);
</script>"""


def test_progressive_list_in_a_real_browser():
    async def main():
        async with async_playwright() as p:
            try:
                browser = await p.chromium.launch()
            except Exception:  # noqa: BLE001 - fără `playwright install`
                browser = await p.chromium.launch(channel="chrome")
            page = await browser.new_page()
            await page.set_content(PROGRESSIVE)
            channels = await Engine(page)._read_channels()
            await browser.close()
        return channels

    channels = asyncio.run(main())
    assert [c.name for c in channels] == [f"Canal {n}" for n in range(105)]
