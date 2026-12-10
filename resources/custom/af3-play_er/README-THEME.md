# PLAY.ER v Arctic Fuse 3

Preset vychází z aktivního profilu AF3 na .100. **POUŽÍT PRESET AF3**
načte 19 uzlů zástupců, pohledy, nastavení rozložení a přenosné nastavení
metadat. Před použitím zazálohuje profil do
`userdata/DATA--PLAY/BACKUPS/AF3-PRESET-…` a změny metadat do
`AF3-METADATA-…` ve stejné složce. Zahrnuje huby, podmenu, Spotlight,
napájecí nabídky a Multisearch. SF-THEME spouští stejný preset ze svého
dialogu úprav skinu.

PLAY.ER spravuje rozložení, widgety, pohledy a přepínače metadat.
SF-THEME spravuje doplňující nastavení vzhledu v `af3-profile/settings.json`
a patche skinu. Plný preset zahrne přibalený vzhled SF-THEME, pokud je
doplněk aktivní. Samostatnou volbu vzhledu v SF-THEME lze použít i bez
PLAY.ER. Patche nadále spravuje dialog SF-THEME. Nastavení se aplikuje
v aktivním profilu Kodi.

Vlastní ikony a úvodní video používají sdílený motiv PLAY-THEME.
Úvodní video má cestu `special://home/media/PLAY-THEME/videoboot/KODI---ALI-ER.mp4`.
Chybí-li soubor nebo má profil jiné funkční video, jeho nastavení zůstane zachované.
Řádek SERVICE STREAM čeká na skupinu SF AutoWidget v cílovém profilu.
Zdroje a playlisty TUBE.ER vyžadují TUBE.ER a příslušná data.

## Úpravy presetu v uživatelském profilu

Zkopírujte jen soubory, které chcete měnit, do
`userdata/DATA--PLAY/AF3-THEME/` a zachovejte jejich názvy.
Podporované soubory jsou uzly `skinvariables-shortcut-*.json` ze šablony,
`SKIN-SETTINGS.JSON`, `VIEWTYPES.JSON` a `METADATA-SETTINGS.JSON`. Vlastní
soubor nahrazuje odpovídající přibalený soubor. Vzhled spravovaný SF-THEME
a přepínače metadat mají vyhrazené vlastní soubory.
V nastavení PLAY.ER pak spusťte **POUŽÍT PRESET AF3**. Samostatná volba
**PŘIDAT HLEDÁNÍ PLAY.ER** použije pouze případnou vlastní šablonu
`skinvariables-shortcut-searchwidgets.json` a sloučí ji se stávajícími zdroji.
Obě akce vyžadují potvrzení v nastavení PLAY.ER. Při startu ani po
aktualizaci skinu PLAY.ER preset nepoužívá automaticky. Skin Variables
sestaví zástupce z už uložených uzlů aktuálního profilu.

## Metadata pro AF3 s PLAY.ER

`METADATA-SETTINGS.JSON` obsahuje přenosné přepínače metadat.
Omezuje doplňování obrázků a metadat od TMDb Helperu. Zdroje widgetů
určují uzly zástupců a při použití této šablony se nemění. TMDb Helper
zůstává dostupný pro ruční použití. Šablona neobsahuje účty, tokeny ani
cesty závislé na stroji.

Pouze změny metadat lze použít v aktivním AF3 příkazem
`RunPlugin(plugin://plugin.video.play_er/?action=apply_af3_metadata)`.
Vlastní verze může být v `userdata/DATA--PLAY/AF3-THEME/METADATA-SETTINGS.JSON`.
Před změnou se uloží pouze dotčené původní hodnoty do
`userdata/DATA--PLAY/BACKUPS/AF3-METADATA-…/`.

## Počet karet

| Sekce | Počty v pořadí šablony |
| --- | --- |
| PLAY.ER | 11, 20, 20, 15, 15, 15, 20 |
| FILMY | 11, 20, 20, 20, 20, 20 |
| SERIÁL | SERVICE STREAM, 15, 15, 20, 20 |
| TUBE.ER | 20, 20, 20 |

Karta TUBE.ER má zapnutý první hudební widget a dva další připravené
pro zapnutí v editoru AF3.
**HUDEBNÍ TIPY** a **VŠECHNY TIPY** používají rychlý zdroj s cache. Karta
**DALŠÍ** otevře zbývající skladby ze stejné cache.

SERVICE STREAM používá skupinu SF AutoWidget z profilu .100. Řádek
vyžaduje SF AutoWidget a stejnou skupinu v cílovém profilu.

Hodnoty jsou kapacity řádků. U řádků PLAY.ER s kartou DALŠÍ
je v URL o jeden titul méně. Nabídka **AF3-WIDGET** čte stejná
URL a popisky. Řádky vypnuté v šabloně zůstávají dostupné v editoru.
Dostupný obsah může být kratší podle zdroje a účtu.

Při změně kapacity nastav `widget_limit` v poli řádku AF3.
U widgetů PLAY.ER s `widget_more=true` nastav limit v URL o jedno
místo níž. Obnov zástupce, aby se změna projevila.

## Karta TUBE.ER

Karta v hubu 1103 potřebuje TUBE.ER 11.00.71 nebo novější. Po použití
presetu ji otevři vedle karet **FILMY** a **SERIÁL**.

- První widget používá široké náhledy Landscape. Dva doporučovací
  widgety používají Ranked a sdílejí cache s kartou **DALŠÍ**.
- Podnabídka vede k vyhledávání, RADIO, hudebním žebříčkům, uloženým
  playlistům a správě serveru. Dřívější playlisty jsou nadále v Knihovně,
  pokud je má daný profil uložené.

Pokud máš vlastní soubory pro hub 1103 v `userdata/DATA--PLAY/AF3-THEME/`,
před použitím porovnej svůj obsah s novou šablonou. Při aplikaci má
vlastní soubor přednost před verzí v balíčku.

## Multisearch

Plný preset obnoví čtyři řádky Multisearch v pořadí **TMDB MOVIES**,
**TMDB TV-SHOW**, **PLAY.ER SERVER** a **TUBE.ER YT-MEDIA**.
Všechny čtyři mají styl Poster. Samostatná volba **PŘIDAT HLEDÁNÍ
PLAY.ER** doplní chybějící řádky a sjednotí známé starší výchozí
popisky. Stávající vlastní popisky, pořadí a nastavení zachová.
