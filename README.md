# TV Channel Tester 2.2

Aplicație Tkinter care controlează Google Chrome (prin Playwright), detectează streamurile
`.m3u8` ale canalelor TV și le ține într-un **șablon de playlist cu EPG atașat**.

## Pornire

```
pip install -r requirements.txt     # nu e nevoie de `playwright install`, se folosește Chrome-ul instalat
python -m tvtester                  # sau dublu-click pe run_tvtester.bat
```

## Aspect

Interfața folosește `ttkbootstrap` (opțional, dar recomandat): teme moderne închise și deschise
(Tokyo Night, Catppuccin, Nord, Dracula, Bootstrap Light etc., în funcție de versiunea instalată),
selectabile din colțul dreapta-sus și memorate în `settings.json`. Culorile de stare (OK / mort / blocat)
se corectează automat pentru contrast în fiecare temă. Fără `ttkbootstrap` aplicația pornește la fel,
cu aspect standard Tk. Tot ce ține de aspect e în `tvtester/ui/theme.py`.

## Cum se lucrează

1. **Tester Embed**: «Deschide pagina» → «Citește canalele» → alegi un canal → «DESCHIDE CANAL».
   Streamul detectat se salvează singur în catalog. Canalele necunoscute se adaugă automat.
2. **Playlist** (șablonul tău):
   * `Descarcă EPG`: aduce `https://www.open-epg.com/files/romania1.xml` (cache local, reîmprospătat la pornire dacă are >12 h).
   * `Auto-potrivește EPG`: potrivește doar canalele pe «auto» care nu au un ID valid. Ce ai ales manual nu se atinge niciodată.
   * **Dublu-click pe un canal** → alegi din lista EPG (cu căutare și previzualizare «acum / urmează»).
     Exemplu: `NEWS24` → `Digi 24.ro`. Poți alege și «Fără EPG».
   * `▲ ▼` schimbă ordinea (ordinea din listă = ordinea din playlist), `Grup…` setează `group-title`,
     `Include/Exclude` scoate un canal din export fără să-l șteargă.
   * `Verifică streamurile`: HTTP, fără Chrome, în paralel (manifest → variantă → segment). Stări: OK / mort / blocat / decoy / eroare rețea.
   * `Reîmprospătează cu Chrome`: redeschide pe rând canalele cu stream mort ca să prindă URL-uri noi, apoi le verifică.
   * `Importă M3U…`: aduce canale + streamuri dintr-o listă veche (doar intrările cu referer canale-tv.net).
   * `Exportă playlist…`: scrie M3U-ul cu EPG în antet (`url-tvg`, `x-tvg-url`, `epg-url`).
3. **TvTun** (fără EPG): canalele se adaugă cu butonul **＋** (unul sau mai multe linkuri, câte unul pe linie) și se țin minte în `tvtun.json`.
   * Fiecare canal are **intervalul lui de scanare** (`Opțiuni…`: minute, gol = implicit, `off` = oprit) și, opțional, rezolvarea
     automată a streamurilor pentru primele N programe VOD la fiecare scanare.
   * `Scanează selecția` / `Scanează toate`: scanări manuale, câte un tab odată, cu pauză aleatorie între ele.
   * `Scanare automată`: scanează la interval, cu aceleași reîncercări (max 3, la 1-2 min) și aceleași protecții anti-bot ca la Playlist,
     dar cu buget separat (alt site, alt disjunctor). Un canal LIVE cu stream bun e doar verificat prin HTTP; un tab se deschide doar dacă pică.
   * Lista programelor VOD se vede jos; selectezi programe și apeși `Rezolvă streamurile selectate`, apoi `Exportă VOD selectate (.m3u)`.

## Pauza orară (nimic automat în acest interval)

În antet: comutatorul **Pauză orară** + ora de început și de sfârșit (ora locală, ex. `00:00 – 06:00`; poate trece de miezul nopții,
ex. `22:00 – 06:00`). Se aplică **tuturor operațiilor automate**: verificările și reîmprospătările din Playlist (canale-tv)
și scanările programate din TvTun. În pauză, coloana „Următoarea" arată „pauză orară până la 06:00", iar insigna din antet apare doar cât durează pauza.
La sfârșitul pauzei se reia singur. Ce pornești tu manual (click) rulează oricând. O captură deja pornită la începutul pauzei se termină normal.
Început = sfârșit înseamnă interval gol (fără efect), nu 24 de ore.

## Unde sunt datele

`%LOCALAPPDATA%\TVChannelTester\` (se poate muta cu variabila de mediu `TVTESTER_HOME`):

| Fișier | Conținut |
|---|---|
| `data/channels.json` | șablonul: ordine, nume, EPG, grup (îl poți edita și de mână) |
| `data/streams.json` | ultimul stream per canal + starea verificării (`last_ok`, `last_check`) + planificarea monitorizării |
| `data/tvtun.json` | canalele TvTun: link, interval, ultimul rezultat, programele VOD, planificarea |
| `data/epg.xml` | ultima copie a EPG-ului |
| `settings.json` | URL EPG, opțiuni de export, workeri de verificare |
| `ChromeProfile/` | profilul dedicat Chrome (ca înainte) |

Scrierile sunt atomice, iar un JSON corupt este păstrat ca `*.corrupt-<timestamp>`, nu suprascris.
La prima pornire, `channels.json` și `streams.json` se creează din `tvtester/data/` (seed construit din `lista.m3u`).

## Structura

```
tvtester/
  config.py  settings.py  models.py  util.py  js.py
  browser.py            # asamblează engine-ul (nucleu + mixin-uri + surse)
  engine/               # core (thread, Chrome), sniffer (trafic media), player, antidevtools,
                        # capture (piese comune pentru capturile în tab propriu)
  sources/              # canale_tv.py, tvtun.py: câte un fișier per site
  catalog/              # entries, store (channels/streams.json), tvtun_store (tvtun.json), epg (XMLTV),
                        # m3u_import, monitor (planificator), quiet (pauza orară)
  export/m3u.py         # playlist live + VOD, selecția canalelor exportate
  recheck.py            # verificare HTTP a streamurilor (fără Chrome)
  ui/                   # app.py + tabs/ (embed, tvtun, playlist) + epg_picker + theme (aspect)
                        # + monitor_driver / tvtun_driver (bucla monitorizării per tab)
tools/build_seed.py     # regenerează seed-ul din lista M3U + EPG
tests/                  # pytest (logică, recheck pe server local, UI sub Xvfb)
```

## Cum adaugi un site nou

1. `tvtester/sources/<site>.py`: clasă mixin cu metodele engine specifice (modelul: `canale_tv.py`).
   Dacă ai nevoie de captură specială a traficului, suprascrie `_on_json_response` / `_on_manifest_found` (vezi `tvtun.py`).
2. Adaug-o în `SOURCE_MIXINS` și în moștenirea `BrowserEngine` din `tvtester/browser.py`
   (sursele vin **înaintea** `SnifferMixin` în MRO).
3. Dacă are interfață proprie: `ui/tabs/<site>.py` (derivat din `BaseTab`) + o linie în `ui/tabs/__init__.py`.
   Evenimentele STREAM poartă `activity` ("embed", "tvtun", ...): tabul tău ia doar ce-i aparține.
   Setează `self._reset_session("<site>")` la începutul operației din engine.

## Teste

```
pip install -r requirements-dev.txt
python -m pytest tests -q                    # logică + recheck
xvfb-run -a python -m pytest tests -q        # + interfața (Linux, fără display)
```

Sesiunile reale de Chrome (Playwright) nu sunt acoperite de teste automate: se verifică rulând aplicația.

## Ce s-a schimbat față de scriptul vechi

* O singură clasă gigantică → pachet pe module; `BrowserEngine` compus din mixin-uri (metodele sunt aceleași).
* Interfață nouă: teme, antet cu starea Chrome, tabel cu rânduri alternate și iconițe de stare,
  card cu detaliile canalului selectat (EPG, «acum rulează», stream, verificare).
* Log comun, jos, vizibil din toate taburile (înainte logul TvTun apărea în tabul Tester).
* Streamurile TvTun nu mai pot fi atribuite din greșeală ultimului canal Embed deschis.
* `DEFAULT_EPG_SPECS` (URL-uri `.m3u8` în cod) → `channels.json` + `streams.json`, cu dată de verificare.
* Antetul playlistului are URL-ul complet al EPG-ului (înainte: `romania1.xml`, o cale relativă).
* Blocul de resetare a stării (duplicat în `open_channel` și `scan_tvtun`) → `_reset_session()`.
* Exportul sanitizează numele/URL-urile (un nume cu newline nu mai poate injecta linii în M3U).
