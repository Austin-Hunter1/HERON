# Long runs on the morton7 lab computer (D-117)

This document tells you how to run the signal processing and tracking code on
the SeNSe Lab computer morton7, and how to keep that copy in step with the
code that you change on your own computer.

## 1. The parts

| Part | Where | What it does |
|---|---|---|
| HERON repository | Your PC; GitHub (`origin`) | The full project. You change the code here. |
| `gnss_processing` project | SeNSe Lab GitLab (remote `lab`) | Only the `gnss_processing/` folder, with its own history. Lab policy asks for all code in GitLab. |
| Clone on morton7 | `~/gnss_processing` (your choice) | Pulls from GitLab. Runs the batches. The data stays on morton7. |
| Batch runner | `python -m batch` | Runs many notebook jobs one after the other, for hours or days. |

The flow of a change:

```
your PC: edit + test + commit in HERON
   -> git subtree push (gnss_processing/ only) -> GitLab
      -> morton7: git pull -> start a batch -> read the summary
```

## 2. Set up GitLab (one time, on your PC)

1. Log in to <https://sensegitlab.colorado.edu/> with your identikey.
2. Make a new, empty project named `gnss_processing`. Do not let GitLab add a
   README. Use the visibility level that the lab asks for.
3. Add the GitLab project as a second remote of the HERON repository. Use the
   URL that GitLab shows for the new project:

   ```powershell
   git remote add lab https://sensegitlab.colorado.edu/<your-user>/gnss_processing.git
   ```

4. Send the `gnss_processing/` folder and its history to GitLab:

   ```powershell
   git subtree push --prefix=gnss_processing lab main
   ```

`git subtree push` uses only committed work. Commit first. The first push reads
all of the HERON history, so it can take some minutes.

## 3. Set up morton7 (one time)

Connect with X2Go (session type MATE, host `morton7.int.colorado.edu`). Open a
terminal. Then:

1. Give morton7 access to GitLab. Make an SSH key and add the public key in
   GitLab (User settings > SSH Keys), as in the lab GitLab slides:

   ```bash
   ssh-keygen -t ed25519
   cat ~/.ssh/id_ed25519.pub
   ```

2. Clone the project and run the setup script:

   ```bash
   git clone --recurse-submodules git@sensegitlab.colorado.edu:<your-user>/gnss_processing.git ~/gnss_processing
   cd ~/gnss_processing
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
git subtree push --prefix=gnss_processing lab main
```

On morton7:

```bash
cd ~/gnss_processing
git pull --recurse-submodules
bash scripts/setup_linux.sh      # only when pyproject.toml or uv.lock changed
```

Do not edit code on morton7. If you must make a fix there, commit it and push
it to GitLab. Then get it into HERON on your PC:

```powershell
git subtree pull --prefix=gnss_processing lab main
```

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

## 6. What the runner does when something goes wrong

| Event | What happens |
|---|---|
| A task fails | The runner records it and goes on with the next task. Tasks that wait for it (`after`) become `blocked`. |
| A task runs too long | At `job_timeout_s` the runner stops it and its kernel, and records `failed`. |
| The disk is almost full | Before each task the runner checks `min_free_gb`. Below it, the batch stops. |
| You stop the batch (Ctrl+C, `kill`, logout) | The running task goes back to `pending`. |
| morton7 restarts | Start the same batch file again. Passed tasks do not run again. |
| You fix a bug and want the failed tasks again | `bash scripts/start_batch.sh <file> --retry-failed` |
| Two runners on one batch | The second one does not start (lock file). |
