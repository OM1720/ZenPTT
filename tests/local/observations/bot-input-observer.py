"""Explicit test-only hooks for real ECHO/QRZ local input; never loaded in production."""

from dataclasses import asdict
import importlib.util
import json
from pathlib import Path

# The shared completeness policy needs two distinct live faults, not a client matrix.
SCENARIOS = {'echo': 'decode_loss', 'qrz': 'fragment'}


def assess_case(log, caller, expected, wire=None):
    """Check a closed original bot log against an independently captured caller."""
    local = expected.get('completion') == 'closed-input-outcome'
    keys = ('job_id', 'source_sha256', 'discovery_sha256', 'bot', 'fault')
    if (expected.get('bot') not in SCENARIOS
            or expected.get('fault') != SCENARIOS[expected['bot']]
            or any(not expected.get(k) or caller.get(k) != expected[k] for k in keys)):
        raise ValueError('Exact single bot/input-fault job required')
    rows, closed = [], []
    for line in log.splitlines():
        if 'V5_BOT_INPUT_CLOSED ' in line:
            closed.append(json.loads(line.split('V5_BOT_INPUT_CLOSED ', 1)[1]))
        elif 'V5_BOT_INPUT ' in line:
            if closed:
                raise ValueError('Bot events after closing marker')
            rows.append(json.loads(line.split('V5_BOT_INPUT ', 1)[1]))
    if (len(closed) != 1 or not rows or closed[0].get('records') != len(rows)
            or closed[0].get('dropped') != 0
            or [r.get('ordinal') for r in rows] != list(range(1, len(rows)+1))
            or any(r.get('job_id') != expected['job_id'] or r.get('media_protocol') != 'zenptt.v5'
                   for r in [*rows, *closed])):
        raise ValueError('Bot observer is missing, mixed, truncated or reordered')
    installed = [r for r in rows if r['event'] == 'observer_installed']
    faults = [r for r in rows if r['event'] == 'input_fault']
    if (len(installed) != 1 or rows[0] != installed[0] or installed[0]['fault'] != expected['fault']
            or len(faults) != 1 or faults[0]['kind'] != expected['fault']):
        raise ValueError('Selected real input fault was not exercised exactly once')
    source = caller['source']
    if (source.get('result') != 'complete' or type(source.get('final_next_sequence')) is not int
            or source['final_next_sequence'] <= 0 or faults[0]['burst_id'] != source['burst_id']
            or caller.get('complete') is not True or caller.get('cleanup_complete') is not True
            or caller.get('primary_failure') is not None or caller.get('cleanup_failure') is not None
            or caller.get('responses') != []
            or (not local and (type(expected['quiet_ms']) is not int or expected['quiet_ms'] <= 0
                or caller.get('quiet_observed_ms', 0) < expected['quiet_ms']))):
        raise ValueError('Independent complete source/no-response/cleanup evidence missing')
    inputs = [r for r in rows if r['event'] == 'local_input']
    if not inputs or any(r['burst_id'] != source['burst_id'] for r in inputs):
        raise ValueError('Different or missing local source')
    final = inputs[-1]
    if (final['source_result'] != 'complete' or not final['closes_burst']
            or final['final_next_sequence'] != source['final_next_sequence']):
        raise ValueError('Source completion was not observed locally')
    if expected['fault'] == 'decode_loss':
        if faults[0].get('native_decode_returned') is not True or not final['decode_errors']:
            raise ValueError('Actual decoder-return/local-loss witness required')
    elif len(inputs) < 2 or inputs[0]['closes_burst'] or inputs[0]['next_sequence'] <= 0:
        raise ValueError('Earlier nonempty fragment and later terminal required')
    path = Path(__file__).with_name('assess-runtime-traces.py')
    spec = importlib.util.spec_from_file_location('runtime_trace', path)
    trace = importlib.util.module_from_spec(spec); spec.loader.exec_module(trace)
    verdict = trace.bot_decisions([(r['event'], r) for r in rows])
    outcomes = [r for r in rows if r['event'] == 'bot_outcome' and r['source_burst_id'] == source['burst_id']]
    if verdict['responses'] != 0 or not outcomes or any(r['send_result'] is not None for r in outcomes):
        raise ValueError('Faulted local input generated a response or lacks BotOutcome')
    if not any(r['status'] == 'no_response' for r in outcomes):
        raise ValueError('Explicit real-bot no-response outcome required')
    if local and not any(r['ordinal'] == caller.get('outcome_ordinal') and r['ordinal'] > final['ordinal']
                             and r['status'] == 'no_response' for r in outcomes):
        raise ValueError('Missing terminal input decision before closing the caller')
    if wire is not None:
        import hashlib
        if hashlib.sha256(wire).hexdigest()!=caller.get('wire_sha256'):raise ValueError('Independent caller wire hash differs')
        original=[json.loads(line) for line in wire.splitlines()]
        if not original or [r.get('ordinal') for r in original]!=list(range(1,len(original)+1)):
            raise ValueError('Independent caller wire order differs')
        quiet={};terminal=[]
        for row in original:
            if row.get('binary') is not False:raise ValueError('Faulted input produced actual response media')
            control=json.loads(row['raw'])
            if row.get('direction')=='observer':
                if control.get('type') not in ('quiet_start','quiet_end') or control['type'] in quiet:
                    raise ValueError('Original caller quiet boundary differs')
                quiet[control['type']]=row['ordinal'] if local else row['elapsed_ms']
            elif row.get('direction')=='receive':
                if control.get('type')=='burst_started':raise ValueError('Faulted input produced actual response grant')
                if control.get('type')=='ptt_ended':terminal.append(control)
            else:raise ValueError('Unknown original caller direction')
        if (len(terminal)!=1 or terminal[0].get('burst_id')!=source['burst_id'] or terminal[0].get('result')!='complete'
                or terminal[0].get('final_next_sequence')!=source['final_next_sequence']
                or list(quiet)!=['quiet_start','quiet_end'] or (not local and quiet['quiet_end']-quiet['quiet_start']<expected['quiet_ms'])):
            raise ValueError('Original complete source/quiet boundaries missing')
    return dict(status='passed', scenario=expected['bot']+'-'+expected['fault'],
                product_gate_pass=False, scope='Same-job local policy and caller evidence only')


def observe_handler(handler, emit):
    async def observed(burst):
        emit('local_input', dict(burst_id=burst.burst_id, burst_index=burst.burst_index,
             session_epoch=burst.session_epoch, incarnation=burst.channel_incarnation_id,
             first_sequence=burst.first_sequence, next_sequence=burst.next_sequence,
             final_next_sequence=burst.final_next_sequence,
             resolved_next_sequence=burst.resolved_next_sequence,
             source_result=burst.source_result, closes_burst=burst.closes_burst,
             incomplete=burst.incomplete, complete_local_audio=burst.complete_local_audio,
             pcm_bytes=burst.audio.byte_length, decode_errors=list(burst.decode_errors),
             losses=[asdict(loss) for loss in burst.losses]))
        response = await handler(burst)
        from zenptt_headless.types import NoResponse, PcmAudio
        emit('policy_decision', dict(burst_id=burst.burst_id, session_epoch=burst.session_epoch,
             response=isinstance(response, PcmAudio),
             reason=response.reason if isinstance(response, NoResponse) else None,
             response_bytes=response.byte_length if isinstance(response, PcmAudio) else 0))
        return response
    return observed


def attach_input_fault(client, fault, emit):
    if fault not in {'none', 'decode_loss', 'fragment'}:
        raise ValueError('Unknown explicitly selected input fault')
    assembler = client._assembler
    if fault == 'decode_loss':
        factory = assembler._decoder_factory
        injected = False

        class ObservedDecoder:
            def __init__(self):
                self.decoder = factory()

            def decode(self, packet):
                nonlocal injected
                pcm = self.decoder.decode(packet)
                if not injected:
                    injected = True
                    burst = assembler._burst
                    emit('input_fault', dict(kind=fault, burst_id=burst.burst_id,
                         sequence=burst.next_sequence - 1, native_decode_returned=True))
                    raise ValueError('Controlled local decode-consumption loss')
                return pcm

            def close(self):
                self.decoder.close()

        assembler._decoder_factory = ObservedDecoder
    elif fault == 'fragment':
        media = assembler.media
        injected = False

        def observed_media(*args, **kwargs):
            nonlocal injected
            result = media(*args, **kwargs)
            if not injected:
                injected = True
                event = assembler.transfer('observer_fragment')
                emit('input_fault', dict(kind=fault, burst_id=event.burst_id,
                     first_sequence=event.first_sequence, next_sequence=event.next_sequence))
                client._offer_event(event)
            return result

        assembler.media = observed_media


def install(emit, fault):
    """Install once in an isolated test process; caller owns bounded JSONL capture."""
    from zenptt_headless.bot import _BotRunner
    from zenptt_headless.client import HeadlessClient
    if getattr(HeadlessClient, '_v5_input_observed', False):
        raise ValueError('Input observer already installed')
    HeadlessClient._v5_input_observed = True
    client_init = HeadlessClient.__init__
    runner_init = _BotRunner.__init__
    outcome = _BotRunner._outcome

    def observed_client(self, *args, **kwargs):
        client_init(self, *args, **kwargs)
        attach_input_fault(self, fault, emit)

    def observed_runner(self, config, handler, client, *args, **kwargs):
        runner_init(self, config, observe_handler(handler, emit), client, *args, **kwargs)

    def observed_outcome(self, status, reason, source_id, epoch, result=None, receive_result=None):
        emit('bot_outcome', dict(status=status, reason=reason, source_burst_id=source_id,
             session_epoch=epoch, send_result=asdict(result) if result is not None else None,
             receive_result=asdict(receive_result) if receive_result is not None else None))
        return outcome(self, status, reason, source_id, epoch, result, receive_result)

    HeadlessClient.__init__ = observed_client
    _BotRunner.__init__ = observed_runner
    _BotRunner._outcome = observed_outcome
    emit('observer_installed', dict(fault=fault, media_protocol='zenptt.v5'))


if __name__ == '__main__':
    import argparse
    import hashlib
    parser = argparse.ArgumentParser()
    for name in ('log', 'caller', 'wire', 'expected', 'output'):
        parser.add_argument('--'+name, type=Path, required=True)
    args = parser.parse_args()
    caller = json.loads(args.caller.read_bytes())
    if hashlib.sha256(args.wire.read_bytes()).hexdigest() != caller.get('wire_sha256'):
        raise ValueError('Original independent caller wire hash differs')
    result = assess_case(args.log.read_text(encoding='utf8'), caller, json.loads(args.expected.read_bytes()))
    result['originals'] = {str(path): hashlib.sha256(path.read_bytes()).hexdigest()
                           for path in (args.log, args.caller, args.wire, args.expected)}
    with args.output.open('x', encoding='utf8') as stream:
        json.dump(result, stream, indent=2); stream.write('\n')
