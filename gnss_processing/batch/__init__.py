"""
Batch runner: run many notebook and script jobs one after the other, for hours or
days, on a lab computer with no person at the screen (D-117).

The runner reads a batch file (YAML, see `configs/batches/example.yml`).  It keeps
the status of each job in a state file, so a stopped batch continues where it
stopped.  One failed job does not stop the other jobs.

    python -m batch run configs/batches/my_batch.yml
    python -m batch status configs/batches/my_batch.yml
"""
