import numpy as np
import pytest

from tests import practical_qa as qa


def test_counter_separates_clones_from_unrepresented_draws():
    assert qa.gaps([12, 12, 14, 17, 17]) == (2, 3)
    with pytest.raises(ValueError):
        qa.gaps([12, 11])


def test_tone_probe_rejects_foreign_and_silence():
    t = np.arange(48000) / 48000
    x = 0.03 * np.sin(2 * np.pi * 701 * t)
    assert qa.amplitude(x, 701) == pytest.approx(0.03, abs=0.0001)
    assert qa.amplitude(x, 1319) < 1e-6
    assert qa.amplitude(x * 0, 701) == 0


def test_coverage_excludes_next_frame_and_ignores_duplicates():
    assert qa.coverage([0, 0, 2, 4, 8], [(0, 2), (1, 2), (3, 9)]) == [1, 0, 2]


def test_pulses_ignore_constant_tone_and_find_independent_edges():
    t = np.arange(48000) / 48000
    x = np.sin(2 * np.pi * 701 * t) * 0.04
    assert qa.pulses(x) == []
    x += np.sin(2 * np.pi * 2100 * t) * 0.1 * (((t >= 0.2) & (t < 0.26)) | (t >= 0.8))
    assert qa.pulses(x) == pytest.approx([0.2, 0.8], abs=0.003)


def test_timbre_control_keeps_pitch_and_level_but_changes_partial():
    from tests.qa_window import soundtrack

    region = slice(7100 * 48, 7235 * 48)
    control = soundtrack("reference")[region]
    sample = soundtrack("timbre")[region]
    assert qa.amplitude(sample, 1240) == pytest.approx(qa.amplitude(control, 1240), rel=0.03)
    assert np.linalg.norm(sample) == pytest.approx(np.linalg.norm(control), rel=0.015)
    assert qa.amplitude(sample, 3720) > 0.01
    assert qa.amplitude(control, 3720) < 0.001
