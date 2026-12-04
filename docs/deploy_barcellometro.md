# Deploy Barcellometro 2.0

Il progetto operativo rimane `~/Barcellometro2`. Tutti i comandi operano sul branch corrente con upstream `origin/<branch>`. Nessun servizio di altri progetti viene arrestato.

## Comandi

- `./deploy.sh` — verifica il remoto, applica una eventuale ZIP in `BM_patches/`, esegue i test, pubblica il commit e ripristina le istanze precedentemente attive.
- `./deploy.sh --patch nome.zip` — seleziona esplicitamente una patch quando ce ne sono più di una. `./deploy_patch.sh` è un alias.
- `./deploy.sh --start` — stesso deploy, ma al termine avvia main, worker1 e worker2 anche se erano spenti.
- `./deploy.sh --snapshot code` — ZIP dei file versionati in HEAD.
- `./deploy.sh --snapshot full` — rigenera la FULL anche se recente.
- `./deploy.sh --snapshot both` — genera entrambe senza deploy o stop dei bot.
- `bash deploy_update.sh` — alias compatibile con il vecchio script.

Le ZIP patch hanno i file relativi alla root del repository, senza cartella wrapper. Il manifest facoltativo `BM_PATCH.json` può contenere `base_commit` (SHA completo del commit remoto atteso) e `delete` (lista dei file versionati da rimuovere). Non è un file da copiare nel repository. Per evitare collisioni, le patch sono applicate una alla volta, in ordine esplicito quando ce ne sono più di una. Le patch pubblicate finiscono in `BM_patches/applied/`; dopo il superamento dei controlli preliminari, una patch selezionata il cui deploy fallisce prima della pubblicazione confermata viene spostata automaticamente in `BM_patches/failed/`, anche se fallisce il ripristino. Nessun ZIP viene cancellato o sovrascritto dal deploy: i nomi duplicati ricevono un suffisso temporale e un contatore se necessario. I controlli preliminari falliti, la selezione ambigua, gli snapshot e i tentativi senza lock non spostano le patch in attesa. Se il push è ambiguo, verificare il remoto prima di riprovare. Un errore dopo la pubblicazione (ad esempio healthcheck) non riclassifica una patch applicata. Per ritentare esplicitamente, riportare lo ZIP da `failed/` nella cartella `BM_patches/`. Un errore di archiviazione viene segnalato nel log, senza nascondere l’errore originale. Le nuove regole di archiviazione appartengono al supervisore: entrano in vigore dopo il deploy che le installa, oppure già durante un bootstrap esplicito.

## Worker e log (come Overlay Manager)

- `TEST_BATCH_MAX_WORKERS=2 ./deploy.sh` — default 2, limite massimo 4. Impostare 1 su VPS sotto carico; aumentare esplicitamente solo se la RAM lo consente.
- `TEST_MIN_AVAILABLE_MEMORY_MB=3072` — RAM minima prima dell'avvio dei test; `TEST_BATCH_MIN_AVAILABLE_MEMORY_MB=1536` — soglia di arresto.
- `TEST_BATCH_PARALLEL_RESERVE_MB=1000` — margine di ammissione per ogni worker concorrente già attivo.
- `TEST_BATCH_MAX_RSS_MB=4096` — limite RSS del gruppo di ciascun worker; `TEST_BATCH_MAX_SWAP_PERCENT=90` — limite di uso swap.
- `TEST_BATCH_MAX_FILES=100` — limite di file per batch, come OM; impostare `1` per ripristinare l’isolamento per file. Il pool compatibile originario è bilanciato sui worker; le famiglie aggiuntive mantengono l’ordine dichiarato. Una famiglia più grande del limite viene eseguita per file.
- `TEST_BATCH_TIMEOUT_SECONDS=1800` — timeout per batch, come OM; `BM_TEST_TIMEOUT_SEC` mantiene la precedenza per compatibilità. Nessun file test può essere omesso per proseguire il deploy.
- `FOLLOW_LOGS=0 ./deploy.sh` — non seguire il journal; di default il journal delle istanze avviate viene seguito dopo il successo, fuori dal lock. Ctrl+C esce dai log senza arrestare le istanze.
- Il numero di worker pytest non modifica le tre istanze systemd del bot. Per impostazione predefinita i servizi spenti restano spenti; usare `--start` per avviare tutti.

## Snapshot e protezione dati

- CODE: nome timestampato con branch; la precedente passa in `BM_snapshots/old_snapshots/`. Conservazione automatica delle ultime 30 CODE/pre-deploy storiche. Verifica CRC e controllo dei percorsi Git; non è uno scanner universale di credenziali hardcoded.
- FULL: una copia stabile per branch, aggiornata al deploy se assente, incompatibile o più vecchia di 24 ore; una copia recente non viene rigenerata per ogni patch. Creazione preventiva (prima del cambio versione), sostituzione atomica dopo verifica CRC. Contiene dati locali, configurazioni reali, dipendenze congelate e unità systemd base leggibili. È privata (0600), non va caricata su GitHub o condivisa. La FULL non è una copia del sistema operativo e non include `.venv`, `.git`, cache, patch/snapshot, risorse o configurazioni esterne al progetto, né i drop-in systemd. Il ripristino è manuale e va collaudato su una directory separata prima della produzione.
- PostgreSQL è obbligatorio per la FULL: dump custom verificato e manifest. Eventuali vecchi archivi SQLite presenti nel progetto vengono copiati coerentemente tramite Backup API, non selezionati come backend. I sidecar sconosciuti bloccano la FULL; nessun archivio storico viene cancellato.
- Riserva disco predefinita 4096 MiB (`BM_DISK_RESERVE_MB`), RAM minima disponibile 1024 MiB (`BM_MIN_RAM_MB`), timeout per batch 1800 s (`TEST_BATCH_TIMEOUT_SECONDS`, override `BM_TEST_TIMEOUT_SEC`). Una FULL non riuscita blocca il deploy quando richiesta. Nessun timer installato; la cadenza si verifica al deploy.

## Sequenza e recupero

Dopo i controlli preliminari di Git locale e disco, il deploy arresta le sole istanze Barcellometro attive e verifica che tutte le unità siano ferme **prima** di fetch, applicazione patch e pytest. Le verifiche RAM avvengono a servizi spenti. Non vengono sospesi servizi Overlay Manager o TikTok Recorder. Il candidato viene creato in una worktree temporanea, poi testato in copie separate senza file locali, token o DB di produzione, con HOME e DB_PATH temporanei e rete Python bloccata via audit hook. È un isolamento applicativo, non una sandbox OS: eseguire solo patch fidate.

Il supervisore esegue fino a due worker simultanei per impostazione predefinita (massimo configurabile quattro) con batch di più file realmente eseguiti da un singolo pytest, ma solo per i file compatibili e verificati elencati con SHA256 in `tools/maintenance/bm_batch_safe.json`. I test nuovi, modificati o non ancora verificati restano isolati per file; una modifica al conftest disattiva il raggruppamento fino a nuova verifica. Il batch infrastrutturale `test_bm_deploy.py` resta esclusivo. Ogni batch ha una copia di lavoro, HOME, TMPDIR e DB propri. Il supervisore riduce il parallelismo se manca RAM e controlla RSS dei gruppi di processi, RAM globale e swap. Le durate storiche bilanciano i batch e ne determinano la priorità. Il report `BM_snapshots/pytest-batches-last-success.json` è aggiornato soltanto a suite riuscita; include tempi misurati delle fasi pytest per file, tempo totale attribuito (inclusa una quota dell'overhead del batch) e RSS di picco del batch, non una misurazione RSS separata per ogni file. La verifica della copertura richiede almeno un test raccolto e completamento dei test raccolti per ogni file richiesto; non altera la normale semantica pytest di skip/xfail dei singoli test. Un batch fallito non certifica nessuno dei suoi file; il dettaglio pytest resta nel log. Non viene importato direttamente il runner OM: gli stub globali di BM richiedono isolamento mirato, e la pianificazione avanzata delle onde RAM OM non è ancora portata. Le guardie di sicurezza interrompono subito la procedura. Se non ci sono worker attivi e la memoria è sopra la soglia di arresto ma sotto quella di ammissione, il supervisore attende al massimo 30 secondi e riprende senza perdere i batch già completati; RAM e swap sono ricontrollati ogni 2 secondi. Le dipendenze del venv esistente non vengono aggiornate automaticamente.

Dopo il gate, snapshot preventivi, fast-forward locale, CODE e push. In caso di errore prima della pubblicazione (anche durante fetch, applicazione patch o test), viene tentato il ripristino locale e delle sole istanze precedentemente attive, anche se era stato richiesto `--start`. Se il ripristino del repository non è verificato, le istanze non vengono avviate automaticamente. SIGINT, SIGTERM e SIGHUP seguono i percorsi di recupero quando intercettabili; arresti forzati o perdita di alimentazione non possono garantire il ripristino. In caso di errore di rete durante un push controllare HEAD remoto: il server potrebbe aver accettato il commit prima della perdita di connessione. Dopo la pubblicazione, nessun rollback automatico del database o del codice: un eventuale avvio può avere eseguito migrazioni. Controllare i log e scegliere un recupero esplicito.

```
git status -sb
git log -3 --oneline
sudo systemctl status barcellometro@main barcellometro@worker1 barcellometro@worker2 --no-pager
sudo journalctl -u barcellometro@main -u barcellometro@worker1 -u barcellometro@worker2 -n 100 --no-pager
```

Il controllo di avvio è limitato allo stato systemd dopo 8 secondi: non certifica la connessione Discord né il funzionamento applicativo.

## Log deploy abbinato allo snapshot CODE (BM-0004)

- Ogni esecuzione salva stdout/stderr (anche Git e pytest) in `BM_snapshots/deploy_logs/Barcellometro-2.0-deploy-<timestamp>-<id>.txt`, con intestazione, esito/exit code, HEAD e durata. File privati 0600. Il follow del journal resta fuori dalla cattura e dal lock.
- Il TXT associato ha esattamente lo stem della CODE prodotta dall'esecuzione (es. `Barcellometro-2.0-dev7.4-code-20261203-084534-336353.zip` e `.txt`). Non si seleziona lo ZIP più recente dal disco. Anche in caso di fallimento il supervisore crea una nuova CODE del commit HEAD effettivo dopo il ripristino (non del candidato rifiutato), con TXT omonimo; se la CODE del tentativo è già coerente viene riutilizzata. Non sovrascrive i log delle coppie precedenti. Non si crea più `Barcellometro-2.0-deploy-latest.txt`: se mancano il lock, lo spazio o un HEAD valido, resta il log storico univoco. Uno snapshot solo FULL riuscito conserva il solo storico. Un eventuale vecchio fallback viene archiviato alla prima nuova coppia.
- Lo stesso lock esistente protegge la rotazione ZIP/TXT e la pubblicazione atomica del TXT. I TXT seguono i relativi ZIP in `old_snapshots/` e nella retention di 30 archivi storici. Lo storico separato dei log rimane disponibile (nessuna cancellazione automatica).
- Intestazioni, indicatori, righe `[batch-runner] START/PASS/FAIL` e `[deploy-timing]` seguono la presentazione OM. I batch compatibili contengono più file, quelli non verificati restano isolati; le uscite dei batch riusciti sono riassunte, i fail conservano il dettaglio pytest.
- Il TXT può contenere dati locali, traceback o output di comandi: controllarlo prima di condividerlo. Interruzioni forzate del processo o del server possono lasciare un log storico incompleto. La cattura riguarda il deploy, non l'infinito journal dei bot.
- Per acquisire già il log del primo deploy di BM-0004, usare il bootstrap temporaneo con il nuovo `deploy.sh` estratto dalla patch; altrimenti il vecchio processo non può catturare retroattivamente il proprio output. I successivi deploy usano il normale BAT.

## Primo deploy BM-0006

Per usare la nuova sequenza già nel deploy che installa BM-0006, estrarre temporaneamente la patch ed eseguire il suo `deploy.sh` con `BM_PROJECT_DIR` impostato al repository operativo (come il bootstrap BM-0004). Successivamente il BAT ordinario non cambia.

## Sudo non interattivo (BM-0007)

Il deploy non esegue `sudo -v`: usa `sudo -n -- /usr/bin/systemctl` per stop/start e `sudo -n -- /usr/bin/journalctl` per il follow. Richiede autorizzazioni NOPASSWD già configurate per tali comandi (almeno le azioni e le unità necessarie). Se mancano, stop/start falliscono senza chiedere una password; resta valido il recupero dei servizi precedentemente attivi. Il follow del journal è separato dall'esito del deploy. Non modifica sudoers, le unità systemd o le credenziali SSH.

## Famiglie pytest e standardizzazione degli stub (storico BM-0008; superato da BM-0024)

- Il manifest v2 mantiene il pool originale con hash dei file e aggiunge famiglie ordinate, distinte per dipendenze condivise (SQLite fittizio, AI offline, helper puri, SQLite reale, campagne, comandi embed, renderer e riepiloghi). Ogni famiglia è un singolo processo pytest, non una sequenza di subprocess per file. Le famiglie non si mescolano fra loro. La priorità dei batch resta basata sulle durate storiche.
- Gli stub SQLite duplicati dei test di moderazione, eventi membri e greetings usano ora `tests/_sqlite_stub.py`; i test AI/editoriali usano `tests/_ai_test_dependencies.py`. Rimossi stub SQLite incompleti non necessari nei test unitari con database fittizio. I test che verificano aiosqlite reale sono in una famiglia separata. Nessuna modifica al codice applicativo.
- I membri delle famiglie e gli helper dichiarati sono vincolati tramite SHA-256. Se un file o un helper cambia, viene eseguita l'intera famiglia per file separati; una modifica al conftest disabilita tutto il raggruppamento. `TEST_BATCH_MAX_FILES=1` conserva la modalità diagnostica per file.
- Per le nuove famiglie ogni file deve raccogliere ed eseguire con esito PASS esattamente il numero di test rilevato nell'ultimo deploy BM-0007 (commit `b7fdb33`), senza skip o xfail aggiuntivi. Un conteggio diverso produce `COVERAGE MISMATCH` e blocca il deploy; un fail di batch non viene nascosto riprovando automaticamente i singoli file. Il report dell'ultimo successo resta invariato in caso di fallimento. Il pool originario conserva il controllo di copertura precedente.
- Lo snapshot BM-0007 contiene 113 file: con quattro worker e limite 100 il nuovo piano prevede 56 batch invece di 91 (9 famiglie aggiuntive, 44 file). Le famiglie `qualification=local` sono state eseguite localmente (50 test); `vps-pending` identifica i gruppi proposti da collaudare sul VPS con le dipendenze reali. Il normale gate completo deve passare prima del merge/push: non si assume che i gruppi non collaudati siano già certificati.
- Il numero di worker, le soglie RAM/swap, lo stop preventivo delle istanze, il recupero dei servizi in caso di fail e la coppia ZIP/TXT sono invariati. Nessun aggiornamento automatico delle dipendenze.

## Self-reexec supervisionato (BM-0009)

- Dopo fetch e applicazione ZIP nella worktree, prima dei test, confronta SHA-256 di `deploy.sh` e dei componenti Python/shell di `tools/maintenance/` con la pipeline effettivamente avviata (anche da bootstrap temporaneo). Se invariati, il deploy continua normalmente. Il manifest dei batch e gli altri dati di configurazione sono comunque letti dal candidato.
- In caso di differenza, `DEPLOY SELF-REEXEC` esegue il `deploy.sh` candidato in una nuova sessione/interprete, con il protocollo privato `--resume-state` / `--resume-lock-fd` v1. Non è un secondo deploy: non ripete lo stop, il fetch o l'applicazione ZIP. Il nuovo interprete esegue il gate pytest, commit candidato, snapshot, fast-forward e push; il supervisore iniziale mantiene il lock, la cattura stdout/stderr, lo stato iniziale delle istanze, la rimozione della worktree, il rollback e la riattivazione finale. Il FD del lock è condiviso con il processo candidato; non viene esplicitamente sbloccato dal figlio. I checkpoint privati e atomici trasferiscono l'HEAD candidato, lo snapshot CODE esatto e lo stato di pubblicazione al supervisore.
- Il passaggio è monouso (1/1): l'entrypoint di ripresa non entra di nuovo nella procedura di deploy. Verifica protocollo, lock, worktree associata al repository, HEAD e indice. Se la nuova pipeline non implementa il protocollo o manca l'entrypoint, il deploy fallisce senza ripiegare silenziosamente sul runner vecchio. Non modificare incompatibilmente il protocollo senza bootstrap esplicito. Il wrapper `deploy.sh` deve continuare a inoltrare gli argomenti ed eseguire il processo Python con `exec`.
- Le fasi già effettuate (stop/fetch/applicazione patch) e quelle di supervisione (lock/log/ripristino/riavvio) restano del processo iniziale; eventuali modifiche a queste parti diventano operative dall'esecuzione successiva, salvo bootstrap iniziale. Il meccanismo garantisce il runner/gate e la pubblicazione aggiornati nella stessa esecuzione, non la ripetizione retroattiva delle fasi già effettuate.
- Su fallimento prima della pubblicazione resta il recupero del repository e delle sole istanze inizialmente attive; le interruzioni intercettate dal supervisore sono inoltrate al processo candidato prima di pulire la worktree. Rimangono i limiti relativi a SIGKILL, perdita di alimentazione e push con esito remoto ambiguo. Non eseguire patch non fidate: la pipeline candidata è codice eseguibile con gli stessi privilegi del deploy.
- Per installare BM-0009 con il nuovo meccanismo già disponibile, usare un ultimo bootstrap temporaneo con `BM_PROJECT_DIR` e il nuovo `deploy.sh` dalla patch; il BAT non cambia. I deploy successivi non richiedono bootstrap per modifiche compatibili al runner o alla fase candidata. Gli aggiornamenti della supervisione o del protocollo devono invece essere valutati come sopra.

### PostgreSQL operativo (BM-0024)

Il deploy richiede una configurazione PostgreSQL comune alle tre istanze e lo
stato attivo del cutover. Il gate PostgreSQL è sempre obbligatorio, anche se
`BM_POSTGRES_TEST_GATE=0` è ancora presente nella shell. Il cluster dei test è
privato, con dati sintetici, senza credenziali operative e senza accesso a Overlay
Manager. La FULL contiene un dump PostgreSQL in formato custom; una FULL SQLite
storica non viene riutilizzata come backup operativo. I vecchi file SQLite possono
essere inclusi solo come copie storiche coerenti. La FULL PostgreSQL si riutilizza
per massimo 24 ore; `./deploy.sh --snapshot full` forza una nuova FULL.

BM-0024 riqualifica i raggruppamenti tramite hash dei test/helper correnti e i
conteggi del deploy BM-0023. Le famiglie proposte sono soggette al gate reale del
VPS: nessun test fallito o mancante viene ignorato. I 116 test nativi nei 22 moduli
restano separati nel cluster isolato. Nessun cambio a limiti RAM, rollback o log.

## Dashboard nel deploy (BM-0027)

Il supervisore conserva lo stato delle tre istanze bot e di
`barcellometro-dashboard.service`. Se attiva, la dashboard viene fermata prima
dei test e riavviata al termine; viene ripristinata anche in caso di rollback
prima della pubblicazione. Se assente o inattiva non viene installata, abilitata
o avviata automaticamente; `--start` conserva la semantica originaria per i
bot, mantenendo anche la dashboard se era già attiva. Non si interviene su
Caddy, PostgreSQL, Overlay Manager o altre unità.

Il deploy richiede due autorizzazioni sudoers aggiuntive, esatte, oltre a
quelle già presenti per i bot. Da `sudo visudo -f /etc/sudoers.d/barcellometro-dashboard-deploy`:

```
criccy ALL=(root) NOPASSWD: /usr/bin/systemctl stop barcellometro-dashboard.service, /usr/bin/systemctl start barcellometro-dashboard.service
```

Non sostituire le regole già presenti. Il deploy invoca la dashboard separatamente
per non alterare le autorizzazioni esistenti dei tre bot. Il follow automatico
rimane sui bot; il journal dashboard è consultabile separatamente da un utente
abilitato. Non vengono concessi sudo al processo web (NoNewPrivileges resta
attivo), né endpoint di riavvio pubblico.

**Solo prima installazione BM-0027:** usare il nuovo supervisore tramite bootstrap
perché quello BM-0026 non conosce il quarto servizio. Mettere lo ZIP in `BM_patches`,
quindi eseguire dalla root (come criccy, senza sudo):

```bash
cd ~/Barcellometro2
(
  set -euo pipefail
  tmp=$(mktemp -d)
  trap 'rm -rf -- "$tmp"' EXIT
  mkdir -p "$tmp/tools"
  cp -a tools/maintenance "$tmp/tools/maintenance"
  cp deploy.sh "$tmp/deploy.sh"
  unzip -p BM_patches/BM-0027b-dashboard-deploy-isolation.zip tools/maintenance/bm_deploy.py > "$tmp/tools/maintenance/bm_deploy.py"
  BM_PROJECT_DIR="$PWD" bash "$tmp/deploy.sh" --patch BM-0027b-dashboard-deploy-isolation.zip
)
```

Il normale deploy successivo usa `./deploy.sh` come prima. Il gate PostgreSQL,
la suite isolata, i checkpoint, il rollback e la cattura CODE/TXT non cambiano.
Il controllo HTTP locale a fine deploy verifica `/admin` (200, pagina login)
e `/admin/api/status` (401 senza cookie) con Host ricavato da
`BM_DASHBOARD_ORIGIN` nell'override systemd (default loopback). Non apre il
firewall, non prova credenziali, non controlla il certificato pubblico né
certifica Discord o il funzionamento applicativo. Presuppone l'unità standard
con porta 8765 e origine HTTPS nel drop-in come documentato. Un errore dopo
pubblicazione non scatena rollback DB automatico.

Il FULL include l'unità dashboard installata in `/etc/systemd/system` e i
relativi `*.conf` (compreso l'override HTTPS); se mancanti o differenti nel FULL
recente, genera un nuovo FULL, altrimenti resta il limite di 24 ore. Non copia
la configurazione Caddy condivisa né `~/.config/barcellometro-dashboard/auth.json`:
per ripristinare il login rigenerare la password e reinstallare unità/drop-in
manualmente. Il CODE non contiene questi dati privati. Il deploy non copia
né modifica automaticamente unità, drop-in o sudoers.

BM-0027a: sostituisce integralmente BM-0027 non pubblicata. Il controllo RAM prima della suite attende al massimo 30 secondi e riporta i MiB disponibili/richiesti; soglie e guardie in esecuzione invariate. Il bootstrap copia anche i moduli maintenance invariati, evitando self-reexec dovuti a file assenti nel bootstrap. Il limite di emergenza BM_MIN_RAM_MB resta immediato.

BM-0027b: sostituisce integralmente BM-0027/BM-0027a non pubblicate. I test in-process e CLI usano unità/drop-in systemd sintetici in directory temporanee; il FULL fittizio contiene gli stessi file. Le copie del supervisore usate nei test CLI non possono invocare i binari PostgreSQL reali. Nessuna modifica alle verifiche di produzione, alle soglie RAM o al gate PostgreSQL nativo.

BM-0027c: sostituisce integralmente BM-0027/BM-0027a/BM-0027b non pubblicate. Mantiene i fix di isolamento e tutte le soglie RAM/RSS/swap. Attende fino a 30 secondi tra batch quando nessun worker è attivo e la RAM è insufficiente per l’ammissione ma sopra la soglia di emergenza; riprende i batch pendenti solo dopo il recupero. Default due worker, massimo configurabile quattro. Guardia RAM/swap immediata anche durante l’attesa; diagnostica con MiB. Per la prima installazione sono consigliati TEST_BATCH_MAX_WORKERS=1 e TEST_BATCH_MAX_FILES=10 per contenere anche la dimensione dei batch, senza cambiare le soglie.
