"""Known displacements of flat square targets viewed from above. The table is one metre below the camera."""

from __future__ import annotations

from dataclasses import replace

import numpy as np
import pytest

from emerge.nodes.before_after.compare import _scene, _View

_Point = tuple[float, float, float]
_K = np.array([[300., 0., 119.5], [0., 300., 79.5], [0., 0., 1.]])
_EMPTY = np.zeros((160, 240), bool)


def _table(*tops: _Point, camera_x: float = 0., color: tuple[int, int, int] = (45, 160, 185)) -> _View:
    """Centres of 6 cm squares in metres above the table. Intersect each pixel ray with the top planes."""
    pose = np.diag([1., -1., -1., 1.])
    pose[:3, 3] = (camera_x, 0., 1.)
    rows, cols = np.indices(_EMPTY.shape)
    rgb = np.full((*rows.shape, 3), 205, np.uint8)
    depth = np.ones(rows.shape, np.float32)
    for x, y, height in tops:
        z = 1 - height
        hit = ((np.abs(camera_x + (cols - _K[0, 2]) * z / _K[0, 0] - x) < 0.03)
               & (np.abs((_K[1, 2] - rows) * z / _K[1, 1] - y) < 0.03))
        depth[hit], rgb[hit] = z, color
    return _View(rgb, depth, _K, pose)


@pytest.mark.parametrize("lift_cm", [2, 4, 6, 8, 10])
def test_lift_over_shared_footprint(lift_cm: int) -> None:
    before = _table((0., 0., 0.06))
    after = _table((0., 0., 0.06 + lift_cm / 100))
    baseline = _scene("head", before, after, None, [], _EMPTY, _EMPTY, recover=False)[0]
    change = _scene("head", before, after, None, [], _EMPTY, _EMPTY)[0]
    assert baseline.moved and baseline.displacement_cm is None
    assert change.evaluated and change.method == "foreground"
    assert change.origin_body_cm == pytest.approx((0, 0, 6), abs=0.01)
    assert change.delta_body_cm == pytest.approx((0, 0, lift_cm), abs=0.01)


@pytest.mark.parametrize("camera_x", [0., 0.02])
def test_oblique_motion_with_distractor(camera_x: float) -> None:
    before = _table((0., 0., 0.06), (-0.14, 0., 0.08))
    after = _table((0.015, -0.01, 0.14), (-0.14, 0., 0.08), camera_x=camera_x)
    change = _scene("head", before, after, None, [], _EMPTY, _EMPTY)[0]
    assert change.delta_body_cm == pytest.approx((1.5, -1, 8), abs=0.35)


def test_several_motions_need_focus() -> None:
    before = _table((-0.19, 0., 0.06), (0.17, 0., 0.06))
    after = _table((-0.11, 0., 0.06), (0.26, 0., 0.06))
    change = _scene("head", before, after, None, [], _EMPTY, _EMPTY)[0]
    assert change.moved and change.evaluated and change.displacement_cm is None
    assert change.origin_body_cm is None and change.method == "unavailable"
    focused = _scene("head", before, after, (-0.19, 0., 0.06), [], _EMPTY, _EMPTY)[0]
    assert focused.delta_body_cm == pytest.approx((8, 0, 0), abs=0.35)


def test_no_correspondence_or_no_observation() -> None:
    before = _table((0., 0., 0.06))
    cover = _table((0., 0., 0.15), color=(190, 24, 36))
    for after in (cover, _table(), _table((0.09, 0., 0.06), color=(225, 205, 40))):
        change = _scene("head", before, after, None, [], _EMPTY, _EMPTY)[0]
        assert change.evaluated and change.moved and change.delta_body_cm is None
    masked = _scene("head", before, cover, None, [], _EMPTY, ~_EMPTY)[0]
    assert not masked.evaluated and masked.displacement_cm is None
    blind = _scene("wrist", replace(before, depth=None), _table(camera_x=0.05), None, [], _EMPTY, _EMPTY)[0]
    assert not blind.evaluated and blind.method == "unavailable"
