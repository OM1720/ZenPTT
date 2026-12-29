"""Explicit isolated-test sitecustomize overlay; mount alongside the frozen base hooks."""

import atexit
import importlib.util
import json
import os
import runpy
import sys
from pathlib import Path


try:
    # Absolute mount paths are part of the eventual frozen Compose observer overlay.
    runpy.run_path('/base-hooks/headless-test-hooks.py')
    spec = importlib.util.spec_from_file_location('v5_bot_observer', '/observer/bot-input-observer.py')
    observer = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(observer)
    job_id = os.environ['ZENPTT_TEST_JOB']
    fault = os.environ['ZENPTT_V5_INPUT_FAULT']
    limit = int(os.environ['ZENPTT_V5_OBSERVER_RECORD_LIMIT'])
    if limit <= 0:
        raise ValueError('Explicit observer capacity required')
    count, dropped = 0, 0

    closed_inputs = set()

    def emit(event, fields):
        global count, dropped
        if count >= limit:
            dropped += 1
            return
        count += 1
        row = dict(fields, event=event, ordinal=count, job_id=job_id, media_protocol='zenptt.v5')
        print('V5_BOT_INPUT ' + json.dumps(row), flush=True)
        fence = os.environ.get('ZENPTT_TEST_OUTCOME_FILE')
        if fence and event == 'local_input' and fields['closes_burst']:
            closed_inputs.add(fields['burst_id'])
        if fence and event == 'bot_outcome' and fields['source_burst_id'] in closed_inputs:
            temporary = Path(fence).with_suffix('.tmp')
            temporary.write_text(json.dumps(row))
            temporary.replace(fence)

    def finish():
        print('V5_BOT_INPUT_CLOSED ' + json.dumps(dict(job_id=job_id, records=count,
              dropped=dropped, media_protocol='zenptt.v5')), flush=True)

    observer.install(emit, fault)
    atexit.register(finish)
except Exception as error:
    # sitecustomize normally swallows import errors; this test process must stop before connecting.
    sys.stderr.write('V5 input observer initialization failed: ' + type(error).__name__ + '\n')
    raise SystemExit(125) from None
