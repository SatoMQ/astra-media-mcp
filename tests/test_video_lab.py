import base64
import io
import json
import wave

import pytest
from PIL import Image

import probe
import video_lab


@pytest.fixture(scope='module')
def clip(tmp_path_factory):
    video, audio = probe.make_fixture(tmp_path_factory.mktemp('native'))
    probe.verify_fixture(video, audio)
    return video


def initial():
    ref = {'type': 'input_video_reference', 'execution': 'client', 'video_id': 'A'}
    return {'input': [{'role': 'user', 'content': [ref]}], 'store': False,
            'tools': [{'type': 'video_read', 'execution': 'client'}]}


def test_requested_media_is_returned_in_order_without_call_id_rewrite(clip):
    meta = {'type': 'video_metadata_call', 'execution': 'client', 'video_id': 'A',
            'call_id': 'call_xyz', 'id': 'vmc_x'}
    read = {'type': 'video_read_call', 'status': 'completed', 'video_id': 'A',
            'call_id': 'call_123', 'start_seconds': 1, 'end_seconds': 3,
            'modalities': ['frames', 'audio'], 'frames': {'fps': 2}, 'compression': 0.05}
    first = video_lab.advance(clip, initial(), {'output': [meta]})
    assert first['input'][-1]['call_id'] == 'call_xyz'
    assert first['input'][-1]['output']['source_fps'] == 10
    second = video_lab.advance(clip, first, {'output': [read]})
    assert second['input'][:-2] == first['input']
    call, result = second['input'][-2:]
    assert call['execution'] == 'client' and call['compression'] == 0.05
    assert call['call_id'] == result['call_id'] == 'call_123'
    frames = result['output']['frames']
    assert [f['timestamp_seconds'] for f in frames] == [1, 1.5, 2, 2.5]
    for frame in frames:
        with Image.open(io.BytesIO(base64.b64decode(frame['image_url'].split(',')[1]))) as im:
            assert im.size == (320, 180)
            assert (im.getpixel((0, 0))[2] > 230) == (frame['timestamp_seconds'] < 2)
    with wave.open(io.BytesIO(base64.b64decode(result['output']['audio']['audio_url'].split(',')[1]))) as w:
        assert w.getnframes() == 48000
    with pytest.raises(ValueError, match='duplicate'):
        video_lab.advance(clip, second, {'output': [read]})


def test_stored_response_contributes_only_new_results(clip):
    meta = {'type': 'video_metadata_call', 'execution': 'client', 'video_id': 'A',
            'call_id': 'call_88'}
    payload = video_lab.advance(clip, {**initial(), 'store': True},
                                {'output': [meta], 'id': 'resp_123'})
    assert payload['previous_response_id'] == 'resp_123'
    assert len(payload['input']) == 1
    assert payload['input'][0]['type'] == 'video_metadata_call_output'
    with pytest.raises(ValueError):
        video_lab.advance(clip, initial(), {'output': [{**meta, 'video_id': 'other'}]})
    with pytest.raises(ValueError):
        video_lab.advance(clip, initial(), {'output': []})


def test_unknown_id_stays_rejected_in_stored_history(clip):
    body = {'input': [], 'previous_response_id': 'resp_2', 'store': True}
    call = {'type': 'video_metadata_call', 'execution': 'client', 'video_id': 'clip',
            'call_id': 'call_90'}
    with pytest.raises(ValueError):
        video_lab.advance(clip, body, {'output': [call], 'id': 'resp_3'})


def test_prepare_rejects_seventh_step_before_reading_files(tmp_path):
    with pytest.raises(ValueError, match='limit'):
        video_lab.prepare(tmp_path, 'turn6', 7)


def test_prepare_stored_multiturn_retains_original_reference_and_blocks_duplicates(tmp_path):
    def save(name, data):
        (tmp_path / name).write_text(json.dumps(data), encoding='utf8')

    meta = {'type': 'video_metadata_call', 'execution': 'client', 'video_id': 'A',
            'call_id': 'call_meta'}
    save('video.body', {**initial(), 'store': True})
    save('video.result', {'output': [meta], 'id': 'resp_1'})
    first = video_lab.prepare(tmp_path, 'video', 1)
    save('turn1.body', first['body'])
    save('turn1.refs', first['references'])
    save('turn1.result', {'output': [{**meta, 'call_id': 'call_2'}], 'id': 'resp_2'})
    second = video_lab.prepare(tmp_path, 'turn1', 2)
    assert second['body']['input'][0]['call_id'] == 'call_2'
    assert second['body']['previous_response_id'] == 'resp_2'
    save('turn2.body', second['body'])
    save('turn2.refs', second['references'])
    save('turn2.result', {'output': [meta], 'id': 'resp_3'})
    with pytest.raises(ValueError, match='duplicate'):
        video_lab.prepare(tmp_path, 'turn2', 3)


def test_coverage_records_only_decoded_frames_and_sound(clip):
    call = {'type':'video_read_call', 'video_id':'A', 'call_id':'call_read',
            'status':'completed', 'modalities':['frames','audio'], 'frames':{'fps':2},
            'start_seconds':0, 'end_seconds':4}
    coverage = []
    video_lab.advance(clip, initial(), {'output':[call]}, coverage=coverage)
    assert coverage[0]['frame_timestamps_seconds'] == [0,.5,1,1.5,2,2.5,3,3.5]
    assert coverage[0]['audio_end_seconds'] == 4
    assert 'call_id' not in coverage[0]
    video_lab.advance(clip, initial(), {'output':[{**call,'start_seconds':10}]}, coverage=coverage)
    assert len(coverage) == 1


def test_final_answer_is_verified_only_after_media_coverage():
    covered = [{'frame_timestamps_seconds': [0, .5, 1, 1.5, 2, 2.5, 3, 3.5],
                'audio_start_seconds': 0, 'audio_end_seconds': 4}]
    assert video_lab.verify_answer('Blue changes to yellow at about 2 seconds. The pitch rises.', covered)['verified']
    assert not video_lab.verify_answer('Blue changes to yellow at about 2 seconds.', covered)['verified']
    assert not video_lab.verify_answer('Yellow changes to blue at 2 seconds. The pitch rises.', covered)['verified']
    assert not video_lab.verify_answer('Blue changes to yellow at about 2 seconds.', [])['verified']
    assert not video_lab.verify_answer('The video is blue and yellow.', covered)['verified']
