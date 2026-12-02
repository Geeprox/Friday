"""用合成检测张量验证重叠候选不会挤掉其他目标，不加载模型。"""

from hashlib import sha256
from types import SimpleNamespace

import numpy as np
import pytest

from homeplane.embodied import onnx_vision
from homeplane.embodied.vendor.opencv_zoo import mp_handpose, mp_palmdet, mp_persondet, mp_pose


@pytest.fixture(autouse=True)
def synthetic_network(monkeypatch):
    for module in (mp_palmdet, mp_persondet):
        monkeypatch.setattr(module, "CpuNet", lambda _: SimpleNamespace(
            setPreferableBackend=lambda _: None, setPreferableTarget=lambda _: None))


@pytest.mark.parametrize("detector,count,digest", [
    (mp_palmdet.MPPalmDet, 2016, "0b76fb5b3cef7012e9763da468e6d0640c8307af379103b0e5b9d0971b3afb9d"),
    (mp_persondet.MPPersonDet, 2254, "b3b6aabc2eb912bfec92eeab98317c2b3b2a4b1f629741ee43c88d2293f23b1b"),
])
def test_detector_anchor_coordinates_match_pinned_model(detector, count, digest):
    anchors = detector("synthetic").anchors
    assert anchors.shape == (count, 2) and anchors.dtype == np.float32
    # 摘要来自固定上游版本的完整坐标表，覆盖每一条检测结果的锚点顺序和精度。
    assert sha256(anchors.astype("<f4", copy=False).tobytes()).hexdigest() == digest
    assert not np.shares_memory(anchors, detector("synthetic").anchors)


@pytest.mark.parametrize("dtype", [np.uint8, np.uint16, np.float32])
def test_person_input_preserves_model_pixel_values(dtype):
    image = np.arange(224 * 224 * 3).reshape(224, 224, 3).astype(dtype)
    blob, pad = mp_persondet.MPPersonDet("synthetic")._preprocess(image)
    expected = (image[:, :, ::-1].astype(np.float32) / 255.0 - 0.5) * 2
    np.testing.assert_array_equal(blob[0], expected.transpose(2, 0, 1))
    np.testing.assert_array_equal(pad, [0, 0])


def test_sparse_scores_keep_landmarks_aligned_at_threshold_and_ties():
    detector = mp_persondet.MPPersonDet("synthetic", topK=4)
    detector.anchors = np.array([[x, .25] for x in (.05, .2, .4, .4, .6, .8)])
    boxes = np.zeros((1, 6, 12))
    boxes[0, :, 2:4] = detector.input_size * .04
    boxes[0, :, 4] = np.arange(6)
    # 第二个分数在 float32 恰为阈值，第三和第四个候选同分同框。
    logits = np.array([-2, 5e-8, 3, 3, 3, 5]).reshape(1, 6, 1)
    result = detector._postprocess([boxes, logits], detector.input_size, np.zeros(2))
    np.testing.assert_allclose(result[:, 4], [184.2, 91.6, 138.4])


@pytest.mark.parametrize("kind,limit", [("pose", 6), ("hand", 4)])
@pytest.mark.parametrize("extra_targets", [1, 8])
def test_nms_preserves_other_targets_before_landmark_limit(monkeypatch, tmp_path, kind, limit, extra_targets):
    landmark_module = mp_pose if kind == "pose" else mp_handpose
    landmark_name = "MPPose" if kind == "pose" else "MPHandPose"
    calls = []

    def landmark(image, candidate):
        calls.append(candidate)
        if kind == "pose":
            return None, np.zeros((33, 5))
        return np.zeros(132)

    monkeypatch.setattr(landmark_module, landmark_name,
                        lambda *args, **kwargs: SimpleNamespace(infer=landmark))
    worker = (onnx_vision.Pose if kind == "pose" else onnx_vision.Hand)(tmp_path)
    detector = worker.detector
    duplicates = limit + 2
    count = duplicates + extra_targets
    # 得分最高的一组候选全部属于同一目标，其余目标得分稍低但不重叠。
    centers = np.linspace(.05, .95, extra_targets + 1)
    detector.anchors = np.array([[centers[0], .5]] * duplicates
                               + [[x, .5] for x in centers[1:]])
    boxes = np.zeros((1, count, 12 if kind == "pose" else 18))
    boxes[0, :, 2:4] = detector.input_size * .04
    scores = np.linspace(7, 3, count).reshape(1, count, 1)
    found = detector._postprocess([boxes, scores], np.array([256, 256]), np.zeros(2))
    assert len(found) == extra_targets + 1
    monkeypatch.setattr(detector, "infer", lambda _: found)
    result = worker.detect(np.zeros((256, 256, 3), dtype=np.uint8))
    rows = result.pose_landmarks if kind == "pose" else result.hand_landmarks
    assert len(calls) == len(rows) == min(limit, extra_targets + 1)
