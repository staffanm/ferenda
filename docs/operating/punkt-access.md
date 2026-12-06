# Förslag till begränsad SSH-åtkomst för Punkt

Status: **inte installerat**. Granskning: 2026-12-06.
Staffan har lämnat Punkts publika ED25519-nyckel. Dess beräknade fingeravtryck
stämmer med det angivna: `SHA256:Pb1Bgpsk05ItpUGJ/tXVnVgkHEIg/9TAPM+f8RthMdM`.
Nyckeln finns i `tools/operations/punkt/authorized_keys.proposed`.
Staffan anger status samt omstart av nginx, matomo och ferenda som önskad lista.
Övriga tjänster och cache-rensning ingår inte. Filerna är ännu inte installerade.
Staffan vill även ha `restart ferenda`, efter ett separat skydd mot pågående
skrivning. Skyddet är nu implementerat lokalt. Produktionens äldre image
nekas tills den nya koden och kontrollmonteringen finns där.

## Överlämning till Punkt

Staffan ber Punkt och Codex att sköta samordningen.
Codex har ännu inte kontaktat Punkt. Denna session saknar ett verktyg för
att skicka meddelanden till Punkt. Den interna granskningsassistenten är
en annan agent och har ingen åtkomst till Punkt eller dess privata nycklar.

Punkt kan enligt Staffan inte öppna Codex-tråden
`01a24c0a-6f31-7933-93cc-cda314df1528`, med titeln
**Kartlägg drift och förbered Punkt**. Staffan har fått ett fristående
underlag för vidarebefordran och har lämnat den publika nyckeln i tråden.
Punkt ska behålla den privata nyckeln i sin egen miljö.

Underlaget finns i detta dokument och `tools/operations/punkt/`.
`restart ferenda` har nu ett lokalt implementerat skrivskydd.
Nyckeln är verifierad. Installation och tester på produktionsvärden återstår.
Samordningsuppdraget ger inte Punkt ett fritt skal eller generell sudo.

## Servern kör Docker som root

Jag ansluter med befintlig SSH-åtkomst som `staffan@lagen.nu`.
Jag använder läskommandon. Jag skapar inget konto på servern, startar inte om
någon tjänst och rensar ingen cache. SSH-inloggningen ger vanliga loggposter.

| Kontroll | Observerat på servern |
|---|---|
| Värd | `lagen`, Linux `6.8.0-149-generic` |
| Docker Engine | `29.1.3` |
| Docker-process | PID 1447, användare `root`, `/usr/bin/dockerd -H fd:// …` |
| Docker-context | `default`, `unix:///var/run/docker.sock` |
| Socket | `root:docker`, läge `0660` |
| Docker-lagring | `/mnt/data/docker` |
| Säkerhetsalternativ | AppArmor, seccomp, cgroupns; inget `rootless` |
| Compose-projekt | `ferenda` |
| Compose-fil | `/home/staffan/wds/ferenda/docker-compose.yml` |
| Serverns checkout | `afc77f4db2b4e14b1d5e3e89e76fa18324c8d117` |
| SSH / sudo / Python | OpenSSH `9.6p1`, sudo `1.9.15p5`, Python `3.12.3` |
| Kontot `punkt` | Finns inte vid kontrollen |

Docker kör alltså inte rootless. Att applikationscontainern använder `app`
ändrar inte daemonens behörigheter. Se [Dockers definition av rootless](https://docs.docker.com/engine/security/rootless/).

Produktionsfilen anger nio tjänster. Åtta containrar körs:

| Compose-tjänst | Container | Tillstånd vid kontrollen |
|---|---|---|
| `ferenda` | `ferenda` | running, healthy |
| `ferenda-legacy` | `ferenda-legacy` | running, ingen healthcheck |
| `nginx` | `lagen-nginx` | running, ingen healthcheck |
| `opensearch` | `lagen-opensearch` | running, healthy |
| `matomo` | `ferenda-matomo-1` | running, ingen healthcheck |
| `db` | `ferenda-db-1` | running, ingen healthcheck |
| `certbot` | `ferenda-certbot-1` | running, ingen healthcheck |
| `rsync` | `lagen-rsync` | running, ingen healthcheck |
| `mediawiki` | Ingen container i projektets lista | deklarerad, saknas |

`opensearch` saknar profil. Övriga tjänster har profilen `prod`.
Nginx-konfigurationen på värden kopplar `lagen.nu` till `ferenda` och
`old.lagen.nu` till `ferenda-legacy`. `ferenda.lagen.nu` har en omdirigering.
Nginx publicerar 80/443. Rsync publicerar 873. OpenSearch publicerar bara
9200/9600 på loopback.

Rapporten bygger på serverns filer och Docker-metadata. Serverns filer kan
skilja sig från det lokala arbetsträdet. Deklarerade image-versioner kan också
skilja sig från redan skapade containrar. Förslaget återskapar inga containrar.

## Dessa träd innehåller data som rensningen inte får nå

| Värdsökväg eller volym | Innehåll |
|---|---|
| `/mnt/forstor/ferenda` | korpus, nedladdningar, artefakter, genererade sidor, exporter och körhistorik |
| `/mnt/data/ferenda` | SQLite-katalogen |
| `/mnt/forstor/opensearch` | OpenSearch-indexet; volymen `ferenda_opensearch-data` använder denna bindning |
| `/mnt/forstor/lagen-wiki` | redaktionellt innehåll, rättelser och patchar |
| `/mnt/data/lagen` | äldre webbplatsens data och certifikat |
| `ferenda_db` | MariaDB-data |
| `ferenda_matomo-app` | Matomo, konfiguration och autentiseringsuppgifter |
| certbot-volymer | ACME-tillstånd och certifikat |

Alla backuper, äldre dataträd och övriga volymer ligger utanför rensningsförslaget.
Granskningen gör ingen fullständig inventering av backuper.
Namn som `old`, `tmp` eller `cache` räcker inte för att godkänna borttagning.

Ledigt utrymme vid kontrollen: `/` 5,2 GiB, `/mnt/data` 364 GiB,
`/mnt/forstor` 739 GiB, avrundat enligt `df -h`.
NFS-cacherna ligger inte på rotfilsystemet. Rensning där frigör inte plats på `/`.

## Kommandolistan omfattar fyra åtgärder

| Exakt SSH-kommando | Föreslagen effekt |
|---|---|
| `status` | JSON med tjänsternas tillstånd, healthcheck, antal omstarter, systemlast och sammanfattat diskutrymme |
| `restart nginx` | starta om endast den befintliga nginx-containern |
| `restart matomo` | starta om endast den befintliga Matomo-containern |
| `restart ferenda` | omstart under gemensam spärr; äldre image eller felaktig montering nekas |

De lokala programmen innehåller alla fyra raderna. Ingen rad är aktiverad
på servern. Behörigheterna är fasta i skalet, hjälpprogrammet och sudoers.
Status visar inga loggar, miljövariabler, dokument, databasfrågor eller hemligheter.

Förslaget tillåter högst ett omstartsförsök per tjänst under fem minuter.
Ett lås hindrar samtidiga operationer. Ett misslyckat försök förbrukar också
intervallet. Containern måste redan köras. En saknad eller stoppad container
kräver operatören. Docker får 30 sekunders stopptid.

En omstart kan avbryta pågående anrop. Svaret `restart-command-completed`
betyder att Docker-kommandot slutförs. Det bevisar inte att webbplatsen fungerar.
Nginx och Matomo har ingen healthcheck i de körande containrarna.

### Deploykontrollen återanvänds under en gemensam spärr

`tools/operations/writer_lease.sh` kontrollerar redan skrivlåset inför deploy.
Deployfilen dokumenterar att ett nytt jobb kan starta mellan kontroll och
omstart. Den kontrollen räcker därför inte som ensam spärr.

`lib/restartguard.py` kompletterar det befintliga skrivlåset. Det använder
`/var/lib/ferenda-control/admission.lock` på värdens lokala ext4-filsystem.
Containern ser samma katalog som `/run/ferenda-control`, genom en bindmontering.
Filen ska aldrig ersättas eller tas bort. Alla deltagare måste låsa samma inode.

Pipelinejobb tar ett delat lås innan de tar det befintliga korpuslåset.
Skrivande processpooler registrerar också sina arbetare. Varje skrivare får
ett eget katalognamn under `writers/`. Ett normalt avslut tar bort den egna
registreringen. Ett avbrott lämnar registreringen kvar. Externa skrivprocesser,
bland annat OCR och Git-export, har egna registreringar. Ett externt program
som själv avslutar med felkod är färdigt, och registreringen tas bort.
Registreringen ligger kvar när programmet dödas vid timeout eller när
föräldraprocessen dör.
Det hindrar omstart även om en föräldraprocess dör medan dess barn fortfarande skriver.

Punkts hjälpprogram startar en separat samordnare på värden, som UID 1001
med GID 3362 och utan extra grupper. Samordnaren kör en granskad, rootägd
kopia av `restartguard.py`. Den importerar inget från applikationens checkout.
Den tar exklusivt lås och nekar om en registrering finns kvar.
Därefter skriver den en beständig markering om pågående omstart.

Med spärren kvar kör hjälpprogrammet samma läskontroll av korpuslåset som
deploy använder: `python -m ferenda.lib.writerlock`, inne i containern som
UID 1001:GID 3362. Upptaget eller okänt svar nekar omstarten.
Vid upptaget svar före ett omstartsförsök släpps spärren igen.

Efter ett omstartsförsök släpps spärren först när samma container och image
körs med ny starttid och healthcheck `healthy`. Timeout, dödad samordnare eller
okänd utgång lämnar markeringen kvar. Operatören måste då undersöka tillståndet.
Ingen gammal registrering eller omstartsmarkering återtas automatiskt.

Hjälpprogrammet kräver imageetiketten `nu.lagen.restart-guard=1`, läst från
containerns oföränderliga image-ID. Det kontrollerar också miljövariabeln,
bindmonteringen, lokalt filsystem och filägare. Monteringar som döljer
programkoden eller delar av kontrollkatalogen nekas. Produktionens äldre
image saknar stödet och kan inte startas om genom detta kommando.

Utvecklingsmiljöer utan `FERENDA_CONTROL_DIR` behåller det gamla beteendet.
Om variabeln är satt blir en saknad eller trasig kontrollkatalog ett fel.
Spärren skyddar denna värds container. Det befintliga NFS-låset samordnar
fortfarande korpusjobb mellan datorer. Nya spärrfiler placeras inte på NFS.

Den ordinarie deployvägen använder fortfarande sin tidigare kontroll.
Den kan senare använda samma samordnare för att även stänga sin tidslucka.
Detta arbete ändrar inte GitHub-flödet eller schemalagda deployförsök.

### Vanlig rebuild kan köra om många källor

Spärren ändrar inga parserregler, konverterarargument eller artefaktformat.
Byggsystemet hashberäknar däremot hela hjälpfiler. Ändringen av `pdftext.py`
ändrar parse-nyckeln för 13 källor: dv, forarbete, eurlex, coe, icc, icj,
foreskrift, avg, guidance, lawreview, rs, kkvdomar och remisser.
Även eurlex versions och genereringens kodnyckel ändras.
En vanlig rebuild kan därför köra om dessa steg. Den dokumenterade
nattkörningen med `--ignore-code-changes` ignorerar ändringar av enbart kod.
Ingen rebuild eller driftsättning har körts i detta arbete.

Inte heller `db`, `opensearch`, `certbot`, `rsync`, `mediawiki` eller
`ferenda-legacy` får startas om av detta förslag.

## Kontot får ett eget program som inloggningsskal

Filerna finns i [`tools/operations/punkt/`](../../tools/operations/punkt/).
Ingen av dem är installerad på produktionsvärden.

| Föreslagen installerad fil | Källa | Ägare och läge |
|---|---|---|
| `/usr/local/libexec/punkt-shell` | `punkt-shell` | `root:root`, `0755` |
| `/usr/local/libexec/punkt-ops` | `punkt-ops` | `root:root`, `0755` |
| `/usr/local/libexec/punkt-guard` | `ferenda/lib/restartguard.py` | `root:root`, `0755` |
| `/var/lib/ferenda-control` | kontrollkatalog | `root:root`, `0755` |
| `/var/lib/ferenda-control/admission.lock` | tom vid första installationen | `root:lagen-nfs`, `0660` |
| `/var/lib/ferenda-control/writers` | skrivarregistreringar | `staffan:lagen-nfs`, `0770` |
| `/etc/ssh/sshd_config.d/00-punkt.conf` | `sshd.conf.proposed` | `root:root`, `0644` |
| `/etc/sudoers.d/punkt` | `sudoers.proposed` | `root:root`, `0440` |
| `/etc/ssh/authorized_keys/punkt` | `authorized_keys.proposed`, med verifierad nyckel | `root:root`, `0644` |
| `/etc/punkt/docker/config.json` | innehållet `{}` | `root:root`, `0644` |

Alla överordnade kataloger måste vara rootägda och sakna skrivrätt för Punkt.
Nyckelfilen innehåller en publik nyckel. Punkt måste kunna läsa den eftersom
OpenSSH öppnar användarens nyckelfil med användarens behörigheter.
Se [OpenSSH 9.6-koden](https://raw.githubusercontent.com/openssh/openssh-portable/V_9_6_P1/auth2-pubkey.c).
Kontot får primärgruppen `punkt`, inga extra grupper och ett låst lösenord.
Hemkatalogen `/var/empty/punkt` ägs av `root:root`, läge `0555`.
Inloggningsskalet är `/usr/local/libexec/punkt-shell`, inte ett allmänt skal.
Programmet använder systemets Python med `-I`, utan användarens importvägar
eller Python-miljövariabler. Det läser inga skalprofiler.

SSH-förslaget använder bland annat:

```text
Match User punkt
    AuthenticationMethods publickey
    AuthorizedKeysFile /etc/ssh/authorized_keys/punkt
    ForceCommand /usr/local/libexec/punkt-shell
    DisableForwarding yes
    PermitTunnel no
    PermitTTY no
    PermitUserRC no
Match all
```

Den fullständiga filen stänger också andra autentiseringsvägar och tillit till
globala användarcertifikat. Nyckelraden får endast fasta alternativ:

```text
restrict,command="/usr/local/libexec/punkt-shell" ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAINt1q2fvmHlJjUDnr20vo7HGXR/AhhVwzgz83/rr+NQH punkt@lagen.nu
```

Nyckeln kommer från Staffans meddelande. Lokal kontroll med `ssh-keygen`
ger samma SHA256-fingeravtryck som Staffan anger. Ingen privat nyckel tas emot.
Om Punkt har fasta utgående adresser kan `from="CIDR,…"` läggas till efter beslut.

`ForceCommand` använder kontots skal. Därför kontrollerar det särskilda skalet
både anropsformen och hela `SSH_ORIGINAL_COMMAND`. Det delar inte texten som
skalkod. Extra blanksteg, argument, radbrytningar, SFTP och SCP nekas.
`restrict` och `DisableForwarding` stänger vidarebefordran.
Se [sshd_config](https://man.openbsd.org/sshd_config) och
[nyckelalternativen](https://man.openbsd.org/sshd.8#AUTHORIZED_KEYS_FILE_FORMAT).

Sudoers tillåter bara fyra exakta anrop:

```sudoers
Defaults:punkt env_reset, !setenv
Defaults:punkt secure_path=/usr/sbin:/usr/bin:/sbin:/bin
punkt ALL=(root) NOPASSWD: NOSETENV: /usr/local/libexec/punkt-ops status, /usr/local/libexec/punkt-ops restart nginx, /usr/local/libexec/punkt-ops restart matomo, /usr/local/libexec/punkt-ops restart ferenda
```

Hjälpprogrammet kontrollerar argumenten igen. Det kör `/usr/bin/docker` med
fast socket, fast konfigurationskatalog och en ny miljö. Det läser inte
Compose-filen, `.env`, deployskript eller filer som Staffan kan ändra.
Det väljer containrar med projekt- och tjänsteetiketter, kräver en enda
container per tjänst och använder det fullständiga container-ID:t vid omstart.
En samtidig driftsättning kan därför ge ett fel, men styr inte om omstarten
till en ny container med samma namn.

Punkt får inte Docker-socketen, Docker-gruppen eller generell sudo.
Gränssnittet ger ingen filåtkomst. Det är ingen ändring av befintliga
datakatalogers Unix-rättigheter. Root-hjälpprogrammet har Docker-behörighet;
därför måste dess kod och installation granskas före aktivering.
Begärda operationer och resultat går till journalen med taggen `punkt-ops`.
Sudo och SSH ger också autentiseringsloggar.

## Cache-rensning är ett separat beslut

Serverns kod anger följande som återskapningsbara cacher:

| Exakt värdkatalog | Underlag | Bedömning |
|---|---|---|
| `/mnt/forstor/ferenda/cache/facsimile` | `layout.FACSIMILE`, `facsimile.cached`, `facsimile.evict` | färdiga PNG-filer kan återskapas från käll-PDF |
| `/mnt/forstor/ferenda/cache/pdfexport` | `pdf.cache_dir`, `pdf.cached_render`, `pdf.prune` | färdiga PDF-exporter kan återskapas från publicerade sidor |
| `/mnt/forstor/ferenda/cache/pdfconv` | `layout.PDFCONV`, `pdftext._converted` | konverteringar kan återskapas från käll-PDF; nästa parse blir dyrare |

Rensning innebär mer rendering och långsammare första anrop.
Mtime anger inte säkert senaste läsningen. Gamla filer kan fortfarande användas ofta.
Radera inte katalogerna, låsfiler, temporära filer eller andra filtyper.
`cache/pdfxml` och `cache/packs` finns också. De saknar verifierad producent i
den granskade koden och ingår därför inte i rensningsförslaget.

En metadataläsning ger följande förhandsvisning. Ingen fil tas bort.
Läsningen har en gräns på 35 sekunder per katalog. Storlekarna är logiska GiB.

| Cache | Räknade filer | Räknad storlek | Filer äldre än 30 dygn / storlek | Täckning |
|---|---:|---:|---:|---|
| `pdfexport` | 5 616 | 2,00 | 3 148 / 1,04 GiB | hela katalogen vid läsningen |
| `facsimile` | 242 850 | 42,60 | 203 265 / 34,73 GiB | delmängd, ingen totaluppskattning |
| `pdfconv` | 100 888 | 5,06 | 100 625 / 5,06 GiB | delmängd, ingen totaluppskattning |
| `pdfxml` | 73 | 0,042 | ej kandidatbedömt | hela katalogen vid läsningen |
| `packs` | 2 | 0,022 | ej kandidatbedömt | hela katalogen vid läsningen |

Inga symlänkar eller specialfiler finns bland de räknade filerna.
Det bevisar inget om ej lästa delar. Logisk storlek är inte en garanti för
frigjort diskutrymme. NFS kan också rapportera frigjort utrymme med fördröjning.

Förslag för en senare, separat implementation:

1. Börja med enbart `facsimile` och `pdfexport`. Behåll `pdfconv` tills dess
   kostnad och behov motiverar rensning.
2. Kör en separat arbetare med endast dessa två kataloger monterade.
   Montera aldrig `/mnt/forstor/ferenda`, `/mnt/data`, Docker-socketen,
   index, backuper eller andra datavolymer. Använd en granskad image låst
   med digest, utan nätverk, Linux capabilities eller skrivbart rotfilsystem.
   Använd det befintliga numeriska filägarskapet `1001:3362` för cachefilerna.
3. Fäst de kontrollerade katalogerna som separata monteringar under en
   rootägd sökväg i `/run`. Använd katalogdeskriptorer så att monteringen
   gäller samma inode som kontrollen. Docker får endast dessa fasta
   monteringskällor. En kontroll av en ändringsbar sökväg före Docker-anropet
   räcker inte. Avvisa symlänkar och oväntade underliggande monteringar.
   Använd säkra relativa filoperationer i arbetaren, utan följning av länkar.
4. Förhandsvisa endast färdiga vanliga filer med en hårdlänk, rätt filtyp och
   minst 30 dygns ålder. Visa antal, byte, åldersgräns och ett plan-ID.
   Begränsa varje förslag till exempelvis högst 1 GiB och 1 000 filer.
   Exakta gränser kräver beslut.
5. Spara filernas relativa namn, inode, storlek och ändringstid i en skyddad
   plan hos operatören. Kör borttagning först efter separat godkännande av
   plan-ID:t. Planen gäller högst tio minuter. Kontrollera filerna igen och
   avvisa en ändrad plan. Ta inte emot sökvägar, globs eller Docker-flaggor.
6. Sätt resursgränser och logga antal samt byte som faktiskt tas bort.
   Förhandsvisningen använder skrivskyddade cachemonteringar.

Denna arbetare är inte byggd eller tillåten av SSH-förslaget.
Varken `rm -rf`, Docker prune, volymborttagning, indexrensning eller
borttagning av `.build` ingår. Det finns inget rensningskommando i nyckelns lista.

## Installation får ske först efter beslut

Följande är en arbetsordning för operatören, inte kommandon som denna granskning kör.

`tools/operations/punkt/install.sh` utför steg 2–6 som root, utom deployen av
den nya imagen. Skriptet läser sina filer från sin egen katalog, där också en
kopia av `ferenda/lib/restartguard.py` måste ligga. Det kontrollerar värden
före första ändringen, skriver aldrig över en befintlig `admission.lock` och
installerar nyckeln sist. En andra körning är ofarlig.

1. Punkt-nyckeln är verifierad. Besluta den färdiga kommandolistan.
   Anpassa skalet, hjälpprogrammet, testerna och sudoers tillsammans.
2. Granska root-koden och kontrollera att alla installerade sökvägar saknar
   osäkra länkar och skrivbara föräldrar. Installera programmen och katalogerna
   med ägarskap och lägen enligt tabellen.
   Skapa kontrollkatalogen, skrivarregistret och en tom låsfil med ägarskap enligt
   tabellen. Befintlig låsfil får aldrig skrivas över eller tömmas vid installation.
   Installera den rootägda kopian av `restartguard.py` som `punkt-guard`.
   Första övergången kräver en driftlucka utan pågående eller nya pipelinejobb:
   den äldre imagen använder inte spärren. Bygg och driftsätt sedan den nya
   imagen med kontrollmonteringen och `FERENDA_CONTROL_DIR`. Kontrollera att
   värd och container ser samma inode och att låsning fungerar över gränsen.
3. Skapa kontot med eget numeriskt UID, gruppen `punkt`, låst lösenord,
   hemkatalogen ovan och det särskilda skalet. Ge inga extra grupper.
   Lägg inga hemligheter, användarstyrda miljöfiler eller skrivbara filer där.
4. Kontrollera huvudkonfigurationen och alla SSH-Include-filer.
   Behåll `PermitUserEnvironment no` globalt. Kontrollera PAM och eventuell
   annan sudo-policy för kontot. Den lästa SSH-filen accepterar endast
   `LANG` och `LC_*`. Verifiera att inga Include-filer lägger till bredare
   `AcceptEnv`, särskilt `LD_*`. Python `-I` skyddar inte mot laddarvariabler
   som verkar innan Python startar. Installera den föreslagna SSH-filen och
   sudoers, men aktivera nyckeln sist.
5. Kör som root: `visudo -c`, `sshd -t` och
   `sshd -T -C user=punkt,host=lagen.nu,addr=PUNKT_ADRESS`.
   Kontrollera att den effektiva policyn använder rätt nyckelfil, tvångskommando,
   publiknyckelautentisering och alla spärrar. Kontrollera även `sudo -l -U punkt`.
6. Behåll operatörens SSH-session. Lägg in endast den verifierade nyckeln
   med de fasta alternativen. Ladda om `ssh.service` och testa med Punkt.
   Gör godkända omstartstester i en överenskommen driftlucka.

Efter beslut motsvarar kontoinställningarna följande root-kommandon.
Programmet måste redan finnas. Dessa kommandon har inte körts:

```sh
install -d -o root -g root -m 0555 /var/empty/punkt
useradd --system --user-group --no-create-home --home-dir /var/empty/punkt --shell /usr/local/libexec/punkt-shell punkt
passwd --lock punkt
```

Kontrollkatalogen behöver också förberedas som root före den första deployen.
Följande gäller bara när katalogen ännu inte finns. Avbryt om någon sökväg
redan finns och granska tillståndet. Töm aldrig en befintlig spärr:

```sh
test ! -e /var/lib/ferenda-control
test ! -L /var/lib/ferenda-control
install -d -o root -g root -m 0755 /var/lib/ferenda-control
install -d -o 1001 -g 3362 -m 0770 /var/lib/ferenda-control/writers
install -o root -g 3362 -m 0660 /dev/null /var/lib/ferenda-control/admission.lock
```

Kontrollera sedan installationen med den rootägda hjälpkoden. Kommandot
nedan läser bara Docker-metadata, filägare och monteringar. Det startar inte om:

```sh
python3 -I -c 'import runpy; o = runpy.run_path("/usr/local/libexec/punkt-ops"); o["validate_guard"](o["containers"]()["ferenda"])'
```

Testa att endast de beslutade kommandona fungerar. Kontrollera uttryckligen
att tomt kommando, `id`, skal, kommandokedjor, extra argument, SFTP, SCP,
PTY, TCP-/socket-/agent-/X11-vidarebefordran och tunnel nekas.
Kontrollera att status inte visar hemligheter. Kontrollera omstartsintervallet
och att en otillåten tjänst aldrig påverkas.

Punkt ska verifiera värdnyckeln genom en känd kanal. Värdens publika
ED25519-nyckel har vid kontrollen fingeravtrycket:

```text
SHA256:lzOromHG0W1jsUCIs7fa9nF9xXX1U8TpnYae+UVPGb4
```

388 berörda tester passerar; ett befintligt test hoppas över.
Testerna använder riktiga processer, forkserver-arbetare och fil-lås;
Docker-anropen simuleras. Ruff, ty, lagerkontroll och Compose-validering passerar.
Sudoers-filen passerar lokal
`visudo`-syntaxkontroll. SSH-förslaget är inte fullständigt validerat:
serverns `sudo -n` kräver lösenord, och sshd utan root kan inte läsa värdnycklarna.
Ingen verklig omstart eller anslutning som Punkt har testats.

## Återkalla åtkomsten

Operatören använder sin egen åtkomst. Gör i denna ordning som root:

```sh
rm -f /etc/ssh/authorized_keys/punkt /etc/sudoers.d/punkt
usermod --expiredate 1 --shell /usr/sbin/nologin punkt
loginctl terminate-user punkt
```

Nyckelborttagning spärrar nya autentiseringar. Borttagen sudoers spärrar nya
privilegierade kommandon även från redan autentiserade anslutningar.
Kontots slutdatum och skal ger ytterligare spärrar.
Kontrollera att inga sessioner, sudo-processer eller `punkt-ops`-processer finns kvar.
Avsluta kvarvarande processer efter kontroll av deras PID och ägare.
En redan mottagen Docker-omstart kan slutföras även efter återkallelsen.

Behåll SSH-spärrarna tills kontot är avstängt. Därefter kan operatören ta
bort hjälpprogrammen, kontot och konfigurationsfilerna. Kontrollera SSH och
sudoers före omladdning. Återkallelsen ändrar inga tjänster, datavolymer eller backuper.

## Återställ efter ett osäkert avbrott

Kvarvarande `writers/`-registreringar eller innehåll i `admission.lock` är
avsiktliga spärrar. Kontrollera pipelineprocesser, arbetare, OCR/Git-processer,
deploy och Docker innan något tas bort. Bekräfta att inget gammalt
omstartsförsök kan slutföras senare. Ta ett exklusivt lås på samma låsfil
under återställningen. Ta bara bort granskade registreringar och töm därefter
markeringen i den befintliga filen. Ersätt eller radera aldrig låsfilen.
Punkt får inget kommando för denna återställning.
