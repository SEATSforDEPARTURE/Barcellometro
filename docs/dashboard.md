# Dashboard Barcellometro — BM-0025a (fondazione corretta)

Base: dev7.4 `f721ca5d39c2871c21abf9238a70114ae672dbd8` (BM-0024). Fonte UI: Overlay Manager 2.0, snapshot CODE `20261203-150623`, `app/static/admin/index/admin.css`, `admin-login.css`, `admin.js` (funzioni `dashboardDefaultThemeForMode`, `dashboardChromaticTheme`, `dashboardSpectrumThemeDefinitions`) e contratti `docs/OM-BACKEND-SETTINGS-SYSTEM-v1.md` / `docs/OM_RULE_CARD_STANDARD_V1.md`.

## Perimetro

- Servizio aiohttp indipendente, bind esclusivo 127.0.0.1:8765; nessuna sessione Discord o worker aggiuntivo.
- Login amministratore singolo, scrypt, hash+salt in file privato, sessioni casuali in RAM 8 ore; logout, origine/Host esatti, rate limit globale 5 tentativi/minuto, cookie HttpOnly/SameSite Strict, Secure con origine HTTPS. Nessuna password di default. Accesso pubblico non configurato.
- Diagnostica read-only su tre unità systemd autorizzate e PostgreSQL, con il gate BM-0024, verifica database/ruolo/schema/ricevuta, timeout e cache 15 s. Non certifica salute gateway Discord; un esito non verificato non implica necessariamente servizio PostgreSQL spento. Nessuna query sui dati utenti e nessuna mutazione. Il pannello resta accessibile se DB o bot sono indisponibili.
- 21 famiglie (storico + 20 Spectrum, secondo il codice effettivo), dark/light: 42 varianti. Palette estratta dalle funzioni pure OM, token statici e contrasto del gradiente storico adeguato. Nessun codice editor o live importato. Preferenze tema/sidebar salvate solo nel browser, anteprima e annullamento nell'inspector.
- Pagine effettive: Panoramica, Servizi e diagnostica, Impostazioni Sistema. Centro Attività iniziale: stato servizi, non log live. Non ci sono menu fittizi o pulsanti di amministrazione che non operano.

## Installazione iniziale (VPS)

Dopo il normale deploy della patch, eseguire come utente `criccy`, dalla root del progetto. Verificare che il percorso del venv e `main.env` corrispondano; il template systemd è impostato su `/home/criccy/Barcellometro2`. Se aiohttp non è già >=3.9, installare la sola dipendenza necessaria nel venv prima dell'avvio; discord.py normalmente la include.

```bash
cd ~/Barcellometro2
.venv/bin/python -c 'import aiohttp; print(aiohttp.__version__)'
# Solo se necessario:
# .venv/bin/python -m pip install 'aiohttp>=3.9,<4'
.venv/bin/python -m app.dashboard.server --set-password
sudo install -m 0644 scripts/barcellometro-dashboard.service /etc/systemd/system/barcellometro-dashboard.service
sudo systemctl daemon-reload
sudo systemctl enable --now barcellometro-dashboard.service
sudo systemctl status barcellometro-dashboard.service --no-pager
```

La password viene chiesta con input nascosto; non scriverla nella shell, nel repository, nei log o in Discord. Il file `~/.config/barcellometro-dashboard/auth.json` (0600) resta fuori dal repository e dagli snapshot del progetto; in caso di ripristino è possibile rigenerarlo con il comando precedente, poi riavviare **solo** il pannello. Dopo cambio password riavviare il servizio per revocare tutte le sessioni e caricare il nuovo hash.

Da Windows, aprire PowerShell e mantenere il tunnel attivo:

```powershell
ssh -N -L 8765:127.0.0.1:8765 criccy@IP_DEL_TUO_VPS
```

Aprire `http://127.0.0.1:8765/admin` nel browser. Non aprire la porta 8765 nel firewall. Per un futuro reverse proxy HTTPS usare un'origine HTTPS esatta (`BM_DASHBOARD_ORIGIN`) e mantenere il bind loopback, conservando Host e Origin; configurazione pubblica, TLS e autorizzazioni non fanno parte di questa patch. Il proxy non deve esporre il servizio prima di una revisione sicurezza dedicata.

## Verifica

```bash
sudo systemctl is-active barcellometro-dashboard.service
sudo journalctl -u barcellometro-dashboard.service -n 50 --no-pager
curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8765/admin/api/status
```

L'ultima risposta deve essere 401 senza login. Controllare login, aggiornamento dati, temi, salvataggio preferenze e logout nel browser. Non fermare servizi o alterare DB in produzione per provare gli errori.

## Deploy / rollback

La patch è additiva eccetto `requirements.txt` (aiohttp esplicitato) e `app/services/database_runtime.py` (probe PostgreSQL read-only nel boundary autorizzato); non cambia il deploy esistente, non registra automaticamente una nuova unità, non modifica schema, marker, bot, plugin o configurazione privata. I tre servizi esistenti conservano la normale pipeline BM-0024. Per future patch del pannello, fino all'integrazione nel deploy, riavviare manualmente `sudo systemctl restart barcellometro-dashboard.service` dopo il deploy riuscito. In caso di rinuncia `sudo systemctl disable --now barcellometro-dashboard.service`, rimuovere soltanto l'unità dal sistema e fare daemon-reload. Non eseguire rollback del database e non cancellare backup.

## Prossime fasi

Prima di esporre scritture, censire tutti i comandi e i file runtime `settings/` (non solo PostgreSQL), identificare precedenze/fallback e aggiornamenti live per ogni dominio; estrarre operazioni dai comandi in servizi condivisi con validazione, permessi, audit e sincronizzazione. No editor arbitrario SQL/JSON/env. Integrare servizio nel deploy, backup e ripristino, healthcheck, log e restart con allowlist/privilegi limitati. Completare i componenti UI, personalizzazione palette, trasparenze, sfondo, temi mensili, tabelle con filtri/paginazione, i18n, Centro Attività completo, quindi le pagine operative.

## Correzione BM-0025a

ZIP sostitutivo completo della BM-0025 rifiutata, da applicare direttamente a BM-0024 (`f721ca5`). Non applicare prima la BM-0025. La diagnostica delega al boundary PostgreSQL già autorizzato; il test architetturale originale non viene modificato. I test HTTP attraversano router e middleware aiohttp in memoria senza server/socket; il test locale del trasporto HTTP resta una verifica manuale dopo deploy. I test del probe simulano driver, configurazione e gate e controllano identità, schema, ricevuta, opzioni read-only e redazione degli errori. Nessun indebolimento della policy di isolamento o della pipeline di deploy.

## BM-0026 — percorso amministrativo canonico

La pagina di login e il pannello sono serviti su `/admin`, asset su `/admin/static/` e API su `/admin/api/`. `/` e `/admin/` reindirizzano a `/admin`; le vecchie API non sono esposte. `BM_DASHBOARD_ORIGIN` rimane l'origine esatta, senza `/admin` (esempio `https://barcellometro.gabbiettadorata.it`). Il reverse proxy inoltra il percorso senza riscriverlo: `reverse_proxy 127.0.0.1:8765`. Il cookie ha un nuovo nome e Path `/admin`; il login cancella il vecchio cookie e occorre autenticarsi di nuovo. Il servizio resta loopback-only. Dopo il deploy riavviare manualmente la dashboard. Nessuna modifica al bot, allo schema, al deploy o alle credenziali.

## BM-0027 — integrazione deploy

Supera l'indicazione di riavvio manuale dopo ogni patch. Il servizio dashboard,
se già attivo, è gestito dal supervisore insieme ai bot, con healthcheck HTTP
locale senza login. Il primo deploy richiede bootstrap e permessi sudoers
mirati: seguire `docs/deploy_barcellometro.md`. Il FULL include unità e drop-in
HTTPS; il file password resta esterno e non viene esportato. Non cambia la
configurazione di Caddy, l'origine HTTPS, il percorso `/admin`, i temi o le API.
La dashboard continua a essere un servizio indipendente.

BM-0027a: sostituisce integralmente BM-0027 non pubblicata. Il controllo RAM prima della suite attende al massimo 30 secondi e riporta i MiB disponibili/richiesti; soglie e guardie in esecuzione invariate. Il bootstrap copia anche i moduli maintenance invariati, evitando self-reexec dovuti a file assenti nel bootstrap. Il limite di emergenza BM_MIN_RAM_MB resta immediato.

BM-0027b: sostituisce integralmente BM-0027/BM-0027a non pubblicate. I test in-process e CLI usano unità/drop-in systemd sintetici in directory temporanee; il FULL fittizio contiene gli stessi file. Le copie del supervisore usate nei test CLI non possono invocare i binari PostgreSQL reali. Nessuna modifica alle verifiche di produzione, alle soglie RAM o al gate PostgreSQL nativo.
