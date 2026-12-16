# Long runs on the morton7 lab computer (D-117)

This document tells you how to run the signal processing and tracking code on
the SeNSe Lab computer morton7, and how to keep that copy in step with the
code that you change on your own computer.

## 1. The parts

| Part | Where | What it does |
|---|---|---|
| HERON repository | Your PC; GitHub (`origin`) | The full project. You change the code here. |
| `gnss_processing_heron` project | SeNSe Lab GitLab (remote `lab`) | Only the `gnss_processing/` folder, with its own history. Lab policy asks for all code in GitLab. |
| Clone on morton7 | `~/gnss_processing_heron` (your choice) | Pulls from GitLab. Runs the batches. The data stays on morton7. |
| Batch runner | `python -m batch` | Runs many notebook jobs one after the other, for hours or days. |

The flow of a change:

```
your PC: edit + test + commit in HERON
   -> scripts/export_to_lab.py build + push (gnss_processing/ only) -> GitLab
      -> morton7: git pull -> start a batch -> read the summary
```

### The GitLab copy is not identical to HERON (D-118)

The lab GitLab refuses a push bigger than 1 MiB. So the GitLab copy:

- leaves out the files in `configs/lab_export.yml` (`drop_paths`): the 75 MB
  IQ test slice, the BeiDou ICD PDFs and the BeiDou report PDF;
- has no saved outputs in the notebooks (no old figures);
- goes up in many small pushes. A commit that is too big goes up in parts,
  under temporary tags that the script deletes at the end.

The rewrite is deterministic. The same HERON history always gives the same
GitLab commits, so each later export only adds commits. **Do not change
`drop_paths` after the first push**: a new list gives new commit hashes, and
GitLab then refuses the push. A new file bigger than 1 MiB (for example a PDF)
also fails; keep such files out of `gnss_processing/`, or ask the lab to raise
the push limit.

## 2. Set up GitLab (one time, on your PC)

Done on 2026-12-01 for `auhu3530/gnss_processing_heron`. For a new project:

1. Log in to <https://sensegitlab.colorado.edu/> with your identikey.
2. Make a new, empty project. Do not let GitLab add a README.
3. Make a personal access token (User settings > Access tokens) for that
   project, with the **Repository > Code** permission set to read and write. Git
   asks for it at the first push: user name = identikey, password = token.
4. Add the GitLab project as a second remote of the HERON repository:

   ```powershell
   git remote add lab https://sensegitlab.colorado.edu/auhu3530/gnss_processing_heron.git
   ```

5. Build the export and push it (section 4).

## 3. Set up the run computer (one time)

The batches run on **sense-process1** (D-117). The flight data is at
`/media/newstore3/platform-uas/rrf2/`, which the servers mount and morton7 does
not. Connect with X2Go to morton7, open a terminal, and log in to the server:

```bash
ssh auhu3530@sense-process1.int.colorado.edu
```

The two servers share one home folder, which is not the morton7 home folder.
SSH to GitLab is closed from the lab computers, so clone over HTTPS with your
GitLab token (`git config --global credential.helper store` first, then the
token is the password). The SSH key steps below apply only if the lab opens
GitLab SSH. Then:

1. Give morton7 access to GitLab. Make an SSH key and add the public key in
   GitLab (User settings > SSH Keys), as in the lab GitLab slides:

   ```bash
   ssh-keygen -t ed25519
   cat ~/.ssh/id_ed25519.pub
   ```

2. Clone the project and run the setup script:

   ```bash
   git clone --recurse-submodules git@sensegitlab.colorado.edu:auhu3530/gnss_processing_heron.git ~/gnss_processing_heron
   cd ~/gnss_processing_heron
   bash scripts/setup_linux.sh
   ```

   The script tells you when `uv` is missing, and how to install it in your
   home folder. It makes `.env` from `.env.example`.

3. Edit `.env`. Set `COLLECTS_PATH` to the data folder on morton7, and
   `OUTPUTS_PATH` to a folder with a lot of free space.

The `gnss-tools` submodule comes from GitHub (`cu-sense-lab/gnss-tools`). If
morton7 cannot reach GitHub, put a copy of gnss-tools on GitLab and change the
URL in `.gitmodules`.

## 4. Each change

On your PC, in the HERON repository:

```powershell
git add gnss_processing
git commit -m "Describe the change"
git push origin
python gnss_processing/scripts/export_to_lab.py build   # about 3 minutes
python gnss_processing/scripts/export_to_lab.py plan    # optional: shows the steps
python gnss_processing/scripts/export_to_lab.py push
```

The export uses only committed work. Use the Python of the gnss_processing
environment (it needs PyYAML).

On morton7:

```bash
cd ~/gnss_processing_heron
git pull --recurse-submodules
bash scripts/setup_linux.sh      # only when pyproject.toml or uv.lock changed
```

**Do not edit code on morton7.** The GitLab copy is a rewritten export, so a
commit made there cannot go back into HERON, and the next export refuses to
push over it. Make each change in HERON on your PC.

## 5. Run a batch

1. Copy `configs/batches/example.yml` to a new file, for example
   `configs/batches/flights_nov.yml`. Set `batch_name` and list the jobs.
   The comments in the example tell you each key. A job names an experiment by
   its folder name, not by its index, because an index moves when new data
   comes in.
2. Check the plan. It runs nothing:

   ```bash
   uv run --frozen python -m batch plan configs/batches/flights_nov.yml
   ```

3. Start it:

   ```bash
   bash scripts/start_batch.sh configs/batches/flights_nov.yml
   ```

   The batch runs in a tmux session (or under `nohup` when tmux is missing).
   You can close X2Go. The batch continues.

   Before it starts, the script shows the cores and the load of the computer,
   and asks how many **tracking processes** each task uses (D-120). Notebook
   01 splits the satellites over these processes. Each process uses about one
   core and 0.5 GB. Press Enter for the default (8). The server is shared:
   when the load is near the number of cores, choose fewer. Give the number on
   the command line to skip the question:

   ```bash
   bash scripts/start_batch.sh configs/batches/flights_nov.yml --tracking-processes 4
   ```

4. Look at it later:

   ```bash
   uv run --frozen python -m batch status configs/batches/flights_nov.yml
   tmux attach -t gnss-flights_nov       # live screen; leave with Ctrl+B, then D
   ```

All files of a batch are in `<OUTPUTS_PATH>/batches/<batch_name>/`:

| File | Contents |
|---|---|
| `summary.md` | One line per task: status, tries, time, log file. |
| `state.json` | The status that the runner reads when it starts again. |
| `logs/<task>.log` | The full output of each try of the task. |
| `notebooks/<task>.ipynb` | The executed notebook of a `notebook` job. |

The `pipeline` jobs also write their PDF reports, as the pipeline window does.

### One-minute segment recordings (RRF2, D-119)

The RRF2 recorder writes one file per minute for each band and antenna. It
also writes a file when it does not record: that file is empty. A job of kind
`segmented` reads this data with no change to the notebooks:

- A **block** is a run of non-empty files. An empty file ends the block.
- Each task joins **one channel block** (one band, one antenna) into
  `<OUTPUTS_PATH>/tmp_join/<collect id>/`. Where the radio time in the `.usrp`
  index jumps, the join writes zero samples for the missing time. So each sample
  stays at its true time.
- At a USRP overflow, the index records have a flag that is not 0 (most likely
  the UHD error code; 8 = overflow) and wrong radio times. The join drops these
  records and fills zeros up to the next good record. The `gaps` command lists
  each dropped run.
- The task runs notebooks 00, 01 and 02 on the joined file. Then it deletes the
  joined file, also when a notebook fails or the batch stops. The runner deletes
  it again as a backup. Only one joined file is on the disk at a time.
- The source files are only read. Do not write into `/media/newstore3`.
- Do not run notebook 03 on RRF2 data.
- Notebook 01 tracks the whole block in one cell. The batch gives its
  `cell_timeout_s` to `pipeline_gui` (`--cell-timeout-s`), so a long block is
  not cut at the 2 h limit of `configs/pipeline_gui.yml`. `rrf2_all.yml` allows
  24 h for one cell and 72 h for one task, because its longest block has
  200 min of samples.

The source settings are in `configs/segment_sources.yml`. The batch file for
2026-11-18 is `configs/batches/rrf2_20261118.yml`. Look at the blocks and the
gaps first. These commands only read:

```bash
uv run --frozen python -m utils.segment_join gaps rrf2 --date 20261118
uv run --frozen python -m batch plan configs/batches/rrf2_20261118.yml
```

### SeNSe UAV recording of 2026-12-11 (D-130)

The same recorder format, but L1 and L2 are in one folder,
`/media/share/share/taylors6/data/2026-12-11_senseuav`. So each band is its
own source, `senseuav_l1` and `senseuav_l2`, and the batch has one job for each
band. Only A1 is connected on each band.

```bash
uv run --frozen python -m utils.segment_join gaps senseuav_l1 --date 20261211
uv run --frozen python -m batch plan configs/batches/senseuav_20261211.yml
bash scripts/start_batch.sh configs/batches/senseuav_20261211.yml
```

The 2026-12-15 recording (OSU antenna, D-131) is in
`/media/share/share/taylors6/data/2026-12-15_senseuav`, with the same layout.
Its sources are `senseuav1215_l1` and `senseuav1215_l2`, and its batch is
`configs/batches/senseuav_20261215.yml`.
Its last L1 data files hold 196 ms more samples than their index. The join
drops these samples and lists them under `dropped_at_run_end` in the manifest
(D-132).

## 6. Copy the results to your PC (D-124)

The reports and tracking files stay on the server. Copy them to your PC with:

```powershell
cd D:\03_Projects\UAS_GNSS-R_HERON\00_git\gnss_processing
.venv\Scripts\python.exe -m utils.server_sync pull sense-process1 --dry-run   # list only
.venv\Scripts\python.exe -m utils.server_sync pull sense-process1
```

- The VPN must be on. sense-process1 does not accept SSH from the VPN, so the
  copy goes through morton7 (`ssh -J`). The two hosts each ask for your
  password, and the command makes two ssh calls (list, then copy): you type
  your password four times. An SSH key removes the questions (see below).
- It copies only the files that are new or changed since the last pull. It
  never deletes a file, on the server or on your PC.
- It copies `reports/`, `tracking/` and `navigation/` (the per-epoch fixes of
  notebook 02, D-128) of `~/gnss_outputs`. It does not copy
  `tmp_join/` or `batches/`.
- The files go to `<OUTPUTS_PATH>/sense-process1/`, with the server layout:

  ```
  D:\01_Data\outputs\                    OUTPUTS_PATH on the PC
    reports\  tracking\  ...             runs made on the PC
    sense-process1\                      copy of the server runs
      reports\<experiment>\<run>\        report.pdf, figures\, notebooks\, run_settings.json
      tracking\<experiment>\             tracking .h5 files (notebook 01)
      sync_log.txt                       one line for each pull
  ```

- The settings (hosts, folders, local folder, free-space limit) are in
  `configs/server_sync.yml`.

**SSH key (optional, one time).** In PowerShell on your PC:

```powershell
ssh-keygen -t ed25519
type $HOME\.ssh\id_ed25519.pub | ssh auhu3530@morton7.int.colorado.edu "mkdir -p ~/.ssh && cat >> ~/.ssh/authorized_keys"
type $HOME\.ssh\id_ed25519.pub | ssh -J auhu3530@morton7.int.colorado.edu auhu3530@sense-process1.int.colorado.edu "mkdir -p ~/.ssh && cat >> ~/.ssh/authorized_keys"
```

morton7 and the servers have different home folders, so the key goes to both.
Protect the key with a passphrase when `ssh-keygen` asks.

### Summary report of a batch (D-127)

One PDF for all the collects of a batch: the result of each signal on each
antenna, a timeline of the collects, a matrix with the numbers, and one page of
C/N0 for each block (A1 and A2 side by side). On the server:

```bash
uv run --frozen python -m utils.batch_summary --experiments "rrf2_*" --name rrf2_all
```

The report goes to `~/gnss_outputs/reports/batch_summary/<name>_<UTC time>/`, so
the next pull copies it to the PC. On the PC, from the copy of the server:

```powershell
.venv\Scripts\python.exe -m utils.batch_summary --outputs D:\01_Data\outputs\sense-process1 --experiments "rrf2_*" --name rrf2_all
```

The settings (signals, antennas, minimum channel time, colours, rover limits)
are in `configs/batch_summary.yml`.

**Rover tracks (D-128).** Notebook 02 saves the fix of every epoch in
`<OUTPUTS_PATH>/navigation/<experiment>/`. The summary then adds a map of the
track of all blocks and, for each block, the horizontal track, height, ground
speed and residual RMS of every signal and antenna. Runs of notebook 02 from
before this change saved no fixes. To give those blocks tracks, run notebook 02
again on their tracking files (no new tracking; each task joins its block again):

```bash
uv run --frozen python -m batch plan configs/batches/rrf2_nav.yml
bash scripts/start_batch.sh configs/batches/rrf2_nav.yml
```

Do not run it while `rrf2_all.yml` runs: both use `tmp_join/`.

**Raw power timeline (D-129).** `utils.power_timeline` reads the raw segment
files of a time window (read only, no join) and plots, against UTC, the mean
power, the peak-to-mean ratio, the pulses and the samples at the ADC limit of
each band and antenna. It also makes a histogram of the time between pulses
(the pulse repetition interval of a radar). Use it to find when an emitter on
the aircraft switches on or off. The output goes to
`<OUTPUTS_PATH>/reports/power_timeline/<name>_<UTC>/`, so the sync copies it.
The settings are in `configs/power_timeline.yml`. Example (the radar test of
2026-11-19, with the blocks before and after it):

```bash
uv run --frozen python -m utils.power_timeline --source rrf2 \
  --start 2026-11-19T15:25:00 --end 2026-11-19T16:06:00 --name radar_1119 \
  --mark 2026-11-19T15:36:00 2026-11-19T15:46:00
```

For each second of the window it reads 8 to 10 MB of data for each channel
(sc8 at 4 to 5 MS/s). Use `--bands` and `--antennas` to read less.
It can run while a batch runs, because it writes nothing to `tmp_join/`.

## 7. What the runner does when something goes wrong

| Event | What happens |
|---|---|
| A task fails | The runner records it and goes on with the next task. Tasks that wait for it (`after`) become `blocked`. |
| A task runs too long | At `job_timeout_s` the runner stops it and its kernel, and records `failed`. |
| The disk is almost full | Before each task the runner checks `min_free_gb`. Below it, the batch stops. |
| You stop the batch (Ctrl+C, `kill`, logout) | The running task goes back to `pending`. |
| morton7 restarts | Start the same batch file again. Passed tasks do not run again. |
| You fix a bug and want the failed tasks again | `bash scripts/start_batch.sh <file> --retry-failed` |
| Two runners on one batch | The second one does not start (lock file). |
