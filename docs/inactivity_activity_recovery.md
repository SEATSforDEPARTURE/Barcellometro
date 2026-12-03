# Recupero attività prima della moderazione inattivi

Il MAIN di Barcellometro verifica lo storico Discord prima di classificare i membri per inattività e prima di inviare reminder, applicare regressioni di ruolo, kick o tempban conseguenti a kick per inattività. Non dipende da `backfill_enabled` né dall'ultimo evento globale. I worker vocali non avviano questa procedura.

## Finestra e dati

- La finestra è il massimo tra `inactive_days` e `window_days` delle policy di base, per ruolo e di regressione abilitate, e la durata del grace. Si aggiunge una sovrapposizione di cinque minuti per i confini temporali.
- Si interrogano **i canali del server abilitati all'ingestione** nella tabella `channels` (inclusi i thread se abilitati come canali). Non viene esteso implicitamente il monitoraggio ai canali disabilitati. Il bot deve poter visualizzare il canale e leggere la cronologia.
- Il primo controllo senza checkpoint valido recupera tutta la finestra. Dopo il primo recupero, ogni canale ha un checkpoint persistente indipendente: il recupero riparte dal suo ultimo estremo verificato, con sovrapposizione, anche dopo un riavvio. Se si amplia la policy o manca una copertura valida, il canale viene riesaminato dalla nuova data di inizio. Le scritture avvengono in batch da 100 messaggi.
- Le nuove tabelle SQLite `inactivity_activity_history` e `inactivity_activity_checkpoints` sono create automaticamente all'avvio senza cancellare o riscrivere il database esistente. La tabella di storico conserva solo ID messaggio, ID server, ID canale, ID autore e timestamp, non testo, allegati o contenuti. Le query della moderazione uniscono questa evidenza ai messaggi ordinari, deduplicando per ID; i messaggi ordinari marcati come cancellati non vengono conteggiati. I messaggi dei bot non vengono recuperati. Lo storico di moderazione viene potato dopo una verifica riuscita alla finestra necessaria (più sovrapposizione), anche se la retention dei contenuti è più breve. Se la verifica non riesce o il servizio è disabilitato, la potatura specifica attende una verifica riuscita. Non eliminare manualmente i metadati senza rimuovere anche i relativi checkpoint.
- Non vengono emessi eventi `message.create`, non si attivano trigger, non si assegnano punti/AURA e non vengono importati i contenuti per gli altri report. Il backfill generale rimane separato e invariato.

## Sicurezza delle azioni

- La moderazione non si sblocca se anche un solo canale abilitato non è verificabile, se Discord è disconnesso, se la finestra è invalida o se una scrittura/lettura SQLite fallisce durante il recupero. Il checkpoint del singolo canale avanza solo dopo una lettura completa e commit dei metadati; i canali già verificati non devono ripetere l'intera finestra. Il MAIN riprova al prossimo controllo configurato (oppure al comando manuale).
- Un recupero lungo può effettuare fino a due passaggi incrementali aggiuntivi per raggiungere una finestra recente. Le verifiche molto ravvicinate riusano un risultato per 10 secondi. Una prova non autorizza nuove azioni oltre 5 minuti dal completamento, o dopo una disconnessione/nuova verifica concorrente; il controllo successivo riparte dai checkpoint.
- Ogni azione su un candidato verifica inoltre che non siano stati registrati nuovi messaggi del membro dopo il limite superiore della verifica. Se ha scritto, il candidato viene rinviato al prossimo controllo. Non esiste un'operazione atomica Discord che impedisca in assoluto una scrittura esattamente contemporanea alla richiesta di kick.
- Il grace già notificato è utilizzabile solo se lo storico verificato copre il periodo dal reminder. Se la prova non copre il reminder, non si esegue il kick per quel grace e il membro torna eleggibile a un nuovo reminder, rispettando le impostazioni e il cooldown. Se sono emersi messaggi successivi al reminder, non viene usato il vecchio grace per espellere il membro. Restano validi i criteri configurati (OR/AND, numero minimo di messaggi, esenzioni per ruolo, ecc.). Le azioni manuali esplicite dei moderatori non basate sul rilevamento inattivi e gli unban già dovuti non vengono bloccati.

## Collaudo e diagnostica

Il recupero si avvia nel ciclo della moderazione del MAIN anche se l'autokick è disattivato, a condizione che la funzione inattivi sia abilitata. È consigliabile collaudare il primo avvio con autokick disattivato e controllare il resoconto prima di riattivare le espulsioni automatiche.

```bash
sudo journalctl -u barcellometro@main -f | grep --line-buffered 'inactive activity recovery'
```

- `START`: finestra e numero di canali da verificare.
- `CHANNEL OK`: canale verificato; conteggio dei messaggi esaminati (non necessariamente nuovi record).
- `OK`: storico verificato per tutti i canali configurati; la moderazione può rivalutare i membri.
- `BLOCKED`: storico incompleto; nessuna nuova azione inattivi autorizzata. Consultare lo stack trace per identificare canale, permessi, connessione o errore DB. I report inattivi mostrano un avviso anziché una lista vuota; le azioni manuali basate sul report restano protette.

La ricostruzione riguarda soltanto i messaggi ancora disponibili tramite l'API Discord; non recupera messaggi già eliminati, messaggi di canali mai monitorati, chiamate vocali o reazioni storiche. Una cancellazione non osservata mentre il bot era offline può lasciare una prova di attività già registrata: è un limite conservativo (può rinviare una sanzione, non autorizzarne una nuova).
