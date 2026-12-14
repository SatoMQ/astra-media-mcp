"""Local native video tool results for the isolated OpenCode experiment."""

import argparse
import json
import re
import sys
import tempfile
from pathlib import Path

import native_api
import probe

LIMIT = 32 * 1024 * 1024
MAX_TURNS = 6


def verify_answer(answer: str, coverage: list) -> dict:
    """Conservative English fixture check. Leave semantic confirmation to the reader."""
    status = probe.video_acceptance({'answer':answer, 'coverage':coverage}, 2)
    words = answer.lower()
    ordered = 0 <= words.find('blue') < words.find('yellow')
    timing = bool(re.search(r'\b(?:2(?:\.0+)?\s*s(?:ec(?:onds?)?)?|0?0:02)\b', words))
    sound = bool(re.search(r'(pitch|tone|frequency|sound).{0,45}(ris|higher|increas|upward|jumps up)', words, re.DOTALL))
    return {'verified': status['change_covered'] and ordered and timing and sound,
            'coverage':status, 'colors':ordered,'timing':timing,'pitch':sound}


def advance(path: Path, body: dict, result: dict, seen=(), references=(), coverage=None) -> dict:
    """Build a continuation without using any HTTP client or model-supplied path."""
    output = result['output']
    calls = [x for x in output if x['type'] in ('video_metadata_call', 'video_read_call')]
    if not calls or len(calls) > 8 or any(x['type'] == 'function_call' for x in output):
        raise ValueError('Expected one to eight native video calls only')
    ids = set(seen) | {x['call_id'] for x in body['input'] if 'call_id' in x}
    known = {c['video_id'] for m in body['input'] if m.get('role') == 'user'
             for c in m.get('content', []) if isinstance(c, dict)
             and c.get('type') == 'input_video_reference' and c.get('execution') == 'client'}
    if not known and 'previous_response_id' in body:
        known = set(references)
    video = native_api._Video(path)
    replay = []
    for item in output:
        if item['type'] == 'video_read_call' and item.get('execution') is None:
            item = {**item, 'execution': 'client'}
        replay.append(item)
    if body.get('store', True):
        if not result.get('id'):
            raise ValueError('Missing stored response id')
        new = {**body, 'previous_response_id': result['id'], 'input': []}
    else:
        new = {**body, 'input': [*body['input'], *replay]}
    left = LIMIT - native_api._json_size(new)
    for call in calls:
        cid = native_api._safe_call_id(call)
        if cid in ids:
            raise ValueError('duplicate call_id')
        ids.add(cid)
        read = call['type'] == 'video_read_call'
        if (call.get('execution') != 'client' and not (read and call.get('execution') is None)
                or call.get('file_id') is not None or call.get('video_id') not in known):
            raise ValueError('Unexpected video reference or execution mode')
        answer = {'type': call['type'] + '_output', 'execution': 'client', 'call_id': cid}
        if read:
            if call.get('status') != 'completed':
                raise ValueError('Incomplete read')
            answer['status'] = 'completed'
            answer['output'], found = video.read(call, left, left - 1024)
            if coverage is not None and found:
                coverage.append({k: v for k, v in found.items() if k != 'call_id'})
        else:
            answer['output'] = video.metadata
        left -= native_api._json_size(answer) + 1
        if left < 0:
            raise ValueError('Request too large')
        new['input'].append(answer)
    return new


def prepare(root: Path, case: str, step: int, prefix: str = '') -> dict:
    if not re.fullmatch('[a-zA-Z0-9]+', case) or not 1 <= step <= MAX_TURNS:
        raise ValueError('Invalid case or turn limit exceeded')
    if prefix and not prefix.isalnum():
        raise ValueError('Invalid chain name')
    body = json.loads((root / f'{case}.body').read_text(encoding='utf8'))
    result = json.loads((root / f'{case}.result').read_text(encoding='utf8'))
    seen = set()
    references = set()
    for n in range(1, step):
        past = json.loads((root / f'{prefix}turn{n}.body').read_text(encoding='utf8'))
        seen.update(i['call_id'] for i in past['input'] if 'call_id' in i)
        references.update(json.loads((root / f'{prefix}turn{n}.refs').read_text(encoding='utf8')))
    references.update(c['video_id'] for m in body['input'] if m.get('role') == 'user'
                      for c in m.get('content', []) if isinstance(c, dict)
                      and c.get('type') == 'input_video_reference' and c.get('execution') == 'client')
    with tempfile.TemporaryDirectory() as tmp:
        video, audio = probe.make_fixture(Path(tmp))
        probe.verify_fixture(video, audio)
        coverage = []
        payload = advance(video, body, result, seen, references, coverage)
    return {'body':payload,'references':sorted(references),'coverage':coverage}


if __name__ == '__main__':
    if sys.argv[1:] == ['--verify']:
        print(json.dumps(verify_answer(**json.load(sys.stdin))))
        sys.exit(0)
    if sys.argv[1:] == ['--fixture']:
        with tempfile.TemporaryDirectory() as directory:
            sample, wav = probe.make_fixture(Path(directory))
            probe.verify_fixture(sample, wav)
            sys.stdout.buffer.write(sample.read_bytes())
        sys.exit(0)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('root', type=Path)
    parser.add_argument('case')
    parser.add_argument('step', type=int)
    parser.add_argument('prefix', nargs='?', default='')
    args = parser.parse_args()
    print(json.dumps(prepare(args.root, args.case, args.step, args.prefix),separators=(',', ':')))
