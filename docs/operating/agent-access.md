# Agent access to the production host

An agent can operate lagen.nu over SSH with limited rights. The agent logs
in as a dedicated account. It can check the services, restart three of them
and work in a shell inside the `ferenda` container. It gets no shell on the
host, no Docker access and no general sudo.

The account `punkt` on lagen.nu has this access. It was installed on
2026-12-06 and extended to the container shell on 2026-12-09. The files
are in [`tools/operations/punkt/`](../../tools/operations/punkt/).

## What an agent can do

| SSH command | Effect |
|---|---|
| `status` | prints JSON with each service's state, health check result and restart count, the load average and the free disk space |
| `restart nginx` | restarts the running nginx container |
| `restart matomo` | restarts the running Matomo container |
| `restart ferenda` | restarts the running ferenda container, only when no pipeline job writes |
| any other command | runs with `bash -c` in the ferenda container |
| no command | starts `bash` in the ferenda container, which reads commands from stdin |

Examples:

```sh
ssh punkt@lagen.nu status
ssh punkt@lagen.nu 'restart nginx'
ssh punkt@lagen.nu 'lagen all all --ignore-code-changes'
ssh punkt@lagen.nu 'grep -rn "1962:700" /wiki | head'
ssh punkt@lagen.nu < script.sh
```

A command must be exactly `status` or `restart SERVICE` to run as a fixed
command. Any other text goes to the container shell. For example, `status `
with a trailing space runs `bash -c 'status '` in the container, and fails.

### The shell in the ferenda container

The shell runs as the application user `1001:3362` with working directory
`/app`. It has the same rights as the application:

| Path in the container | Content | Access |
|---|---|---|
| `/app` | source code and virtualenv, part of the image | read; a change lasts only until the next restart |
| `/app/site/data` | corpus, downloads, artifacts, generated pages (host `/mnt/forstor/ferenda`) | read and write |
| `/app/catalog` | SQLite catalog (host `/mnt/data/ferenda`) | read and write |
| `/wiki` | editorial content, corrections, patches (host `/mnt/forstor/lagen-wiki`) | read and write |
| `/app/config.yml` | production configuration | read |

The data folders are the production data. A deleted file is gone.

To change code, commit to Git and deploy. The agent gets no write access to
the host checkout `~/wds/ferenda`. That folder holds the compose file and the
deploy scripts. Write access there gives root on the host.

The container drops all Linux capabilities and sets `no-new-privileges`.
The shell cannot reach the host file system, the Docker socket or other
containers' files.

### Long runs

A command takes no operation lock. `lagen` takes its own corpus lock, so two
pipeline runs do not write at the same time. `status` and restarts still
work while a run goes on.

The SSH connection stays open until the command ends. `lagen all all` can
take four hours or more. If the connection breaks, the output is lost.
The process in the container can continue without anyone seeing it.
Send the output of a long job to a log file under `/app/site/data/logs`, for
example `lagen all all > /app/site/data/logs/agent-run.log 2>&1`.

### Why a nightly run failed

- `lagen all runs 3` lists the last three runs. Under each run it lists the
  failures that no later run has healed. A failed download shows as
  `<source>/download/all: <error>`.
- `/app/site/data/.build/errors.json` holds each failure with the tail of
  its traceback.
- The nightly cron writes all output of `lagen all all` to
  `/app/site/data/logs/lagen-nightly.log`. Output from before 2026-12-10 is in
  `~/lagen-nightly.log` on the host, which the agent cannot read.
  `/app/site/data/logs/lagen-nightly-2026-12-10.log` holds the run of that
  night.

### Restarts

- A restart needs a running container. A missing or stopped container needs
  the human operator.
- Each service gets at most one restart attempt per five minutes. A failed
  attempt also uses the five minutes.
- Only one fixed command runs at a time. A second one gets exit code 75.
- Docker gets 30 seconds to stop the container.
- `restart-command-completed` means Docker finished the command. It does
  not prove that the site works. nginx and Matomo have no health check.
- No other service can be restarted: `db`, `opensearch`, `certbot`,
  `rsync`, `mediawiki` and `ferenda-legacy` need the operator.

`restart ferenda` has an extra check, because a restart kills a running
pipeline job:

1. The running image must have the label `nu.lagen.restart-guard=1`, the
   variable `FERENDA_CONTROL_DIR=/run/ferenda-control` and a bind mount of
   `/var/lib/ferenda-control`. An older image is refused.
2. A coordinator on the host takes an exclusive lock on
   `/var/lib/ferenda-control/admission.lock`. It refuses if a writer is
   registered under `writers/`.
3. `python -m ferenda.lib.writerlock` checks the corpus lock in the
   container. A busy or unknown answer refuses the restart.
4. After the restart, the lock is released only when the same container and
   image run again with a new start time and the health check `healthy`.
   A timeout or an unknown result leaves the barrier. The operator must then
   check the state. See [Recover after an interrupted restart](#recover-after-an-interrupted-restart).

Pipeline jobs take a shared lock on the same file before the corpus lock.
Writing worker pools and external writers such as OCR and the Git export
register under `writers/`. A registration stays when a process is killed.
This blocks restarts until the operator checks it.

## What an agent cannot do

- Get a shell on the host, or run commands as another host user.
- Use Docker, the Docker group or sudo for anything but the fixed commands.
- Open a PTY, forward TCP ports, sockets, the SSH agent or X11, or open a tunnel.
- Use SFTP or SCP. To copy a file, pipe it through the shell, for example
  `ssh punkt@lagen.nu 'cat > /app/site/data/x' < x`.
- Change the code that the next deploy builds.
- Clean caches with a dedicated command. Cleaning `cache/facsimile`,
  `cache/pdfexport` or `cache/pdfconv` under `/app/site/data` is possible
  from the shell. These caches can be rebuilt, but a rebuild costs render time.
  Do not remove anything else under `cache/` without the operator.

## How the access works

```
ssh punkt@lagen.nu CMD
  -> sshd: ForceCommand /usr/local/libexec/punkt-shell
  -> punkt-shell: maps CMD to arguments for punkt-ops
  -> sudo -n /usr/local/libexec/punkt-ops ARGS   (root)
  -> /usr/bin/docker ... container restart | container exec
```

| Installed file | Source in `tools/operations/punkt/` | Owner and mode |
|---|---|---|
| `/usr/local/libexec/punkt-shell` | `punkt-shell` | `root:root`, `0755` |
| `/usr/local/libexec/punkt-ops` | `punkt-ops` | `root:root`, `0755` |
| `/usr/local/libexec/punkt-guard` | copy of `ferenda/lib/restartguard.py` | `root:root`, `0755` |
| `/etc/ssh/sshd_config.d/00-punkt.conf` | `sshd.conf.proposed` | `root:root`, `0644` |
| `/etc/sudoers.d/punkt` | `sudoers.proposed` | `root:root`, `0440` |
| `/etc/ssh/authorized_keys/punkt` | `authorized_keys.proposed` | `root:root`, `0644` |
| `/etc/punkt/docker/config.json` | the text `{}` | `root:root`, `0644` |
| `/var/lib/ferenda-control/admission.lock` | empty at install | `root:lagen-nfs`, `0660` |
| `/var/lib/ferenda-control/writers/` | writer registrations | `staffan:lagen-nfs`, `0770` |

The account `punkt` has its own group, no extra groups, a locked password,
the home folder `/var/empty/punkt` (`root:root`, `0555`) and `punkt-shell`
as its login shell.

- **sshd** allows public-key login only, from the one key file. It forces
  `punkt-shell` and turns off forwarding, PTY, tunnels and user rc files.
  `MaxSessions 1` allows one session per connection.
- **The key line** has the options `restrict,command="/usr/local/libexec/punkt-shell"`.
- **punkt-shell** runs with `python3 -I`. It passes the fixed commands as
  fixed arguments, and any other command as one argument to `exec`.
  It runs `sudo` with a fixed environment.
- **sudoers** allows the four fixed commands and `punkt-ops exec` with or
  without one argument, with `env_reset` and `NOSETENV`.
- **punkt-ops** checks the arguments again. It calls `/usr/bin/docker` with
  a fixed socket, an empty config folder and a fixed environment. It selects
  containers by their compose project and service labels, and uses the full
  container ID. It does not read the compose file, `.env` or deploy scripts.
  It logs each request and result to the journal with the tag `punkt-ops`.
- **exec** runs `docker container exec --interactive --user 1001:3362
  --workdir /app CONTAINER /bin/bash [-c CMD]`. Stdin and stdout go
  straight to the SSH connection.

The tests in `test/test_punkt_ops.py` cover the command mapping, the
argument checks, the restart cooldown and the restart guard. Docker calls
are simulated.

## Operator tasks

### Replace the agent's key

The key file holds exactly one key. Check the fingerprint that the agent
gives you:

```sh
ssh-keygen -lf key.pub
```

Put the key in `tools/operations/punkt/authorized_keys.proposed` with the
fixed options, and update `FINGERPRINT` in `install.sh`. Then, as root on
the host:

```sh
install -o root -g root -m 0644 authorized_keys.proposed /etc/ssh/authorized_keys/punkt
ssh-keygen -lf /etc/ssh/authorized_keys/punkt
```

sshd reads the key file at each login. No reload is needed.

Current key: `archer`, `SHA256:nJUItEowobKHNm3p4hHTC/14RF8RsGTkv8/2lVWN6y8`,
installed 2026-12-09.

The agent checks the host key through a known channel. The host ED25519
key has the fingerprint `SHA256:lzOromHG0W1jsUCIs7fa9nF9xXX1U8TpnYae+UVPGb4`.

### Install or update the programs

`tools/operations/punkt/install.sh` installs everything as root. Copy
`ferenda/lib/restartguard.py` next to it as `restartguard.py` first.
The script:

1. Checks the host, the input files, the key fingerprint and the sudoers
   syntax before the first change.
2. Installs the programs and the control folder. It never replaces or
   empties an existing `admission.lock`.
3. Creates the account if it is missing.
4. Installs the sshd and sudoers files. It removes a file again if `sshd -t`,
   the effective policy check or `visudo -c` fails.
5. Runs `punkt-ops status` as a read-only test.
6. Installs the key last and reloads `ssh.service`.

A second run is safe. Keep your own SSH session open until the end.

To check the restart guard setup without a restart:

```sh
python3 -I -c 'import runpy; o = runpy.run_path("/usr/local/libexec/punkt-ops"); o["validate_guard"](o["containers"]()["ferenda"])'
```

To change what an agent can do, change `punkt-shell`, `punkt-ops`,
`sudoers.proposed` and the tests together.

### Revoke the access

As root, in this order:

```sh
rm -f /etc/ssh/authorized_keys/punkt /etc/sudoers.d/punkt
usermod --expiredate 1 --shell /usr/sbin/nologin punkt
loginctl terminate-user punkt
```

- Removing the key stops new logins.
- Removing the sudoers file stops new commands, also in open connections.
- Check that no session, `sudo` or `punkt-ops` process is left. Stop the
  remaining ones after you check their PID and owner.
- A `docker exec` shell that already runs continues in the container.
  Find it with `docker top ferenda` and stop it.
- A Docker restart that Docker already received can still complete.

After that, you can remove the programs, the account and the config files.

### Recover after an interrupted restart

A registration under `writers/` or text in `admission.lock` is a deliberate
barrier. Before you remove anything:

1. Check pipeline processes, workers, OCR and Git processes, a deploy and Docker.
2. Make sure no old restart attempt can still complete.
3. Take an exclusive lock on the same lock file during the recovery.
4. Remove only the registrations that you checked. Then empty the marker
   in the existing file.

Never replace or delete `admission.lock`. All participants must lock the
same inode. The agent has no command for this recovery.

## Known issues

- The image is built from `~/wds/ferenda`, which contains `rsyncd.secrets`.
  `.dockerignore` now leaves the file out, but an image built before that
  change can have it in `/app`. The container shell can read it. Deploy a
  new image to remove the file.
- No login as `punkt` has been tested after the change to the container shell.
